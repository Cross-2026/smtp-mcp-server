"""
任务仓储：邮件任务、收件人明细、退信记录、事件流水的 CRUD。

所有状态流转都通过这里的方法完成，保证：
1. 状态转换合法（例如只有 PENDING 才能被审批）；
2. 每次转换都写一条 send_events 审计记录；
3. 计数（success_count / failed_count）与明细表保持一致。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.models.email_task import Attachment, EmailTask, Recipient
from src.models.enums import RecipientStatus, TaskStatus
from src.storage.db import Database
from src.utils.logger import get_logger

log = get_logger(__name__)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# 任务列表中需要返回的摘要列（不含正文，避免列表接口过重）
_SUMMARY_COLUMNS = (
    "task_id, kind, status, need_approval, approval_reason, subject, from_addr, "
    "send_mode, batch_size, total_count, success_count, failed_count, approved_by, "
    "approved_at, error_message, created_by, created_at, updated_at, started_at, finished_at"
)


class TaskRepository:
    """邮件任务仓储。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ==================================================================
    # 任务：创建 / 查询
    # ==================================================================
    def create_task(self, task: EmailTask) -> str:
        """
        新建任务并写入全部收件人明细（单事务）。
        收件人初始状态：需要审批 → pending；否则保持 pending，发送时由调度器更新。
        """
        with self.db.connection() as conn:
            conn.execute(
                """
                INSERT INTO email_tasks (
                    task_id, kind, status, need_approval, approval_reason, from_addr, from_name,
                    subject, body, body_html, cc_json, attachments_json, send_mode, batch_size,
                    total_count, success_count, failed_count, approved_by, approved_at,
                    error_message, created_by, created_at, updated_at, started_at, finished_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    task.task_id, task.kind.value, task.status.value,
                    int(task.need_approval), task.approval_reason,
                    task.from_addr, task.from_name, task.subject, task.body, int(task.body_html),
                    json.dumps([r.model_dump() for r in task.cc], ensure_ascii=False),
                    json.dumps([a.model_dump() for a in task.attachments], ensure_ascii=False),
                    task.send_mode.value, task.batch_size, task.recipient_count,
                    0, 0, task.approved_by, task.approved_at, task.error_message,
                    task.created_by, task.created_at, task.updated_at, task.started_at, task.finished_at,
                ),
            )
            rows = [
                (task.task_id, "to", str(r.email), r.name, task.batch_size)
                for r in task.to
            ] + [
                (task.task_id, "cc", str(r.email), r.name, task.batch_size)
                for r in task.cc
            ]
            # batch_index 由队列服务在分批后回填；这里先按顺序编号占位
            conn.executemany(
                """
                INSERT INTO email_recipients (task_id, kind, email, name, status, batch_index)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                [(t, k, e, n, RecipientStatus.PENDING.value, i // b)
                 for i, (t, k, e, n, b) in enumerate(rows)],
            )
            self._event(conn, task.task_id, "created",
                        f"{task.kind.value}, {task.recipient_count} recipient(s), "
                        f"need_approval={task.need_approval}", task.created_by)
        log.info("task created", extra={"task_id": task.task_id, "kind": task.kind.value,
                                        "recipients": task.recipient_count})
        return task.task_id

    def get_task(self, task_id: str) -> Optional[EmailTask]:
        """读取完整任务（含正文、附件元数据），用于调度器重建邮件。"""
        with self.db.connection() as conn:
            row = conn.fetchone("SELECT * FROM email_tasks WHERE task_id = ?", (task_id,))
            if row is None:
                return None
            recipients = conn.fetchall(
                "SELECT email, name, kind, batch_index FROM email_recipients "
                "WHERE task_id = ? ORDER BY id", (task_id,)
            )
        row.pop("id", None)
        row["need_approval"] = bool(row["need_approval"])
        row["body_html"] = bool(row["body_html"])
        row["cc"] = [Recipient(email=r["email"], name=r["name"]) for r in recipients if r["kind"] == "cc"]
        row["to"] = [Recipient(email=r["email"], name=r["name"]) for r in recipients if r["kind"] == "to"]
        row["attachments"] = [Attachment(**a) for a in json.loads(row.pop("attachments_json") or "[]")]
        row.pop("cc_json", None)
        return EmailTask.model_validate(row)

    def get_task_row(self, task_id: str) -> Optional[Dict[str, Any]]:
        """读取任务摘要行（不含正文）。"""
        with self.db.connection() as conn:
            return conn.fetchone(f"SELECT {_SUMMARY_COLUMNS} FROM email_tasks WHERE task_id = ?", (task_id,))

    def list_tasks(self, status: Optional[TaskStatus] = None, limit: int = 50,
                   offset: int = 0) -> List[Dict[str, Any]]:
        """按创建时间倒序列出任务摘要。"""
        sql = f"SELECT {_SUMMARY_COLUMNS} FROM email_tasks"
        params: tuple = ()
        if status is not None:
            sql += " WHERE status = ?"
            params = (status.value,)
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params = params + (int(limit), int(offset))
        with self.db.connection() as conn:
            rows = conn.fetchall(sql, params)
        for r in rows:
            r["need_approval"] = bool(r["need_approval"])
        return rows

    # ==================================================================
    # 任务：状态流转
    # ==================================================================
    def approve(self, task_id: str, approved_by: str) -> bool:
        """审批通过：仅 PENDING → APPROVED。返回是否成功。"""
        with self.db.connection() as conn:
            n = conn.execute(
                "UPDATE email_tasks SET status = ?, approved_by = ?, approved_at = ?, updated_at = ? "
                "WHERE task_id = ? AND status = ?",
                (TaskStatus.APPROVED.value, approved_by, _now(), _now(), task_id, TaskStatus.PENDING.value),
            )
            if n:
                self._event(conn, task_id, "approved", "", approved_by)
        if n:
            log.info("task approved", extra={"task_id": task_id, "operator": approved_by})
        return bool(n)

    def reject(self, task_id: str, approved_by: str, reason: str = "") -> bool:
        """审批拒绝：PENDING → REJECTED，并把所有收件人标记为 skipped。"""
        now = _now()
        with self.db.connection() as conn:
            n = conn.execute(
                "UPDATE email_tasks SET status = ?, approved_by = ?, approved_at = ?, error_message = ?, "
                "updated_at = ?, finished_at = ? WHERE task_id = ? AND status = ?",
                (TaskStatus.REJECTED.value, approved_by, now, reason, now, now, task_id, TaskStatus.PENDING.value),
            )
            if n:
                conn.execute(
                    "UPDATE email_recipients SET status = ? WHERE task_id = ? AND status = ?",
                    (RecipientStatus.SKIPPED.value, task_id, RecipientStatus.PENDING.value),
                )
                self._event(conn, task_id, "rejected", reason, approved_by)
        return bool(n)

    def cancel(self, task_id: str, operator: str, reason: str = "") -> bool:
        """取消任务：仅 PENDING / APPROVED 可取消。"""
        now = _now()
        with self.db.connection() as conn:
            n = conn.execute(
                "UPDATE email_tasks SET status = ?, error_message = ?, updated_at = ?, finished_at = ? "
                "WHERE task_id = ? AND status IN (?, ?)",
                (TaskStatus.CANCELLED.value, reason or "cancelled", now, now, task_id,
                 TaskStatus.PENDING.value, TaskStatus.APPROVED.value),
            )
            if n:
                conn.execute(
                    "UPDATE email_recipients SET status = ? WHERE task_id = ? AND status = ?",
                    (RecipientStatus.SKIPPED.value, task_id, RecipientStatus.PENDING.value),
                )
                self._event(conn, task_id, "cancelled", reason, operator)
        return bool(n)

    def claim_for_sending(self, task_id: str) -> bool:
        """
        调度器认领任务：APPROVED → SENDING（原子更新，rowcount=1 表示抢到）。
        多个 worker 同时运行时也只会有一个成功。
        """
        now = _now()
        with self.db.connection() as conn:
            n = conn.execute(
                "UPDATE email_tasks SET status = ?, started_at = COALESCE(started_at, ?), updated_at = ? "
                "WHERE task_id = ? AND status = ?",
                (TaskStatus.SENDING.value, now, now, task_id, TaskStatus.APPROVED.value),
            )
            if n:
                self._event(conn, task_id, "claimed", "", "dispatcher")
        return bool(n)

    def next_approved_task_id(self) -> Optional[str]:
        """调度器取队首：最早创建、状态为 APPROVED 的任务。"""
        with self.db.connection() as conn:
            row = conn.fetchone(
                "SELECT task_id FROM email_tasks WHERE status = ? ORDER BY created_at LIMIT 1",
                (TaskStatus.APPROVED.value,),
            )
        return row["task_id"] if row else None

    def requeue_task(self, task_id: str) -> bool:
        """
        把 SENDING 的任务放回 APPROVED（服务优雅停机时仍有未发送收件人），
        下次启动由调度器继续；已成功 / 失败的收件人状态保留，不会重发。
        """
        with self.db.connection() as conn:
            pending = conn.fetchone(
                "SELECT COUNT(*) AS n FROM email_recipients WHERE task_id = ? AND status = ?",
                (task_id, RecipientStatus.PENDING.value),
            )
            if not pending or int(pending["n"]) == 0:
                return False
            n = conn.execute(
                "UPDATE email_tasks SET status = ?, updated_at = ? WHERE task_id = ? AND status = ?",
                (TaskStatus.APPROVED.value, _now(), task_id, TaskStatus.SENDING.value),
            )
            if n:
                self._event(conn, task_id, "requeued", f"{pending['n']} recipient(s) pending", "dispatcher")
        return bool(n)

    def recover_stale_sending_tasks(self) -> List[str]:
        """
        服务启动时的恢复：进程崩溃可能让任务停留在 SENDING。
        有未发送收件人 → 放回 APPROVED；否则 → 按明细直接结算为终态。
        返回被恢复的任务 ID 列表。
        """
        with self.db.connection() as conn:
            stale = conn.fetchall("SELECT task_id FROM email_tasks WHERE status = ?", (TaskStatus.SENDING.value,))
        recovered: List[str] = []
        for row in stale:
            if self.requeue_task(row["task_id"]):
                recovered.append(row["task_id"])
                continue
            # 没有待发送的收件人：直接按明细结算
            counts = {"ok": self.count_recipients(row["task_id"], RecipientStatus.SUCCESS),
                      "bad": self.count_recipients(row["task_id"], RecipientStatus.FAILED)}
            status = TaskStatus.FAILED
            if counts["ok"] and not counts["bad"]:
                status = TaskStatus.SUCCESS
            elif counts["ok"] and counts["bad"]:
                status = TaskStatus.PARTIAL_FAILED
            self.finish_task(row["task_id"], status, "recovered after restart")
        return recovered

    def finish_task(self, task_id: str, status: TaskStatus, error_message: str = "") -> None:
        """
        任务结束：根据收件人明细重新统计计数并写入终态。

        终态判定由调用方完成（全部成功 → SUCCESS；部分失败 → PARTIAL_FAILED；全部失败 → FAILED）。
        """
        now = _now()
        with self.db.connection() as conn:
            counts = conn.fetchone(
                "SELECT SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS ok, "
                "       SUM(CASE WHEN status = 'failed'  THEN 1 ELSE 0 END) AS bad "
                "FROM email_recipients WHERE task_id = ?", (task_id,)
            ) or {"ok": 0, "bad": 0}
            conn.execute(
                "UPDATE email_tasks SET status = ?, success_count = ?, failed_count = ?, "
                "error_message = ?, updated_at = ?, finished_at = ? WHERE task_id = ?",
                (status.value, int(counts["ok"] or 0), int(counts["bad"] or 0),
                 error_message, now, now, task_id),
            )
            self._event(conn, task_id, "finished",
                        f"status={status.value}, ok={counts['ok']}, failed={counts['bad']}", "dispatcher")
        log.info("task finished", extra={"task_id": task_id, "status": status.value,
                                         "success": counts["ok"], "failed": counts["bad"]})

    # ==================================================================
    # 收件人
    # ==================================================================
    def get_recipients(self, task_id: str, status: Optional[RecipientStatus] = None,
                       kind: Optional[str] = None) -> List[Dict[str, Any]]:
        """读取收件人明细，按 id 顺序。"""
        sql = "SELECT * FROM email_recipients WHERE task_id = ?"
        params: List[Any] = [task_id]
        if status is not None:
            sql += " AND status = ?"
            params.append(status.value)
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind)
        sql += " ORDER BY id"
        with self.db.connection() as conn:
            return conn.fetchall(sql, tuple(params))

    def update_recipient(self, recipient_id: int, status: RecipientStatus,
                         error_message: str = "", smtp_response: str = "",
                         retry_count: Optional[int] = None) -> None:
        """更新单个收件人的投递结果。"""
        sent_at = _now() if status == RecipientStatus.SUCCESS else None
        with self.db.connection() as conn:
            conn.execute(
                "UPDATE email_recipients SET status = ?, error_message = ?, smtp_response = ?, "
                "sent_at = COALESCE(?, sent_at), retry_count = COALESCE(?, retry_count) WHERE id = ?",
                (status.value, error_message, smtp_response, sent_at, retry_count, int(recipient_id)),
            )

    def update_recipients_batch(self, recipient_ids: List[int], status: RecipientStatus,
                                error_message: str = "", smtp_response: str = "",
                                retry_count: Optional[int] = None) -> None:
        """批量更新收件人状态（BCC 模式一封邮件对应多个收件人时使用）。"""
        if not recipient_ids:
            return
        sent_at = _now() if status == RecipientStatus.SUCCESS else None
        with self.db.connection() as conn:
            conn.executemany(
                "UPDATE email_recipients SET status = ?, error_message = ?, smtp_response = ?, "
                "sent_at = COALESCE(?, sent_at), retry_count = COALESCE(?, retry_count) WHERE id = ?",
                [(status.value, error_message, smtp_response, sent_at, retry_count, int(i))
                 for i in recipient_ids],
            )

    def count_recipients(self, task_id: str, status: RecipientStatus) -> int:
        """统计某状态下收件人数量。"""
        with self.db.connection() as conn:
            row = conn.fetchone(
                "SELECT COUNT(*) AS n FROM email_recipients WHERE task_id = ? AND status = ?",
                (task_id, status.value),
            )
        return int(row["n"]) if row else 0

    def assign_batch_indexes(self, pairs: List[tuple]) -> None:
        """
        回填收件人所属批次号。pairs 为 (recipient_id, batch_index) 列表，
        由队列服务在真正分批后调用，保证明细表与实际发送批次一致。
        """
        if not pairs:
            return
        with self.db.connection() as conn:
            conn.executemany("UPDATE email_recipients SET batch_index = ? WHERE id = ?",
                             [(int(b), int(i)) for i, b in pairs])

    # ==================================================================
    # 退信 / 事件
    # ==================================================================
    def apply_results(self, task_id: str, result: Any) -> None:
        """
        把一次 SMTPResult 写回明细表与退信表（单事务）。
        只更新仍处于 pending 的收件人，避免重试 / 重复投递时覆盖已有结果。
        result 需提供 accepted: list[str]、refused: dict[str, (code, reason)]、attempts、response。
        """
        if not result.accepted and not result.refused:
            return
        now = _now()
        with self.db.connection() as conn:
            for email in result.accepted:
                conn.execute(
                    "UPDATE email_recipients SET status = ?, sent_at = ?, smtp_response = ?, retry_count = ? "
                    "WHERE task_id = ? AND email = ? AND status = ?",
                    (RecipientStatus.SUCCESS.value, now, (result.response or "250 OK")[:500],
                     result.attempts, task_id, email, RecipientStatus.PENDING.value),
                )
            for email, (code, reason) in result.refused.items():
                conn.execute(
                    "UPDATE email_recipients SET status = ?, error_message = ?, smtp_response = ?, retry_count = ? "
                    "WHERE task_id = ? AND email = ? AND status = ?",
                    (RecipientStatus.FAILED.value, f"{code} {reason}"[:1000], str(code), result.attempts,
                     task_id, email, RecipientStatus.PENDING.value),
                )
                conn.execute(
                    "INSERT INTO bounce_records (task_id, email, error_code, error_message, smtp_response, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (task_id, email, str(code), str(reason)[:1000], f"{code} {reason}"[:500], now),
                )

    def add_bounce(self, task_id: str, email: str, error_code: str,
                   error_message: str, smtp_response: str = "") -> None:
        """记录一次退信 / 投递失败。"""
        with self.db.connection() as conn:
            conn.execute(
                "INSERT INTO bounce_records (task_id, email, error_code, error_message, smtp_response, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (task_id, email, str(error_code), error_message, smtp_response, _now()),
            )

    def list_bounces(self, task_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """查询退信记录，可按任务过滤。"""
        sql = "SELECT * FROM bounce_records"
        params: tuple = ()
        if task_id:
            sql += " WHERE task_id = ?"
            params = (task_id,)
        sql += " ORDER BY id DESC LIMIT ?"
        params = params + (int(limit),)
        with self.db.connection() as conn:
            return conn.fetchall(sql, params)

    def list_events(self, task_id: str) -> List[Dict[str, Any]]:
        """查询任务事件流水（审计）。"""
        with self.db.connection() as conn:
            return conn.fetchall("SELECT * FROM send_events WHERE task_id = ? ORDER BY id", (task_id,))

    def _event(self, conn, task_id: str, event: str, detail: str = "", operator: str = "") -> None:
        """在已有事务内写一条事件。"""
        conn.execute(
            "INSERT INTO send_events (task_id, event, detail, operator, created_at) VALUES (?,?,?,?,?)",
            (task_id, event, detail, operator, _now()),
        )
