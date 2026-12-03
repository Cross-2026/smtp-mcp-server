"""
MCP 工具：send_bulk_email —— 批量群发（核心工具）。

流程：
    校验 → 入库 → (需审批 ? PENDING 等人工 : APPROVED) → 后台调度器分批限流发送

参数要点：
- send_mode='individual'：每人单独一封（默认，收件人互不可见）；'bcc'：多人密送合并为一封。
- wait_for_completion=false：立即返回 task_id，Agent 可用 get_email_task 轮询；true：阻塞到完成或超时。
- 收件人数上限、审批阈值、分批大小、限流速率全部由服务端配置决定，Agent 无法绕过。
"""

from __future__ import annotations

import asyncio
from typing import List, Optional

from src.models.enums import SendMode, TaskKind
from src.service.queue_service import QueueService
from src.service.validator_service import ValidationFailed
from src.tools.send_email import _await_terminal, _handle_validation_failed
from src.tools.task_query import TaskResult
from src.utils.logger import get_logger

log = get_logger(__name__)

# wait_for_completion=true 时的最长等待时间（秒）
BULK_WAIT_TIMEOUT_SECONDS = 600.0

DESCRIPTION = (
    "批量发送邮件给多个收件人（核心群发工具）。服务端会自动分批、限流、记录每个收件人的结果。"
    "参数：to=收件人列表，subject，body（body_html=true 时为 HTML），cc（可选），"
    "attachments=服务端本地文件绝对路径列表（可选），"
    "send_mode='individual'（每人一封，默认，互不可见）或 'bcc'（多人密送一封），"
    "wait_for_completion=false 立即返回 task_id（推荐，之后用 get_email_task 查询），true 则等待发送完成。"
    "收件人数达到审批阈值或命中需审批域名时会返回 status=pending，必须人工审批后才会发送。"
    "无需 SMTP 凭证。"
)


async def send_bulk_email(
    queue: QueueService,
    *,
    to: List[str],
    subject: str,
    body: str,
    cc: Optional[List[str]] = None,
    body_html: bool = False,
    attachments: Optional[List[str]] = None,
    send_mode: str = SendMode.INDIVIDUAL.value,
    wait_for_completion: bool = False,
    from_addr: Optional[str] = None,
    created_by: str = "agent",
) -> TaskResult:
    """纯 Python 实现（便于单测），由 register_send_bulk_email 注册为 MCP 工具。"""
    # 发送模式白名单校验（Agent 传字符串）
    try:
        mode = SendMode(str(send_mode).lower())
    except ValueError:
        return {"ok": False, "status": "validation_failed",
                "errors": [f"send_mode 只能是 {[m.value for m in SendMode]}，收到 {send_mode!r}"]}

    try:
        outcome = await asyncio.to_thread(
            queue.submit, kind=TaskKind.BULK, from_addr=from_addr, to=to, cc=cc or [], subject=subject,
            body=body, body_html=body_html, attachments=attachments or [], send_mode=mode,
            created_by=created_by,
        )
    except ValidationFailed as exc:
        return _handle_validation_failed(queue, exc, subject)

    task = outcome.task
    base: TaskResult = {
        "ok": True, "task_id": task.task_id, "status": task.status.value,
        "need_approval": task.need_approval, "approval_reason": task.approval_reason,
        "recipient_count": task.recipient_count, "send_mode": task.send_mode.value,
        "batch_size": task.batch_size,
    }
    if task.need_approval:
        base["message"] = (
            f"收件人 {task.recipient_count} 人，已进入审批队列（{task.approval_reason}）。"
            f"管理员执行 `smtp-mcp-admin approve {task.task_id}` 后由后台调度器分批发送。"
        )
        return base

    if not wait_for_completion:
        base["message"] = "任务已入队，后台调度器将按批次限流发送；用 get_email_task(task_id) 查询进度"
        return base

    result = await _await_terminal(queue, task.task_id, BULK_WAIT_TIMEOUT_SECONDS)
    result["ok"] = result.get("status") in ("success", "partial_failed")
    return result


def register_send_bulk_email(server, queue: QueueService) -> None:
    """把 send_bulk_email 注册到 MCPServer（闭包捕获 queue）。"""

    @server.tool(name="send_bulk_email", description=DESCRIPTION)
    async def _send_bulk_email(
        to: List[str],
        subject: str,
        body: str,
        cc: Optional[List[str]] = None,
        body_html: bool = False,
        attachments: Optional[List[str]] = None,
        send_mode: str = SendMode.INDIVIDUAL.value,
        wait_for_completion: bool = False,
        from_addr: Optional[str] = None,
    ) -> TaskResult:
        return await send_bulk_email(
            queue, to=to, subject=subject, body=body, cc=cc, body_html=body_html,
            attachments=attachments, send_mode=send_mode, wait_for_completion=wait_for_completion,
            from_addr=from_addr,
        )


__all__ = ["send_bulk_email", "register_send_bulk_email", "DESCRIPTION"]
