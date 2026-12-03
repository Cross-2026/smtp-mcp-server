"""
端到端测试：队列服务全流程 + 真实 HTTP（Streamable HTTP）+ MCP 客户端 + API Key 鉴权。

依赖 conftest 中的假 SMTP 服务器，验证：
- 单发 / 批量（individual / bcc）真实走 SMTP 信封；
- 审批队列：pending → approve → 调度器发送；
- 部分失败 → 退信入库；
- 停机续发、崩溃恢复；
- HTTP 层：无 Key 401、/health 免鉴权、有 Key 可列出工具并调用。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict

import httpx
import httpx2
import pytest
import uvicorn

from src.main import build_context, create_app
from src.models.enums import RecipientStatus, SendMode, TaskStatus
from src.service.validator_service import ValidationFailed
from src.storage.task_repo import TaskRepository
from tests.conftest import free_port, make_settings


def _wait_terminal(repo: TaskRepository, task_id: str, timeout: float = 10.0) -> Dict[str, Any]:
    """轮询直到任务终态。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = repo.get_task_row(task_id)
        if row and TaskStatus(row["status"]).is_terminal:
            return row
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not finish: {repo.get_task_row(task_id)}")


def _recips(n: int, domain: str = "example.com"):
    return [f"u{i}@{domain}" for i in range(n)]


@pytest.fixture
def queue(settings):
    ctx = build_context(settings)
    return ctx.queue


# ======================================================================
# 队列服务（直连）
# ======================================================================
def test_bulk_individual_one_mail_per_recipient(queue, smtp_server):
    out = queue.submit(kind="bulk", from_addr=None, to=_recips(5), cc=[], subject="s", body="b")
    assert out.task.status == TaskStatus.APPROVED and out.task.batch_size == 20
    result = queue.dispatch_task(out.task.task_id)
    assert result["status"] == "success"
    assert result["success_count"] == 5 and result["recipient_counts"]["success"] == 5
    assert len(smtp_server.state.messages) == 5
    assert all(len(m["rcpts"]) == 1 for m in smtp_server.state.messages)
    assert sorted(m["rcpts"][0] for m in smtp_server.state.messages) == sorted(_recips(5))
    # 事件流水完整
    events = [e["event"] for e in queue.repo.list_events(out.task.task_id)]
    assert events == ["created", "claimed", "finished"]


def test_bulk_individual_batch_indexes(queue, smtp_server, tmp_path):
    st = make_settings(tmp_path, smtp_server, batch_size=2)
    q = build_context(st).queue
    out = q.submit(kind="bulk", from_addr=None, to=_recips(5), cc=[], subject="s", body="b")
    q.dispatch_task(out.task.task_id)
    rows = q.repo.get_recipients(out.task.task_id)
    assert sorted(r["batch_index"] for r in rows) == [0, 0, 1, 1, 2]


def test_bulk_bcc_mode_one_mail_per_batch(queue, smtp_server, tmp_path):
    st = make_settings(tmp_path, smtp_server, batch_size=50, max_recipients_per_mail=3)
    q = build_context(st).queue
    out = q.submit(kind="bulk", from_addr=None, to=_recips(7), cc=[], subject="s", body="b", send_mode=SendMode.BCC)
    result = q.dispatch_task(out.task.task_id)
    assert result["status"] == "success" and result["batches"] == 3
    msgs = smtp_server.state.messages
    assert [len(m["rcpts"]) for m in msgs] == [3, 3, 1]
    # 收件人不出现在邮件头里（头部 = 第一个空行之前）
    for m in msgs:
        header = m["data"].split(b"\r\n\r\n", 1)[0].decode("utf-8", "ignore")
        assert "@example.com" not in header.replace("noreply@test.local", "")
        assert "undisclosed-recipients" in header


def test_cc_sent_once_in_envelope(queue, smtp_server):
    out = queue.submit(kind="bulk", from_addr=None, to=_recips(3), cc=["cc@example.com"], subject="s", body="b")
    result = queue.dispatch_task(out.task.task_id)
    assert result["status"] == "success"
    msgs = smtp_server.state.messages
    # 抄送只出现在第一封的信封里，但每封邮件头都有 Cc
    assert sum("cc@example.com" in m["rcpts"] for m in msgs) == 1
    assert all(b"Cc: cc@example.com" in m["data"] for m in msgs)


