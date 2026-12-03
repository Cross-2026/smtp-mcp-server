"""Pydantic 数据模型与枚举：邮件任务、收件人、附件、任务状态。"""

from src.models.email_task import Attachment, EmailTask, Recipient
from src.models.enums import RecipientStatus, SendMode, TaskKind, TaskStatus

__all__ = [
    "Attachment",
    "EmailTask",
    "Recipient",
    "RecipientStatus",
    "SendMode",
    "TaskKind",
    "TaskStatus",
]
