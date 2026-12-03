"""
枚举定义：任务状态机、发送模式等。

任务状态流转（TaskStatus）：

    ┌──────────┐  需审批   ┌──────────┐  审批通过  ┌──────────┐
    │ 创建任务 ─┼─────────▶│ PENDING  ───────────▶│ APPROVED │
    └──────────┘           └────┬─────┘            └────┬─────┘
                                │ 审批拒绝               │ 调度器认领
                                ▼                       ▼
                           ┌──────────┐            ┌──────────┐
                           │ REJECTED │            │ SENDING  │
                           └──────────┘            └────┬─────┘
                                                        │ 全部发送完成
                                       ┌────────────────┼──────────────────┐
                                       ▼                ▼                  ▼
                                 ┌──────────┐  ┌───────────────┐  ┌──────────┐
                                 │ SUCCESS  │  │ PARTIAL_FAILED│  ┌──────────┐
                                 └──────────┘  └───────────────┘  └──────────┘
    PENDING / APPROVED 状态可被人工 CANCELLED（发送中不可取消）。
"""

from enum import Enum


class TaskStatus(str, Enum):
    """邮件任务状态（继承 str，便于直接 JSON 序列化与数据库存储）。"""

    PENDING = "pending"              # 等待人工审批
    APPROVED = "approved"            # 已审批，等待调度器发送
    REJECTED = "rejected"            # 审批被拒绝
    SENDING = "sending"              # 调度器已认领，正在发送
    SUCCESS = "success"              # 全部发送成功
    PARTIAL_FAILED = "partial_failed"  # 部分发送成功
    FAILED = "failed"                # 全部失败 / 发送前异常
    CANCELLED = "cancelled"          # 人工取消

    @property
    def is_terminal(self) -> bool:
        """终态：不再发生变化。"""
        return self in {
            TaskStatus.SUCCESS,
            TaskStatus.PARTIAL_FAILED,
            TaskStatus.FAILED,
            TaskStatus.REJECTED,
            TaskStatus.CANCELLED,
        }

    @property
    def is_cancellable(self) -> bool:
        """允许人工取消的状态。"""
        return self in {TaskStatus.PENDING, TaskStatus.APPROVED}


class TaskKind(str, Enum):
    """任务类型：单发 / 批量。"""

    SINGLE = "single"
    BULK = "bulk"


class SendMode(str, Enum):
    """
    批量发送模式：

    - INDIVIDUAL：每人单独一封（收件人互不可见，默认，更安全）
    - BCC：多个收件人放进密送，一封邮件发给一批人（更省配额，但 SMTP 服务器可能按人数计费/限流）
    """

    INDIVIDUAL = "individual"
    BCC = "bcc"


class RecipientStatus(str, Enum):
    """单个收件人的投递状态。"""

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"              # 任务被取消/拒绝后未发送
