"""
MCP 工具：只读查询 —— get_email_task / list_email_tasks。

给 Agent 提供任务进度与失败明细，便于在群发后汇报结果。全部为只读，不改变任何状态。
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from typing_extensions import TypedDict  # Python < 3.12 时 Pydantic 要求使用 typing_extensions 版本

from src.models.enums import TaskStatus
from src.service.queue_service import QueueService


class FailedSample(TypedDict):
    """失败收件人样例。"""

    email: str
    error: str


class TaskResult(TypedDict, total=False):
    """
    所有工具的统一返回结构（TypedDict 让 MCP 的 structuredContent 直接是本对象，
    而不是被 SDK 再包一层 {"result": ...}）。total=False 表示按场景只填部分字段。
    """

    ok: bool
    status: str                 # validation_failed / pending / success / partial_failed / failed / ...
    task_id: str
    kind: str
    subject: str
    from_addr: str
    need_approval: bool
    approval_reason: str
    approved_by: str
    message: str
    hint: str
    error: str
    errors: List[str]
    recipient_count: int
    success_count: int
    failed_count: int
    send_mode: str
    batch_size: int
    batches: int
    created_at: str
    started_at: str
    finished_at: str
    error_message: str
    recipient_counts: Dict[str, int]
    failed_samples: List[FailedSample]
    note: str


class TaskListResult(TypedDict):
    """list_email_tasks 的返回结构。"""

    ok: bool
    count: int
    tasks: List[Dict[str, Any]]
    error: str


GET_DESCRIPTION = (
    "查询一个邮件任务的进度与结果：状态、各状态收件人数、失败样例（最多 20 条，含退信原因）。"
    "task_id 由 send_email / send_bulk_email 返回。"
)
LIST_DESCRIPTION = (
    "列出最近的邮件任务（默认 50 条，按创建时间倒序）。status 可选："
    "pending / approved / rejected / sending / success / partial_failed / failed / cancelled。"
)


def _public_status(status: Dict[str, Any]) -> TaskResult:
    """把内部状态行裁剪成对 Agent 公开的固定字段。"""
    keys = ("task_id", "kind", "status", "subject", "from_addr", "need_approval", "approval_reason",
            "approved_by", "recipient_count", "total_count", "success_count", "failed_count", "send_mode",
            "batch_size", "batches", "created_at", "started_at", "finished_at", "error_message",
            "recipient_counts", "failed_samples")
    out: TaskResult = {k: status[k] for k in keys if k in status}  # type: ignore[misc]
    out.setdefault("recipient_count", status.get("total_count"))
    return out


async def get_email_task(queue: QueueService, task_id: str) -> TaskResult:
    """查询单个任务详情。"""
    result = await asyncio.to_thread(queue.get_status, task_id)
    if result is None:
        return {"ok": False, "status": "not_found", "error": f"任务 {task_id} 不存在"}
    out = _public_status(result)
    out["ok"] = True
    return out


async def list_email_tasks(queue: QueueService, status: Optional[str] = None, limit: int = 50) -> TaskListResult:
    """列出任务摘要。"""
    parsed: Optional[TaskStatus] = None
    if status:
        try:
            parsed = TaskStatus(str(status).lower())
        except ValueError:
            return {"ok": False, "count": 0, "tasks": [],
                    "error": f"未知状态 {status!r}，可选：{[s.value for s in TaskStatus]}"}
    rows = await asyncio.to_thread(queue.repo.list_tasks, parsed, max(1, min(int(limit), 500)), 0)
    return {"ok": True, "count": len(rows), "tasks": rows, "error": ""}


def register_task_query(server, queue: QueueService) -> None:
    """注册只读查询工具。"""

    @server.tool(name="get_email_task", description=GET_DESCRIPTION)
    async def _get(task_id: str) -> TaskResult:
        return await get_email_task(queue, task_id)

    @server.tool(name="list_email_tasks", description=LIST_DESCRIPTION)
    async def _list(status: Optional[str] = None, limit: int = 50) -> TaskListResult:
        return await list_email_tasks(queue, status, limit)


__all__ = ["get_email_task", "list_email_tasks", "register_task_query",
           "TaskResult", "TaskListResult", "FailedSample"]
