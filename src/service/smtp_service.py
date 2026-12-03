"""
SMTP 底层服务：连接、TLS、登录、信封投递、重试。

分层：
- SmtpSession   —— 一条活跃的 SMTP 连接，可连续发送多封（批量时复用连接，断线自动重连）。
- SMTPService   —— 工厂 + 单封发送入口（内部带指数退避重试）。

凭证隔离：用户名 / 密码只在本模块内从 Settings 读取；任何异常、日志、返回值都不包含密码。

错误分类：
- 瞬时错误（4xx、断连、超时、网络 IO）→ 可重试；
- 永久错误（5xx、认证失败、发件人 / 收件人被拒）→ 不重试，直接记为失败 / 退信。
"""

from __future__ import annotations

import socket
import smtplib
import ssl
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Dict, List, Optional, Sequence, Tuple

from src.config import Settings
from src.utils.logger import get_logger

log = get_logger(__name__)


# ----------------------------------------------------------------------
# 结果对象
# ----------------------------------------------------------------------
@dataclass
class SMTPResult:
    """一次信封投递的结果（一封邮件 → 多个收件人）。"""

    ok: bool = False                      # 是否整封投递成功（至少一人接收且 DATA 成功）
    accepted: List[str] = field(default_factory=list)              # 服务器接受 DATA 的收件人
    refused: Dict[str, Tuple[int, str]] = field(default_factory=dict)  # RCPT 被拒的收件人 → (code, 原因)
    attempts: int = 0                     # 实际尝试次数
    smtp_code: Optional[int] = None       # 最后一次 SMTP 回复码
    response: str = ""                    # 最后一次服务器回复
    error: str = ""                       # 异常摘要（成功为空）
    transient: bool = False               # 最终失败是否属于瞬时错误
    message_id: str = ""

    @property
    def delivered_count(self) -> int:
        return len(self.accepted)


def classify_error(exc: BaseException) -> Tuple[bool, Optional[int], str]:
    """
    把异常映射为 (是否瞬时, SMTP 码, 摘要)。
    """
    code: Optional[int] = None
    if isinstance(exc, smtplib.SMTPResponseException):
        code = exc.smtp_code
    elif isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = [c for c, _ in exc.recipients.values()]
        code = max(codes) if codes else None
    elif isinstance(exc, smtplib.SMTPAuthenticationError):
        code = exc.smtp_code

    summary = f"{type(exc).__name__}: {exc}"
    # 认证失败、5xx 永久拒绝
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return False, code, "SMTP 认证失败（请检查 SMTP_USERNAME / SMTP_PASSWORD）"
    if code is not None and 500 <= code < 600:
        return False, code, summary
    if code is not None and 400 <= code < 500:
        return True, code, summary
    # 网络类
    if isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError,
                        ConnectionError, socket.timeout, TimeoutError, OSError, ssl.SSLError)):
        return True, code, summary
    if isinstance(exc, (smtplib.SMTPSenderRefused, smtplib.SMTPDataError, smtplib.SMTPHeloError)):
        return code is not None and 400 <= code < 500, code, summary
    # 未知异常按瞬时处理（保守：宁可多试一次）
    return True, code, summary


