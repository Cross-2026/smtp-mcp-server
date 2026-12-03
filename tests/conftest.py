"""
测试公共夹具：

- FakeSMTPServer：用标准库 socket 实现的最小 SMTP 服务器，支持配置
  「拒绝某些收件人（5xx）」「前 N 次返回 4xx 瞬时错误」「记录收到的邮件」，
  用于在不依赖真实邮件服务器的情况下端到端验证 SMTP 逻辑。
- make_settings()：隔离的配置（临时数据库、临时附件目录、不限速）。
"""

from __future__ import annotations

import socket
import socketserver
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

from src.config import Settings


# ----------------------------------------------------------------------
# 假 SMTP 服务器
# ----------------------------------------------------------------------
@dataclass
class FakeSMTPState:
    """服务器可变状态与收到的邮件记录。"""

    messages: List[Dict[str, object]] = field(default_factory=list)   # {"from": ..., "rcpts": [...], "data": bytes}
    refuse_rcpts: List[str] = field(default_factory=list)            # 这些收件人返回 550
    transient_rcpts: Dict[str, int] = field(default_factory=dict)     # 这些收件人前 N 次返回 451
    refuse_from: Optional[str] = None                                 # 该发件人 MAIL FROM 返回 550
    require_auth: bool = False                                        # 是否要求 AUTH（支持 AUTH PLAIN）
    auth_ok: bool = True
    data_fail_times: int = 0                                          # 前 N 次 DATA 返回 454


class _Handler(socketserver.StreamRequestHandler):
    state: FakeSMTPState

    def _line(self) -> str:
        return self.rfile.readline().decode("latin-1").strip()

    def _reply(self, text: str) -> None:
        self.wfile.write((text + "\r\n").encode("latin-1"))

    def handle(self) -> None:
        st = self.state
        self._reply("220 fake.local ESMTP ready")
        envelope_from: Optional[str] = None
        rcpts: List[str] = []
        authenticated = not st.require_auth

        while True:
            try:
                line = self._line()
            except Exception:
                return
            if not line:
                continue
            upper = line.upper()
            if upper.startswith("EHLO"):
                self.wfile.write(b"250-fake.local\r\n250-SIZE 52428800\r\n250 AUTH PLAIN\r\n")
            elif upper.startswith("HELO"):
                self._reply("250 fake.local")
            elif upper.startswith("AUTH PLAIN"):
                authenticated = st.auth_ok
                self._reply("235 2.7.0 Authentication successful" if st.auth_ok else "535 5.7.8 Authentication failed")
            elif upper.startswith("MAIL FROM"):
                if not authenticated:
                    self._reply("530 5.7.0 Authentication required")
                    continue
                envelope_from = line[10:].strip().strip("<>").split(" ")[0]
                rcpts = []
                if st.refuse_from and st.refuse_from.lower() in envelope_from.lower():
                    self._reply("550 5.7.60 Sender not allowed")
                    envelope_from = None
                else:
                    self._reply("250 2.1.0 OK")
            elif upper.startswith("RCPT TO"):
                addr = line[8:].strip().strip("<>").split(" ")[0]
                if addr.lower() in {r.lower() for r in st.refuse_rcpts}:
                    self._reply("550 5.1.1 User unknown")
                elif addr.lower() in st.transient_rcpts and st.transient_rcpts[addr.lower()] > 0:
                    st.transient_rcpts[addr.lower()] -= 1
                    self._reply("451 4.3.0 Temporary failure, try again")
                else:
                    rcpts.append(addr)
                    self._reply("250 2.1.5 OK")
            elif upper == "DATA":
                if not rcpts:
                    self._reply("554 5.5.1 No valid recipients")
                    continue
                self._reply("354 End data with <CR><LF>.<CR><LF>")
                chunks: List[bytes] = []
                while True:
                    raw = self.rfile.readline()
                    if not raw or raw == b".\r\n":
                        break
                    chunks.append(raw)
                data = b"".join(chunks)
                if st.data_fail_times > 0:
                    st.data_fail_times -= 1
                    self._reply("454 4.3.0 Temporary storage failure")
                    continue
                st.messages.append({"from": envelope_from, "rcpts": list(rcpts), "data": data})
                self._reply("250 2.0.0 OK queued as FAKE123")
            elif upper in ("RSET", "NOOP"):
                rcpts = []
                self._reply("250 2.0.0 OK")
            elif upper == "QUIT":
                self._reply("221 2.0.0 Bye")
                return
            else:
                self._reply("502 5.5.2 Command not implemented")


class FakeSMTPServer:
    """在 127.0.0.1 随机端口启动的假 SMTP 服务器。"""

    def __init__(self) -> None:
        self.state = FakeSMTPState()
        state = self.state

        class Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

            def __init__(self, addr: Tuple[str, int]) -> None:
                super().__init__(addr, _Handler)
                Handler = _Handler
                Handler.state = state  # type: ignore[attr-defined]

        self._server = Server(("127.0.0.1", 0))
        self.host, self.port = self._server.server_address[:2]  # type: ignore[misc]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> "FakeSMTPServer":
        if not self._thread.is_alive():
            self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "FakeSMTPServer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()


def free_port() -> int:
    """获取一个当前空闲的 TCP 端口。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# ----------------------------------------------------------------------
# 隔离配置
# ----------------------------------------------------------------------
def make_settings(tmp_path: Path, smtp: Optional[FakeSMTPServer] = None, **overrides) -> Settings:
    """
    生成一套与外部环境隔离的配置：
    临时 SQLite、临时附件目录、不限速、无重试延迟，SMTP 指向假服务器。
    """
    values = dict(
        _env_file=None,                      # 不读 .env
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        log_dir=str(tmp_path / "logs"),
        smtp_host=smtp.host if smtp else "127.0.0.1",
        smtp_port=smtp.port if smtp else free_port(),
        smtp_username="",
        smtp_password="",
        smtp_use_tls=False,
        smtp_starttls=False,
        smtp_timeout=5,
        smtp_max_retries=3,
        smtp_retry_delay=0,
        default_from="noreply@test.local",
        default_from_name="测试发件人",
        attachment_allowed_dirs=str(tmp_path),
        rate_limit_per_minute=1_000_000,     # 测试不限速
        batch_interval_seconds=0,
        approval_threshold=10,
        dispatcher_poll_interval=0.05,
        api_keys="",
    )
    values.update(overrides)
    return Settings(**values)


@pytest.fixture
def smtp_server():
    with FakeSMTPServer().start() as srv:
        yield srv


@pytest.fixture
def settings(tmp_path, smtp_server):
    return make_settings(tmp_path, smtp_server)
