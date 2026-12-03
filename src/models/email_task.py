"""
邮件任务的数据模型。

分层说明：
- `Recipient` / `Attachment`：最小单元，分别描述一个收件人、一个附件。
- `EmailTask`：一次发送请求（无论单发还是批量）的完整快照，也是入库的主要载体。

安全约束（在模型层就挡住非法输入）：
- 主题/正文长度有上限，防止 Agent 误传超大内容。
- 附件字段只接受「本地绝对路径」，由 validator_service 做沙箱与后缀校验。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Dict, List, Optional

from pydantic import BaseModel, EmailStr, Field, field_validator

from src.models.enums import RecipientStatus, SendMode, TaskKind, TaskStatus


def _uuid() -> str:
    """生成任务 ID（32 位无连字符 UUID，便于在命令行里拷贝）。"""
    return uuid.uuid4().hex


def _now_iso() -> str:
    """统一的 UTC ISO8601 时间戳（带 tz，入库为 TEXT，SQLite/Postgres 通用）。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Recipient(BaseModel):
    """单个收件人。"""

    email: EmailStr
    name: str = Field(default="", description="显示名，可为空")

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        # 显示名去掉首尾空白并限制长度，防止构造超长头部
        return v.strip()[:100]

    def format_address(self) -> str:
        """返回 "显示名 <邮箱>" 形式；无显示名时只返回邮箱。"""
        return f"{self.name} <{self.email}>" if self.name else str(self.email)


class Attachment(BaseModel):
    """
    附件（校验后的形态）。

    `path` 为解析后的绝对路径；`size` 为字节数；`sha256` 用于日志审计与去重。
    """

    path: str
    filename: str
    size: int = 0
    sha256: str = ""


class EmailTask(BaseModel):
    """一次邮件发送任务。"""

    # ---- 标识 ----
    task_id: str = Field(default_factory=_uuid)
    kind: TaskKind = TaskKind.SINGLE

    # ---- 内容 ----
    from_addr: str = Field(description="发件地址，必须等于 default_from 或在 allowed_from_addresses 内")
    from_name: str = Field(default="", max_length=100)
    to: List[Recipient] = Field(min_length=1, description="收件人列表")
    cc: List[Recipient] = Field(default_factory=list, description="抄送列表")
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=200_000)
    body_html: bool = Field(default=False, description="body 是否为 HTML")
    attachments: List[Attachment] = Field(default_factory=list)

    # ---- 发送策略 ----
    send_mode: SendMode = SendMode.INDIVIDUAL
    batch_size: int = Field(default=20, description="每批收件人数")

    # ---- 状态 ----
    status: TaskStatus = TaskStatus.PENDING
    need_approval: bool = Field(default=False, description="是否需要人工审批")
    approval_reason: str = Field(default="", description="需要审批的原因，供审批人参考")
    approved_by: str = Field(default="", max_length=100)
    approved_at: Optional[str] = None

    total_count: int = Field(default=0, description="收件人总数")
    success_count: int = Field(default=0)
    failed_count: int = Field(default=0)
    error_message: str = Field(default="", description="任务级错误（如发送前异常）")

    # ---- 时间 ----
    created_at: str = Field(default_factory=_now_iso)
    updated_at: str = Field(default_factory=_now_iso)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None

    # 请求方标识（如 WorkBuddy、API Key 的哈希前缀），用于审计
    created_by: str = Field(default="unknown", max_length=100)

    @field_validator("subject")
    @classmethod
    def _no_header_injection(cls, v: str) -> str:
        # 过滤 CR/LF，防止把换行注入到邮件头（header injection）
        if "\r" in v or "\n" in v:
            raise ValueError("subject 不能包含换行符")
        return v.strip()

    @property
    def recipient_count(self) -> int:
        """实际收件人数（to + cc）。"""
        return len(self.to) + len(self.cc)

    def touch(self) -> None:
        """更新 updated_at 时间戳（任何状态变化后调用）。"""
        self.updated_at = _now_iso()

    def summary(self) -> Dict[str, object]:
        """
        返回给 Agent 的任务摘要（不含正文、附件内容等大字段）。
        正文原文不回传，避免 Agent 上下文被大量重复文本撑爆。
        """
        return {
            "task_id": self.task_id,
            "kind": self.kind.value,
            "status": self.status.value,
            "need_approval": self.need_approval,
            "approval_reason": self.approval_reason,
            "subject": self.subject,
            "from": self.from_addr,
            "recipient_count": self.recipient_count,
            "success_count": self.success_count,
            "failed_count": self.failed_count,
            "send_mode": self.send_mode.value,
            "attachment_count": len(self.attachments),
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "error_message": self.error_message,
        }


# 便于其他模块按名字引用
__all__ = ["Recipient", "Attachment", "EmailTask", "RecipientStatus"]