# ----------------------------------------------------------------------
# 一条 SMTP 会话
# ----------------------------------------------------------------------
class SmtpSession:
    """
    单条 SMTP 连接。用法::

        with SMTPService(settings).session() as s:
            r = s.send("a@x.com", ["b@y.com"], msg)
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.client: Optional[smtplib.SMTP] = None
        self.host = settings.smtp_host
        self.port = settings.smtp_port

    # -- 生命周期 --------------------------------------------------------
    def __enter__(self) -> "SmtpSession":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def connect(self) -> None:
        """建立连接、按配置升级 TLS、必要时登录。"""
        st = self.settings
        context = ssl.create_default_context()
        try:
            if st.smtp_use_tls:
                # 465：连接即 SSL
                self.client = smtplib.SMTP_SSL(self.host, self.port, timeout=st.smtp_timeout, context=context)
            else:
                self.client = smtplib.SMTP(self.host, self.port, timeout=st.smtp_timeout)
            code, banner = self.client.ehlo()
            log.debug("smtp connected", extra={"host": self.host, "port": self.port, "code": code})
            if st.smtp_starttls and not st.smtp_use_tls and self.client.has_extn("starttls"):
                self.client.starttls(context=context)
                self.client.ehlo()
            if st.smtp_username:
                # 密码只在这一行以明文出现，不进入任何日志
                self.client.login(st.smtp_username, st.get_smtp_password())
                log.debug("smtp authenticated", extra={"host": self.host, "user": st.smtp_username})
        except Exception as exc:
            transient, code, summary = classify_error(exc)
            log.error("smtp connect failed", extra={"host": self.host, "error": summary, "code": code})
            self.close()
            raise

    def close(self) -> None:
        """尽量礼貌地 QUIT，失败则直接关闭。"""
        if self.client is None:
            return
        try:
            self.client.quit()
        except Exception:
            try:
                self.client.close()
            except Exception:
                pass
        self.client = None

    def is_alive(self) -> bool:
        return self.client is not None

    # -- 投递 ------------------------------------------------------------
    def send(self, from_addr: str, to_addrs: Sequence[str], message: EmailMessage) -> SMTPResult:
        """
        用当前连接投递一封邮件（单次尝试，不重试）。
        逐个 RCPT TO 以获得每个收件人的独立结果；至少一人接受才发送 DATA。
        """
        assert self.client is not None, "session not connected"
        result = SMTPResult(attempts=1, message_id=message.get("Message-ID", ""))
        smtp = self.client

        # 1) MAIL FROM
        code, resp = smtp.mail(from_addr)
        if code != 250:
            result.smtp_code, result.response = code, resp
            result.refused = {r: (code, resp) for r in to_addrs}
            result.error = f"MAIL FROM 被拒绝: {code} {resp}"
            result.transient = 400 <= code < 500
            smtp.rset()
            return result

        # 2) RCPT TO（逐个）
        accepted: List[str] = []
        refused: Dict[str, Tuple[int, str]] = {}
        for rcpt in to_addrs:
            try:
                code, resp = smtp.rcpt(rcpt)
            except smtplib.SMTPRecipientsRefused as exc:  # Python 3.12+ 在 rcpt 阶段可能直接抛出
                for r, (c, msg) in exc.recipients.items():
                    refused[r] = (c, msg)
                continue
            if code in (250, 251):
                accepted.append(rcpt)
            else:
                refused[rcpt] = (code, resp)
        result.accepted, result.refused = accepted, refused

        if not accepted:
            # 全部被拒：不需要 DATA，直接 RSET 结束本轮
            result.error = "全部收件人被拒绝: " + "; ".join(f"{r}:{c} {m}" for r, (c, m) in refused.items())
            codes = [c for c, _ in refused.values()]
            result.smtp_code = max(codes) if codes else None
            result.transient = bool(codes) and all(400 <= c < 500 for c in codes)
            smtp.rset()
            return result

        # 3) DATA —— 只发给被接受的人（信封层面已经确定）
        try:
            raw = message.as_bytes()  # policy.SMTP 已保证 CRLF
            code, resp = smtp.data(raw)
        except smtplib.SMTPDataError as exc:
            result.smtp_code, result.response = exc.smtp_code, exc.smtp_error
            result.error = f"DATA 被拒绝: {exc.smtp_code} {exc.smtp_error}"
            result.transient = 400 <= exc.smtp_code < 500
            result.accepted = []
            result.refused = {r: (exc.smtp_code, exc.smtp_error) for r in accepted} | refused
            return result
        result.smtp_code, result.response = code, resp
        if code == 250:
            result.ok = True
        else:
            result.error = f"DATA 返回 {code} {resp}"
            result.transient = 400 <= code < 500
            result.accepted = []
            result.refused = {r: (code, resp) for r in accepted} | refused
        return result


# ----------------------------------------------------------------------
# 服务门面（含重试）
# ----------------------------------------------------------------------
class SMTPService:
    """SMTP 发送服务：创建会话、单封发送（带重试）。"""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or Settings()

    def session(self) -> SmtpSession:
        """创建一条新会话（上下文管理器）。"""
        return SmtpSession(self.settings)

    def send_with_retry(self, session: Optional[SmtpSession], from_addr: str,
                        to_addrs: Sequence[str], message: EmailMessage) -> SMTPResult:
        """
        发送一封邮件，瞬时错误时按指数退避重试。

        :param session: 复用的会话；None 则本次自建并关闭。
        - 永久被拒的收件人不会重试；
        - 重试只针对「整封瞬时失败」（4xx / 断线 / 超时）。
        """
        st = self.settings
        own_session = session is None
        sess = session or self.session()
        try:
            pending = list(to_addrs)
            refused_total: Dict[str, Tuple[int, str]] = {}
            accepted_total: List[str] = []
            attempts = 0
            last_error, last_code, last_transient = "", None, False

            while pending and attempts < max(1, st.smtp_max_retries):
                attempts += 1
                try:
                    if not sess.is_alive():
                        sess.connect()
                    r = sess.send(from_addr, pending, message)
                except Exception as exc:
                    transient, code, summary = classify_error(exc)
                    last_error, last_code, last_transient = summary, code, transient
                    log.warning("smtp attempt failed", extra={
                        "attempt": attempts, "error": summary, "code": code, "transient": transient})
                    sess.close()
                    if not transient:
                        break
                else:
                    last_code = r.smtp_code
                    accepted_total.extend(r.accepted)
                    refused_total.update(r.refused)
                    # 5xx 的拒绝是永久性的，直接剔除；4xx 的保留到下一轮重试
                    pending = [p for p in pending if p in r.refused and 400 <= r.refused[p][0] < 500]
                    last_error = r.error
                    # 还剩可重试的收件人 → 视为瞬时失败继续循环；否则结束
                    last_transient = bool(pending)
                    if not pending:
                        break

                if pending and attempts < max(1, st.smtp_max_retries) and last_transient:
                    delay = st.smtp_retry_delay * (2 ** (attempts - 1))
                    log.info("smtp retrying", extra={"attempt": attempts + 1, "delay": delay})
                    time.sleep(delay)

            final = SMTPResult(
                ok=bool(accepted_total) and not pending,
                accepted=accepted_total, refused=refused_total | {p: (last_code or 0, last_error) for p in pending},
                attempts=attempts, smtp_code=last_code, response="", error=last_error,
                transient=last_transient, message_id=message.get("Message-ID", ""),
            )
            return final
        finally:
            if own_session:
                sess.close()

    # 向后兼容的简写
    def send(self, from_addr: str, to_addrs: Sequence[str], message: EmailMessage) -> SMTPResult:
        """单封发送（自建连接）。"""
        return self.send_with_retry(None, from_addr, to_addrs, message)


__all__ = ["SMTPService", "SmtpSession", "SMTPResult", "classify_error"]
