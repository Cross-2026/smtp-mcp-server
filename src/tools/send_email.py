"""
MCP 工具：send_email —— 发送单封邮件（少量收件人）。

行为：
- 收件人数少、未触发审批规则时：同步发送并直接返回结果（Agent 能立刻知道成败）；
- 命中审批规则（域名在需审批列表 / 人数达到阈值）：返回 pending 状态，等待人工用 CLI 审批。

工具入参里**没有**任何 SMTP 凭证字段：主机 / 账号 / 密码全部由服务端配置提供。
"""

from __future__ import annotations

import asyncio
from typing import List, Optional

from src.models.enums import TaskKind, TaskStatus
from src.service.queue_service import QueueService
from src.service.validator_service import ValidationFailed
from src.tools.task_query import TaskResult, _public_status
from src.utils.logger import get_logger

log = get_logger(__name__)

# 同步等待单封发送完成的最长时间（秒）；超过则返回当前状态而不是一直挂着
SEND_TIMEOUT_SECONDS = 120.0
_POLL_INTERVAL = 0.3

DESCRIPTION = (
    "发送一封邮件给少量收件人（通常 1~10 人）。"
    "参数：to=收件人列表（'a@b.c' 或 '名字 <a@b.c>'），subject，body（纯文本，或 body_html=true 时为 HTML），"
    "cc=抄送（可选），attachments=服务端本地文件的绝对路径列表（可选，会做大小/后缀/目录校验），"
    "from_addr 可省略（默认使用服务配置的发件地址）。"
    "无需 SMTP 凭证。若命中审批规则会返回 status=pending 并给出 task_id，需人工审批后才会发送。"
)


async def _await_terminal(queue: QueueService, task_id: str, timeout: float) -> TaskResult:
    """轮询直到任务进入终态或超时（用于同步等待场景）。"""
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        status = await asyncio.to_thread(queue.get_status, task_id)
        if status is None:
            return {"ok": False, "status": "not_found", "task_id": task_id}
        if TaskStatus(status["status"]).is_terminal:
            out = _public_status(status)
            out["ok"] = status["status"] == TaskStatus.SUCCESS.value
            return out
        if asyncio.get_event_loop().time() >= deadline:
            out = _public_status(status)
            out["ok"] = False
            out["note"] = f"等待 {timeout:.0f}s 仍未完成，已转后台继续发送，可稍后用 get_email_task 查询"
            return out
        await asyncio.sleep(_POLL_INTERVAL)


def _handle_validation_failed(queue: QueueService, exc: ValidationFailed, subject: str) -> TaskResult:
    """校验失败：返回结构化错误（不抛异常，便于 Agent 根据提示修正参数重试）。"""
    log.warning("send_email validation failed", extra={"errors": exc.errors, "subject": subject[:80]})
    return {"ok": False, "status": "validation_failed", "errors": exc.errors,
            "hint": "请根据 errors 修正参数后重试；附件需为服务端可访问的绝对路径"}


async def send_email(
    queue: QueueService,
    *,
    to: List[str],
    subject: str,
    body: str,
    cc: Optional[List[str]] = None,
    body_html: bool = False,
    attachments: Optional[List[str]] = None,
    from_addr: Optional[str] = None,
    created_by: str = "agent",
) -> TaskResult:
    """纯 Python 实现（便于单测），由 register_send_email 注册为 MCP 工具。"""
    try:
        outcome = await asyncio.to_thread(
            queue.submit, kind=TaskKind.SINGLE, from_addr=from_addr, to=to, cc=cc or [], subject=subject,
            body=body, body_html=body_html, attachments=attachments or [], created_by=created_by,
        )
    except ValidationFailed as exc:
        return _handle_validation_failed(queue, exc, subject)

    task = outcome.task
    if task.need_approval:
        return {
            "ok": True, "status": task.status.value, "task_id": task.task_id,
            "need_approval": True, "approval_reason": task.approval_reason,
            "message": "任务已进入审批队列，管理员执行 `smtp-mcp-admin approve <task_id>` 后才会发送",
            "recipient_count": task.recipient_count,
        }

    # 免审批：尝试在本请求内同步发送；若后台调度器抢先认领，则轮询等待其完成
    result = await asyncio.to_thread(queue.dispatch_task, task.task_id)
    if result is None:
        result = await _await_terminal(queue, task.task_id, SEND_TIMEOUT_SECONDS)
    else:
        result = _public_status(result)
        result["ok"] = result.get("status") == TaskStatus.SUCCESS.value
    return result


def register_send_email(server, queue: QueueService) -> None:
    """把 send_email 注册到 MCPServer（闭包捕获 queue）。"""

    @server.tool(name="send_email", description=DESCRIPTION)
    async def _send_email(
        to: List[str],
        subject: str,
        body: str,
        cc: Optional[List[str]] = None,
        body_html: bool = False,
        attachments: Optional[List[str]] = None,
        from_addr: Optional[str] = None,
    ) -> TaskResult:
        return await send_email(
            queue, to=to, subject=subject, body=body, cc=cc, body_html=body_html,
            attachments=attachments, from_addr=from_addr,
        )


__all__ = ["send_email", "register_send_email", "DESCRIPTION"]
