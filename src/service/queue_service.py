"""
任务队列服务：提交、审批、分批、限流、后台调度。

核心流程：
    submit() ──校验──▶ 入库（PENDING 需审批 / APPROVED 免审批）
                                   │
                     人工 approve() ─┘ (CLI)
                                   ▼
    dispatcher 线程循环：next_approved → claim(SENDING) → 分批 → 限流 → SMTP → 更新明细 → 终态

设计要点：
- 分批：INDIVIDUAL 模式每人一封、每 batch_size 封为一批；BCC 模式每 max_recipients_per_mail 人合成一封。
- 限流：令牌桶（RATE_LIMIT_PER_MINUTE），按「信封收件人数」计费，批间再间隔 BATCH_INTERVAL_SECONDS。
- 幂等与恢复：状态流转全部原子更新；停机时未发完的任务回到 APPROVED，重启后续发，已成功的不会重发。
- 线程安全：仓储每次操作独立连接；限流器带锁；调度线程与 MCP 请求线程互不共享可变状态。
"""

from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, TypeVar

from src.config import Settings
from src.models.email_task import EmailTask, Recipient
from src.models.enums import RecipientStatus, SendMode, TaskKind, TaskStatus
from src.service.smtp_service import SMTPResult, SMTPService
from src.service.validator_service import ValidationFailed, ValidatorService, ValidationResult
from src.storage.task_repo import TaskRepository
from src.utils.logger import get_logger
from src.utils.mime_helper import build_message

log = get_logger(__name__)

T = TypeVar("T")


# ----------------------------------------------------------------------
# 纯函数：分批
# ----------------------------------------------------------------------
def split_into_batches(items: Sequence[T], batch_size: int) -> List[List[T]]:
    """
    把列表按 batch_size 切成若干块（纯函数，便于单测）。
    batch_size <= 0 时视为 1；空列表返回 []。
    """
    size = max(1, int(batch_size))
    return [list(items[i:i + size]) for i in range(0, len(items), size)]


def plan_batches(recipient_rows: Sequence[Dict[str, Any]], mode: SendMode,
                 batch_size: int, max_per_mail: int) -> List[List[Dict[str, Any]]]:
    """
    根据发送模式把「待发送的 to 收件人明细行」划分成批次。

    - INDIVIDUAL：每 batch_size 人为一批（批内每人单独一封邮件，批与批之间限流间隔）；
    - BCC：每 min(max_per_mail, batch_size) 人合并为一封密送邮件，每封自成一批。
    """
    if not recipient_rows:
        return []
    if mode == SendMode.BCC:
        per_mail = max(1, min(int(max_per_mail), int(batch_size)))
        return split_into_batches(recipient_rows, per_mail)
    return split_into_batches(recipient_rows, batch_size)


# ----------------------------------------------------------------------
# 限流器：令牌桶
# ----------------------------------------------------------------------
class RateLimiter:
    """
    线程安全的令牌桶限流器。

    capacity = rate_limit_per_minute；按时间均匀补充；acquire(n) 在令牌不足时阻塞等待。
    n 超过容量时按容量处理（避免永久等待）。
    """

    def __init__(self, per_minute: int) -> None:
        self.capacity = float(max(1, per_minute))
        self.rate = self.capacity / 60.0            # 每秒补充令牌数
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self, n: int = 1) -> float:
        """获取 n 个令牌，返回实际等待秒数。"""
        n = min(float(n), self.capacity)
        waited = 0.0
        with self.lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= n:
                    self.tokens -= n
                    return waited
                # 睡在锁内：其他线程本来也得排队，语义一致
                need = (n - self.tokens) / self.rate
                time.sleep(need)
                waited += need


@dataclass
class SubmitOutcome:
    """提交结果：任务对象 + 校验信息。"""

    task: EmailTask
    validation: ValidationResult

    @property
    def need_approval(self) -> bool:
        return self.task.need_approval


