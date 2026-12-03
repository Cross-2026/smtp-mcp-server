"""
MIME 构建辅助。

职责：
- 组装一封符合 RFC 5322 的邮件（正文 text / html、附件、常用头）。
- 对非 ASCII（如中文）附件名按 RFC 2231 编码：`filename*=utf-8''%E5%AD%A3...`。
- 密送模式下不把收件人写进任何可见头，保护收件人隐私。

注意：所有函数只负责「组装消息」，不负责发送；发送在 smtp_service.py。
"""

from __future__ import annotations

import mimetypes
import os
import re
from email import policy
from email.message import EmailMessage
from email.utils import encode_rfc2231, formataddr, formatdate, make_msgid
from typing import List, Optional, Sequence, Tuple

from src.models.email_task import Attachment, Recipient

# 邮件头中不允许出现的控制字符（防止 header injection）
_CTRL_CHARS = re.compile(r"[\r\n\x00]+")

# 密送模式下的占位收件人（业界惯例，Outlook / Foxmail 均可识别）
UNDISCLOSED_RECIPIENTS = "undisclosed-recipients:;"

# 无扩展名 / 未知类型时的默认 MIME 类型
DEFAULT_MIME_TYPE = "application/octet-stream"


def sanitize_header(value: str) -> str:
    """去掉邮件头值里的 CR/LF/NUL，阻断 header 注入。"""
    return _CTRL_CHARS.sub(" ", value).strip()


def encode_rfc2231_filename(filename: str) -> str:
    """
    按 RFC 2231 编码附件名，返回形如 ``utf-8''%E5%AD%A3%E5%BA%A6.pdf``。

    - 纯 ASCII 且无特殊字符时直接返回原名（兼容性最好）。
    - 非法字符（引号、百分号等）也会被转义。
    """
    filename = sanitize_header(filename)
    if filename.isascii() and not re.search(r'["%\\\s]', filename):
        return filename
    return encode_rfc2231(filename, "utf-8")


def guess_mime_type(path: str) -> Tuple[str, str]:
    """根据文件名推断 (maintype, subtype)，推断失败回退到 octet-stream。"""
    guessed, _ = mimetypes.guess_type(path)
    if guessed and "/" in guessed:
        maintype, _, subtype = guessed.partition("/")
        # 过滤潜在危险类型，统一按二进制流处理
        if maintype in {"text", "image", "audio", "video", "application", "message", "model"} \
                and subtype not in {"xhtml+xml", "javascript", "x-javascript"}:
            return maintype, subtype
    return DEFAULT_MIME_TYPE.split("/")


def read_attachment_bytes(att: Attachment) -> bytes:
    """读取附件内容（只在这里发生磁盘 IO，便于审计）。"""
    with open(att.path, "rb") as fh:
        return fh.read()


def _set_filename_headers(part: EmailMessage, filename: str) -> None:
    """
    补充 Content-Type 的 name 参数，最大化客户端兼容性。

    EmailMessage(policy=SMTP) 在序列化时会自动把非 ASCII 文件名编码为 RFC 2231：
        Content-Disposition: attachment; filename*=utf-8''%E5%AD%A3...
        Content-Type: application/pdf; name*=utf-8''%E5%AD%A3...
    （纯 ASCII 文件名则为 filename="plain.pdf"）。这里只负责加 name 参数。
    """
    part.set_param("name", filename, header="Content-Type")


def build_message(
    *,
    from_addr: str,
    from_name: str,
    subject: str,
    body: str,
    body_html: bool = False,
    to: Optional[Sequence[Recipient]] = None,
    cc: Optional[Sequence[Recipient]] = None,
    attachments: Optional[Sequence[Attachment]] = None,
    bcc_recipients: Optional[Sequence[Recipient]] = None,
    extra_headers: Optional[dict] = None,
) -> EmailMessage:
    """
    构建一封邮件。

    :param bcc_recipients: 若传入，表示「密送模式」：收件人只出现在 SMTP 信封里，
        邮件头里 To 写为占位符、不写 Bcc 头，确保收件人互不可见。
    :param extra_headers: 附加自定义头（会做 sanitize）。
    """
    to = list(to or [])
    cc = list(cc or [])
    attachments = list(attachments or [])

    msg = EmailMessage(policy=policy.SMTP)

    # ---------- 头部 ----------
    msg["From"] = formataddr((sanitize_header(from_name), from_addr))
    if bcc_recipients is not None:
        msg["To"] = UNDISCLOSED_RECIPIENTS
    else:
        msg["To"] = ", ".join(_format_recipient(r) for r in to)
    if cc:
        msg["Cc"] = ", ".join(_format_recipient(r) for r in cc)
    msg["Subject"] = sanitize_header(subject)
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain=_domain_of(from_addr))
    msg["X-Mailer"] = "smtp-mcp-server"
    if extra_headers:
        for k, v in extra_headers.items():
            msg[k] = sanitize_header(str(v))

    # ---------- 正文 ----------
    msg.set_content(body, subtype="html" if body_html else "plain", charset="utf-8")

    # ---------- 附件 ----------
    for att in attachments:
        maintype, subtype = guess_mime_type(att.path)
        payload = read_attachment_bytes(att)
        msg.add_attachment(
            payload,
            maintype=maintype,
            subtype=subtype,
            filename=att.filename or os.path.basename(att.path),
        )
        _set_filename_headers(msg.get_payload()[-1], att.filename or os.path.basename(att.path))

    return msg


def envelope_recipients(
    to: Sequence[Recipient],
    cc: Sequence[Recipient] = (),
    bcc: Sequence[Recipient] = (),
) -> List[str]:
    """
    计算 SMTP 信封收件人（RCPT TO 列表）。
    信封 = To + Cc + Bcc 的纯邮箱地址；与邮件头解耦。
    """
    seen: List[str] = []
    for r in (*to, *cc, *bcc):
        addr = str(r.email)
        if addr not in seen:
            seen.append(addr)
    return seen


# ----------------------------------------------------------------------
# 内部辅助
# ----------------------------------------------------------------------
def _format_recipient(r: Recipient) -> str:
    """Recipient → '显示名 <邮箱>'，显示名做头部清洗。"""
    if r.name:
        return formataddr((sanitize_header(r.name), str(r.email)))
    return str(r.email)


def _domain_of(addr: str) -> str:
    """从邮箱地址提取域名，用于 Message-ID；失败回退 localhost。"""
    _, _, domain = addr.rpartition("@")
    return domain or "localhost"


def attachment_dir_hint(att: Attachment) -> str:
    """日志用：附件的大小可读形式。"""
    size = att.size
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f}{unit}"
        size /= 1024
    return f"{att.size}B"


__all__ = [
    "build_message",
    "envelope_recipients",
    "encode_rfc2231_filename",
    "guess_mime_type",
    "sanitize_header",
    "UNDISCLOSED_RECIPIENTS",
]
