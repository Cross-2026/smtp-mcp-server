"""
数据库连接层。

- 默认 SQLite（WAL 模式，零运维）；DATABASE_URL 以 postgres:// 开头时自动切换到 Postgres。
- 连接策略：每个线程一条长连接（惰性创建、复用），进程退出时统一关闭。
  长连接既避免了 SQLite WAL 下短连接频繁开关的竞争问题，也比每次操作都建连接高效得多。
- 对上层屏蔽两种方言的差异：占位符（? vs %s）、自增主键、行类型（统一返回 dict）。
"""

from __future__ import annotations

import atexit
import re
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence

from src.config import PROJECT_ROOT
from src.utils.logger import get_logger

log = get_logger(__name__)

# 把 SQL 里的 ? 占位符替换成 Postgres 的 %s（本项目的 SQL 不在字符串字面量里使用 ?，因此安全）
_PLACEHOLDER = re.compile(r"\?")


class Database:
    """数据库门面：负责建表、提供事务化的连接上下文。"""

    def __init__(self, url: str) -> None:
        self.url = url.strip()
        self._local = threading.local()   # 每线程一条长连接
        self._all: List[Any] = []         # 全部已打开连接，进程退出时统一关闭
        self._lock = threading.Lock()
        atexit.register(self.close_all)
        if self.url.startswith(("postgres://", "postgresql://")):
            self.dialect = "postgres"
            self.sqlite_path: Optional[Path] = None
        else:
            self.dialect = "sqlite"
            # 形如 sqlite:///./data/x.db → 去掉 scheme 后按相对项目根目录解析
            raw = re.sub(r"^sqlite\+?[a-z]*:///", "", self.url, flags=re.I)
            raw = re.sub(r"^sqlite\+?[a-z]*://", "", raw, flags=re.I)
            path = Path(raw or "./data/smtp_mcp.db")
            self.sqlite_path = path if path.is_absolute() else PROJECT_ROOT / path
        log.info("database initialised", extra={"dialect": self.dialect})

    # ------------------------------------------------------------------
    # 连接
    # ------------------------------------------------------------------
    def _raw(self) -> Any:
        """
        获取当前线程的底层连接（惰性创建、线程内复用）。

        为什么不用「每次操作开关一条连接」：SQLite WAL 模式下，最后一条连接关闭会删除
        -wal / -shm 文件；两个线程交替开关时存在竞争窗口，会偶发
        "attempt to write a readonly database"。长连接让 WAL 文件常驻，彻底规避该问题。
        """
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            return conn
        if self.dialect == "sqlite":
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)  # type: ignore[union-attr]
            conn = sqlite3.connect(
                str(self.sqlite_path),
                timeout=30,                 # 等待锁的最长秒数
                check_same_thread=False,    # 允许退出时从其他线程关闭
                isolation_level="DEFERRED", # 默认事务行为，显式 commit
            )
            conn.row_factory = sqlite3.Row
            # WAL：读写不互斥；NORMAL：性能与安全的平衡点
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
        else:
            conn = self._connect_postgres()
        self._local.conn = conn
        with self._lock:
            self._all.append(conn)
        return conn

    @contextmanager
    def connection(self) -> Iterator["Connection"]:
        """
        借出当前线程的连接并包裹为事务：正常退出提交，异常回滚（连接不关闭）。

        用法::

            with db.connection() as conn:
                conn.execute("INSERT ...", (...))
                rows = conn.fetchall("SELECT ...", (...))
        """
        conn = Connection(self._raw(), self.dialect)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def close_all(self) -> None:
        """关闭本实例打开的全部连接（atexit 自动调用，测试里也可手动调用释放文件锁）。"""
        with self._lock:
            for raw in self._all:
                try:
                    raw.close()
                except Exception:
                    pass
            self._all.clear()
        self._local.conn = None

    def _connect_postgres(self):
        """惰性导入 psycopg，未安装 postgres extra 时给出清晰错误。"""
        try:
            from psycopg.rows import dict_row
            import psycopg
        except ImportError as exc:  # pragma: no cover - 依赖缺失提示
            raise RuntimeError(
                "DATABASE_URL 指向 Postgres，但未安装驱动；请 pip install 'smtp-mcp-server[postgres]' 或 pip install 'psycopg[binary]'"
            ) from exc
        return psycopg.connect(self.url, row_factory=dict_row, connect_timeout=10)

    # ------------------------------------------------------------------
    # 建表
    # ------------------------------------------------------------------
    def init_schema(self) -> None:
        """创建全部表与索引（幂等）。"""
        autoinc = "INTEGER PRIMARY KEY AUTOINCREMENT" if self.dialect == "sqlite" else "BIGSERIAL PRIMARY KEY"
        statements = [
            # ---- 邮件任务主表 ----
            """
            CREATE TABLE IF NOT EXISTS email_tasks (
                task_id          TEXT PRIMARY KEY,
                kind             TEXT NOT NULL,
                status           TEXT NOT NULL,
                need_approval    INTEGER NOT NULL DEFAULT 0,
                approval_reason  TEXT NOT NULL DEFAULT '',
                from_addr        TEXT NOT NULL,
                from_name        TEXT NOT NULL DEFAULT '',
                subject          TEXT NOT NULL,
                body             TEXT NOT NULL,
                body_html        INTEGER NOT NULL DEFAULT 0,
                cc_json          TEXT NOT NULL DEFAULT '[]',
                attachments_json TEXT NOT NULL DEFAULT '[]',
                send_mode        TEXT NOT NULL,
                batch_size       INTEGER NOT NULL,
                total_count      INTEGER NOT NULL,
                success_count    INTEGER NOT NULL DEFAULT 0,
                failed_count     INTEGER NOT NULL DEFAULT 0,
                approved_by      TEXT NOT NULL DEFAULT '',
                approved_at      TEXT,
                error_message    TEXT NOT NULL DEFAULT '',
                created_by       TEXT NOT NULL DEFAULT 'unknown',
                created_at       TEXT NOT NULL,
                updated_at       TEXT NOT NULL,
                started_at       TEXT,
                finished_at      TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_tasks_status ON email_tasks(status, created_at)",
            # ---- 收件人明细（每个收件人的投递结果）----
            f"""
            CREATE TABLE IF NOT EXISTS email_recipients (
                id             {autoinc},
                task_id        TEXT NOT NULL REFERENCES email_tasks(task_id) ON DELETE CASCADE,
                kind           TEXT NOT NULL,
                email          TEXT NOT NULL,
                name           TEXT NOT NULL DEFAULT '',
                status         TEXT NOT NULL DEFAULT 'pending',
                batch_index    INTEGER NOT NULL DEFAULT 0,
                retry_count    INTEGER NOT NULL DEFAULT 0,
                error_message  TEXT NOT NULL DEFAULT '',
                smtp_response  TEXT NOT NULL DEFAULT '',
                sent_at        TEXT
            )""",
            "CREATE INDEX IF NOT EXISTS idx_recipients_task ON email_recipients(task_id, status)",
            # ---- 退信 / 失败记录（供排查与二次处理）----
            f"""
            CREATE TABLE IF NOT EXISTS bounce_records (
                id             {autoinc},
                task_id        TEXT NOT NULL,
                email          TEXT NOT NULL,
                error_code     TEXT NOT NULL DEFAULT '',
                error_message  TEXT NOT NULL DEFAULT '',
                smtp_response  TEXT NOT NULL DEFAULT '',
                created_at     TEXT NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_bounce_task ON bounce_records(task_id)",
            # ---- 任务事件流水（审计：谁在何时做了什么）----
            f"""
            CREATE TABLE IF NOT EXISTS send_events (
                id             {autoinc},
                task_id        TEXT NOT NULL,
                event          TEXT NOT NULL,
                detail         TEXT NOT NULL DEFAULT '',
                operator       TEXT NOT NULL DEFAULT '',
                created_at     TEXT NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_events_task ON send_events(task_id, id)",
        ]
        with self.connection() as conn:
            for sql in statements:
                conn.execute(sql)
        log.info("database schema ready", extra={"dialect": self.dialect})


class Connection:
    """对原始连接的轻量包装：统一占位符、返回 dict、记录影响行数。"""

    def __init__(self, raw: Any, dialect: str) -> None:
        self.raw = raw
        self.dialect = dialect

    # -- SQL 文本适配 -------------------------------------------------
    def _sql(self, sql: str) -> str:
        if self.dialect == "postgres":
            return _PLACEHOLDER.sub("%s", sql)
        return sql

    # -- 执行 ----------------------------------------------------------
    def execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        """执行写操作，返回受影响行数。"""
        cur = self.raw.execute(self._sql(sql), tuple(params))
        return cur.rowcount if cur.rowcount is not None else 0

    def executemany(self, sql: str, seq_of_params: Sequence[Sequence[Any]]) -> int:
        """批量执行写操作。"""
        cur = self.raw.executemany(self._sql(sql), [tuple(p) for p in seq_of_params])
        return cur.rowcount if cur.rowcount is not None else 0

    def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        """查询单行，返回 dict 或 None。"""
        cur = self.raw.execute(self._sql(sql), tuple(params))
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def fetchall(self, sql: str, params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        """查询多行，返回 dict 列表。"""
        cur = self.raw.execute(self._sql(sql), tuple(params))
        return [dict(r) for r in cur.fetchall()]

    # -- 事务 ----------------------------------------------------------
    def commit(self) -> None:
        self.raw.commit()

    def rollback(self) -> None:
        self.raw.rollback()

    def close(self) -> None:
        self.raw.close()