# ----------------------------------------------------------------------
# 队列服务
# ----------------------------------------------------------------------
class QueueService:
    """任务队列：对外提供提交 / 审批 / 调度 / 查询。"""

    def __init__(self, repo: TaskRepository, validator: Optional[ValidatorService] = None,
                 smtp: Optional[SMTPService] = None, settings: Optional[Settings] = None) -> None:
        self.settings = settings or Settings()
        self.repo = repo
        self.validator = validator or ValidatorService(self.settings)
        self.smtp = smtp or SMTPService(self.settings)
        self.rate_limiter = RateLimiter(self.settings.rate_limit_per_minute)
        self.stop_event = threading.Event()
        self._threads: List[threading.Thread] = []

    # ==================================================================
    # 提交
    # ==================================================================
    def submit(
        self,
        *,
        kind: TaskKind,
        from_addr: Optional[str],
        to: Iterable[object],
        cc: Iterable[object],
        subject: str,
        body: str,
        body_html: bool = False,
        attachments: Optional[Sequence[str]] = None,
        send_mode: SendMode = SendMode.INDIVIDUAL,
        created_by: str = "agent",
        approval_note: str = "",
    ) -> SubmitOutcome:
        """
        校验并入库一个任务。校验失败抛 ValidationFailed（含全部错误）。

        - need_approval=True  → status=PENDING，等待人工审批；
        - need_approval=False → status=APPROVED，调度器会自动发送。
        """
        # 允许传枚举或字符串（TaskKind 是 str 枚举）
        kind = TaskKind(kind)
        to_list, cc_list, sender, atts, validation = self.validator.validate_request(
            kind=kind.value, from_addr=from_addr, to=to, cc=cc, attachments=list(attachments or []),
            body=body, subject=subject,
        )
        if not validation.passed:
            raise ValidationFailed(validation.errors)

        # 发件显示名：仅当使用默认发件地址时套用配置的显示名
        from_name = self.settings.default_from_name if sender == self.settings.default_from.strip().lower() else ""

        task = EmailTask(
            kind=kind,
            from_addr=sender,
            from_name=from_name,
            to=to_list,
            cc=cc_list,
            subject=subject.strip(),
            body=body,
            body_html=body_html,
            attachments=atts,
            send_mode=send_mode,
            batch_size=self.settings.batch_size if send_mode == SendMode.INDIVIDUAL
            else min(self.settings.batch_size, self.settings.max_recipients_per_mail),
            status=TaskStatus.PENDING if validation.need_approval else TaskStatus.APPROVED,
            need_approval=validation.need_approval,
            approval_reason=validation.approval_reason,
            total_count=len(to_list) + len(cc_list),
            created_by=created_by,
        )
        if approval_note:
            task.approval_reason = f"{task.approval_reason}; {approval_note}".strip("; ")
        self.repo.create_task(task)
        return SubmitOutcome(task=task, validation=validation)

    # ==================================================================
    # 审批
    # ==================================================================
    def approve(self, task_id: str, approved_by: str) -> bool:
        return self.repo.approve(task_id, approved_by)

    def reject(self, task_id: str, approved_by: str, reason: str = "") -> bool:
        return self.repo.reject(task_id, approved_by, reason)

    def cancel(self, task_id: str, operator: str, reason: str = "") -> bool:
        return self.repo.cancel(task_id, operator, reason)

    # ==================================================================
    # 调度
    # ==================================================================
    def dispatch_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """
        完整执行一个任务（阻塞）。返回任务摘要；若认领失败（已被别的 worker 拿走）返回 None。
        """
        if not self.repo.claim_for_sending(task_id):
            return None
        task = self.repo.get_task(task_id)
        if task is None:
            return None

        rows = self.repo.get_recipients(task_id, status=RecipientStatus.PENDING)
        to_rows = [r for r in rows if r["kind"] == "to"]
        cc_rows = [r for r in rows if r["kind"] == "cc"]
        batches = plan_batches(to_rows, task.send_mode, task.batch_size, self.settings.max_recipients_per_mail)
        # 回填批次号，便于日志 / 排查时对照
        self.repo.assign_batch_indexes([(r["id"], i) for i, b in enumerate(batches) for r in b])
        log.info("dispatch start", extra={"task_id": task_id, "mode": task.send_mode.value,
                                          "recipients": len(to_rows), "cc": len(cc_rows), "batches": len(batches)})

        task_error = ""
        cc_envelope_sent = False      # 抄送人只在第一封邮件的信封里出现一次
        try:
            with self.smtp.session() as sess:
                for i, batch in enumerate(batches):
                    if self.stop_event.is_set():
                        break
                    # ---- 限流：按信封收件人数计费 ----
                    envelope_count = len(batch) + (len(cc_rows) if not cc_envelope_sent else 0)
                    waited = self.rate_limiter.acquire(envelope_count)
                    if waited > 0:
                        log.debug("rate limited", extra={"task_id": task_id, "batch": i, "waited": round(waited, 2)})

                    if task.send_mode == SendMode.BCC:
                        cc_in_envelope = [] if cc_envelope_sent else cc_rows
                        result = self._send_bcc(sess, task, batch, cc_rows, cc_in_envelope)
                    else:
                        cc_in_envelope = [] if cc_envelope_sent else cc_rows
                        result = self._send_individual(sess, task, batch, cc_rows, cc_in_envelope)
                    cc_envelope_sent = cc_envelope_sent or bool(cc_rows)
                    self.repo.apply_results(task.task_id, result)
                    self._record(task, i, batch, result)

                    # ---- 批间间隔（最后一批不等）----
                    if i < len(batches) - 1 and not self.stop_event.is_set():
                        time.sleep(self.settings.batch_interval_seconds)
        except Exception as exc:  # 连接失败等任务级异常
            task_error = f"{type(exc).__name__}: {exc}"
            log.error("dispatch failed", extra={"task_id": task_id, "error": task_error,
                                                "trace": traceback.format_exc()})

        # ---- 收尾 ----
        # 只要收到停机信号且还有未发的人，就放回队列，下次续发（已成功的不会重发）
        if self.stop_event.is_set() and self.repo.count_recipients(task_id, RecipientStatus.PENDING):
            self.repo.requeue_task(task_id)
            log.info("dispatch interrupted, requeued", extra={"task_id": task_id})
            return self.get_status(task_id)

        remaining_pending = self.repo.count_recipients(task_id, RecipientStatus.PENDING)
        if remaining_pending:
            # 任务级异常导致未尝试的收件人：标记失败并记录退信
            self._fail_remaining(task_id, task_error or "发送中断")
        ok = self.repo.count_recipients(task_id, RecipientStatus.SUCCESS)
        bad = self.repo.count_recipients(task_id, RecipientStatus.FAILED)
        if ok and not bad:
            status = TaskStatus.SUCCESS
        elif ok:
            status = TaskStatus.PARTIAL_FAILED
        else:
            status = TaskStatus.FAILED
        self.repo.finish_task(task_id, status, task_error)
        return self.get_status(task_id)

    def _send_individual(self, sess, task: EmailTask, batch, cc_rows, cc_envelope) -> SMTPResult:
        """
        INDIVIDUAL：批内每个收件人单独构建一封邮件、单独投递、单独记录结果。
        返回一个聚合的 SMTPResult（accepted / refused 按收件人邮箱汇总）。
        """
        cc_recipients = [Recipient(email=r["email"], name=r["name"]) for r in cc_rows]
        cc_envelope_addrs = [r["email"] for r in cc_envelope]
        aggregate = SMTPResult(message_id="")
        for row in batch:
            if self.stop_event.is_set():
                break
            rcpt = Recipient(email=row["email"], name=row["name"])
            msg = build_message(
                from_addr=task.from_addr, from_name=task.from_name, subject=task.subject,
                body=task.body, body_html=task.body_html, to=[rcpt], cc=cc_recipients,
                attachments=task.attachments,
            )
            # 抄送人只进入第一封邮件的信封（避免每个收件人都让抄送人收到一份）
            envelope = [rcpt.email, *cc_envelope_addrs]
            cc_envelope_addrs = []
            res = self.smtp.send_with_retry(sess, task.from_addr, envelope, msg)
            aggregate.accepted.extend(res.accepted)
            aggregate.refused.update(res.refused)
            aggregate.attempts += res.attempts
            if not res.ok and not res.accepted:
                aggregate.error = res.error or aggregate.error
        return aggregate

    def _send_bcc(self, sess, task: EmailTask, batch, cc_rows, cc_envelope) -> SMTPResult:
        """
        BCC：整批收件人合成一封密送邮件（邮件头不暴露收件人）。
        """
        bcc = [Recipient(email=r["email"], name=r["name"]) for r in batch]
        cc_recipients = [Recipient(email=r["email"], name=r["name"]) for r in cc_rows]
        msg = build_message(
            from_addr=task.from_addr, from_name=task.from_name, subject=task.subject,
            body=task.body, body_html=task.body_html, cc=cc_recipients, attachments=task.attachments,
            bcc_recipients=bcc,
        )
        envelope = [r["email"] for r in batch] + [r["email"] for r in cc_envelope]
        return self.smtp.send_with_retry(sess, task.from_addr, envelope, msg)

    def _record(self, task: EmailTask, batch_index: int, batch, result: SMTPResult) -> None:
        """打印结构化批次日志（便于按 task_id 追踪）。"""
        log.info("batch sent", extra={
            "task_id": task.task_id, "batch": batch_index,
            "size": len(batch), "accepted": len(result.accepted), "refused": len(result.refused),
            "attempts": result.attempts, "error": result.error[:300],
        })

    def _fail_remaining(self, task_id: str, reason: str) -> None:
        """把还没尝试的收件人标记为失败（任务级异常时调用）。"""
        rows = self.repo.get_recipients(task_id, status=RecipientStatus.PENDING)
        for r in rows:
            self.repo.update_recipient(r["id"], RecipientStatus.FAILED, error_message=reason)
            self.repo.add_bounce(task_id, r["email"], "", reason)

    # ==================================================================
    # 后台调度线程
    # ==================================================================
    def start_dispatcher(self, name: str = "dispatcher") -> None:
        """启动后台调度线程（守护线程，进程退出自动结束）。"""
        self.stop_event.clear()
        t = threading.Thread(target=self.run_dispatcher, args=(name,), name=name, daemon=True)
        t.start()
        self._threads.append(t)
        log.info("dispatcher started", extra={"thread_name": name})

    def stop_dispatcher(self, timeout: Optional[float] = None) -> None:
        """通知调度线程停止并等待当前批次收尾。"""
        self.stop_event.set()
        for t in self._threads:
            t.join(timeout or self.settings.dispatcher_shutdown_timeout)
        self._threads.clear()
        log.info("dispatcher stopped")

    def run_dispatcher(self, name: str = "dispatcher") -> None:
        """
        调度循环（可被 MCP 进程内的线程调用，也可由 `smtp-mcp-admin worker` 独立进程调用）。

        1. 启动时恢复停留在 SENDING 的任务；
        2. 循环：取队首 APPROVED 任务 → dispatch_task；无任务则等待 poll_interval。
        """
        recovered = self.repo.recover_stale_sending_tasks()
        if recovered:
            log.info("recovered stale tasks", extra={"task_ids": recovered})
        while not self.stop_event.is_set():
            try:
                task_id = self.repo.next_approved_task_id()
                if task_id:
                    self.dispatch_task(task_id)
                    continue
            except Exception as exc:
                # 调度循环本身不能被单个任务的异常打断；记录完整堆栈后继续轮询
                log.error("dispatcher loop error", extra={"error": str(exc)},
                          exc_info=True)
            self.stop_event.wait(self.settings.dispatcher_poll_interval)
        log.info("dispatcher loop exited", extra={"thread_name": name})

    # ==================================================================
    # 查询
    # ==================================================================
    def get_status(self, task_id: str) -> Optional[Dict[str, Any]]:
        """任务详情：摘要 + 各状态收件人数量 + 失败样例（最多 20 条）。"""
        row = self.repo.get_task_row(task_id)
        if row is None:
            return None
        row["need_approval"] = bool(row["need_approval"])
        recipients = self.repo.get_recipients(task_id)
        counts = {"pending": 0, "success": 0, "failed": 0, "skipped": 0}
        failed_samples: List[Dict[str, str]] = []
        for r in recipients:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
            if r["status"] == RecipientStatus.FAILED.value and len(failed_samples) < 20:
                failed_samples.append({"email": r["email"], "error": (r["error_message"] or "")[:200]})
        row["recipient_counts"] = counts
        row["failed_samples"] = failed_samples
        row["batches"] = self._batch_count(row)
        return row

    def _batch_count(self, row: Dict[str, Any]) -> int:
        mode = SendMode(row["send_mode"])
        size = int(row["batch_size"])
        if mode == SendMode.BCC:
            size = min(size, self.settings.max_recipients_per_mail)
        return -(-int(row["total_count"]) // max(1, size))


__all__ = ["QueueService", "RateLimiter", "split_into_batches", "plan_batches", "SubmitOutcome"]