def test_approval_flow(queue, smtp_server, tmp_path):
    st = make_settings(tmp_path, smtp_server, approval_threshold=3)
    ctx = build_context(st)
    q = ctx.queue
    out = q.submit(kind="bulk", from_addr=None, to=_recips(3), cc=[], subject="s", body="b")
    assert out.task.status == TaskStatus.PENDING and "阈值" in out.task.approval_reason

    # 调度器在跑也不会碰 pending 任务
    q.start_dispatcher()
    time.sleep(0.3)
    assert not smtp_server.state.messages
    assert q.get_status(out.task.task_id)["status"] == "pending"

    # 拒绝路径：状态 rejected、收件人 skipped
    out2 = q.submit(kind="bulk", from_addr=None, to=_recips(3), cc=[], subject="s2", body="b")
    assert q.reject(out2.task.task_id, "测试员", "名单有误")
    assert all(r["status"] == RecipientStatus.SKIPPED.value for r in q.repo.get_recipients(out2.task.task_id))

    # 审批通过 → 调度器自动发送
    assert q.approve(out.task.task_id, "测试员")
    row = _wait_terminal(q.repo, out.task.task_id)
    assert row["status"] == TaskStatus.SUCCESS.value and row["approved_by"] == "测试员"
    assert len(smtp_server.state.messages) == 3
    q.stop_dispatcher(timeout=5)


def test_partial_failure_writes_bounce(queue, smtp_server):
    smtp_server.state.refuse_rcpts = ["u1@example.com"]
    out = queue.submit(kind="bulk", from_addr=None, to=_recips(4), cc=[], subject="s", body="b")
    result = queue.dispatch_task(out.task.task_id)
    assert result["status"] == TaskStatus.PARTIAL_FAILED.value
    assert result["success_count"] == 3 and result["failed_count"] == 1
    assert result["failed_samples"][0]["email"] == "u1@example.com"
    bounces = queue.repo.list_bounces(out.task.task_id)
    assert len(bounces) == 1 and bounces[0]["error_code"] == "550"


def test_task_level_smtp_outage_marks_all_failed(tmp_path):
    st = make_settings(tmp_path, smtp_host="127.0.0.1", smtp_port=free_port(), smtp_max_retries=1, smtp_timeout=1)
    q = build_context(st).queue
    out = q.submit(kind="bulk", from_addr=None, to=_recips(2), cc=[], subject="s", body="b")
    result = q.dispatch_task(out.task.task_id)
    assert result["status"] == TaskStatus.FAILED.value and result["failed_count"] == 2
    assert len(q.repo.list_bounces(out.task.task_id)) == 2
    assert result["error_message"]   # 任务级错误已记录（连接被拒 / 超时）


def test_validation_failure(queue, tmp_path):
    bad = tmp_path / "evil.exe"
    bad.write_bytes(b"MZ")
    with pytest.raises(ValidationFailed) as ei:
        queue.submit(kind="bulk", from_addr=None, to=_recips(2), cc=[], subject="s", body="b", attachments=[str(bad)])
    assert any("黑名单" in e for e in ei.value.errors)


def test_stop_requeues_and_resumes(queue, smtp_server):
    out = queue.submit(kind="bulk", from_addr=None, to=_recips(4), cc=[], subject="s", body="b")
    queue.stop_event.set()
    result = queue.dispatch_task(out.task.task_id)
    assert result["status"] == TaskStatus.APPROVED.value          # 回到队列
    assert result["recipient_counts"]["pending"] == 4 and not smtp_server.state.messages
    queue.stop_event.clear()
    result = queue.dispatch_task(out.task.task_id)
    assert result["status"] == TaskStatus.SUCCESS.value and len(smtp_server.state.messages) == 4


def test_recover_stale_sending_tasks(queue, smtp_server):
    out = queue.submit(kind="bulk", from_addr=None, to=_recips(2), cc=[], subject="s", body="b")
    queue.repo.claim_for_sending(out.task.task_id)   # 模拟进程崩溃时停在 sending
    recovered = queue.repo.recover_stale_sending_tasks()
    assert recovered == [out.task.task_id]
    assert queue.repo.get_task_row(out.task.task_id)["status"] == TaskStatus.APPROVED.value


def test_cancel_pending(queue):
    out = queue.submit(kind="bulk", from_addr=None, to=_recips(1), cc=[], subject="s", body="b")
    assert queue.cancel(out.task.task_id, "ops")
    assert queue.repo.get_task_row(out.task.task_id)["status"] == TaskStatus.CANCELLED.value
    assert queue.dispatch_task(out.task.task_id) is None       # 已取消的任务不能再发送


# ======================================================================
# HTTP 层（真实 uvicorn + MCP 客户端）
# ======================================================================
@pytest.fixture
def http_server(tmp_path, smtp_server):
    """启动真实 HTTP 服务（带 API Key）。yield (base_url, context)。"""
    st = make_settings(tmp_path, smtp_server, api_keys="test-key-123", approval_required_domains="qq.com")
    ctx = build_context(st)
    app = create_app(ctx)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    else:
        raise RuntimeError("server did not start")
    yield f"http://127.0.0.1:{port}", ctx
    server.should_exit = True
    thread.join(15)


async def _mcp_session(url: str, key: str | None):
    """建立 MCP 会话；返回 (client, session) 上下文。"""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    headers = {"Authorization": f"Bearer {key}"} if key else {}
    http = httpx2.AsyncClient(headers=headers)
    ctxmgr = streamable_http_client(url, http_client=http)
    read, write, *_ = await ctxmgr.__aenter__()
    session = ClientSession(read, write)
    await session.__aenter__()
    await session.initialize()
    return ctxmgr, session


def test_health_is_public_and_mcp_requires_key(http_server):
    url, _ = http_server
    assert httpx.get(f"{url}/health").status_code == 200
    r = httpx.post(f"{url}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                   headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401 and b"unauthorized" in r.content
    r = httpx.post(f"{url}/mcp", json={}, headers={"Authorization": "Bearer wrong-key",
                                                   "Accept": "application/json, text/event-stream"})
    assert r.status_code == 401


async def test_mcp_client_tools_end_to_end(http_server):
    url, ctx = http_server
    url = f"{url}/mcp"
    cm, session = await _mcp_session(url, "test-key-123")
    try:
        tools = await session.list_tools()
        names = {t.name for t in tools.tools}
        assert names == {"send_email", "send_bulk_email", "get_email_task", "list_email_tasks"}

        # 1) 单发：同步完成
        res = await session.call_tool("send_email", {"to": ["single@example.com"], "subject": "单发", "body": "hi"})
        data = res.structured_content
        assert data["ok"] and data["status"] == "success", data

        # 2) 群发：命中需审批域名 → pending
        res = await session.call_tool("send_bulk_email", {
            "to": ["a@qq.com", "b@qq.com", "c@example.com"], "subject": "群发", "body": "hello"})
        data = res.structured_content
        assert data["status"] == TaskStatus.PENDING.value and data["need_approval"], data
        task_id = data["task_id"]
        assert ctx.queue.approve(task_id, "测试员")
        _wait_terminal(ctx.repo, task_id)

        # 3) 查询进度
        res = await session.call_tool("get_email_task", {"task_id": task_id})
        detail = res.structured_content
        assert detail["status"] == "success" and detail["recipient_counts"]["success"] == 3

        # 4) 群发免审批 + 等待完成
        res = await session.call_tool("send_bulk_email", {
            "to": _recips(4), "subject": "免审批", "body": "x", "send_mode": "bcc", "wait_for_completion": True})
        assert res.structured_content["status"] == "success", res.structured_content

        # 5) 校验失败以结构化数据返回而非崩溃
        res = await session.call_tool("send_email", {"to": ["bad"], "subject": "x", "body": "y"})
        assert res.structured_content["status"] == "validation_failed"

        # 6) 列表
        res = await session.call_tool("list_email_tasks", {"limit": 10})
        assert res.structured_content["count"] >= 3
    finally:
        await session.__aexit__(None, None, None)
        await cm.__aexit__(None, None, None)


async def test_x_api_key_header_accepted(http_server):
    url, _ = http_server
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    http = httpx2.AsyncClient(headers={"X-API-Key": "test-key-123"})
    async with streamable_http_client(f"{url}/mcp", http_client=http) as (read, write, *_):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert "send_email" in {t.name for t in tools.tools}
