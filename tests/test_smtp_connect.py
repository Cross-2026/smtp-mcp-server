"""SMTP 连接 / 投递 / 重试测试（基于 tests/conftest.py 中的假 SMTP 服务器）。"""

import time

from src.service.smtp_service import SMTPService, classify_error
from src.utils.mime_helper import (
    build_message,
    encode_rfc2231_filename,
    envelope_recipients,
)
from src.models.email_task import Attachment, Recipient
from tests.conftest import FakeSMTPServer, free_port, make_settings


def _msg(to=("u@example.com",), cc=(), bcc=None, attachments=(), subject="测试主题"):
    """构建一封测试邮件。"""
    return build_message(
        from_addr="noreply@test.local", from_name="测试发件人", subject=subject,
        body="你好，世界", body_html=False,
        to=[Recipient(email=a) for a in to],
        cc=[Recipient(email=a) for a in cc],
        attachments=list(attachments),
        bcc_recipients=[Recipient(email=a) for a in bcc] if bcc is not None else None,
    )


# ---------------- MIME ----------------
def test_rfc2231_filename_encoding():
    assert encode_rfc2231_filename("report.pdf") == "report.pdf"
    assert encode_rfc2231_filename("季度 报表.pdf") == "utf-8''%E5%AD%A3%E5%BA%A6%20%E6%8A%A5%E8%A1%A8.pdf"


def test_chinese_attachment_header_is_rfc2231(tmp_path):
    f = tmp_path / "季度报表 2026.pdf"
    f.write_bytes(b"%PDF-1.4")
    raw = _msg(attachments=[Attachment(path=str(f), filename=f.name, size=8)]).as_bytes()
    text = raw.decode("utf-8")
    assert "filename*=utf-8''%E5%AD%A3%E5%BA%A6%E6%8A%A5%E8%A1%A8%202026.pdf" in text
    assert "name*=utf-8''%E5%AD%A3%E5%BA%A6%E6%8A%A5%E8%A1%A8%202026.pdf" in text
    # 确保没有裸的非 ASCII 文件名出现在头部
    assert "Content-Disposition: attachment; filename=\"季度" not in text


def test_bcc_mode_hides_recipients_in_headers():
    msg = _msg(bcc=("secret1@example.com", "secret2@example.com"))
    raw = msg.as_string()
    assert "secret1" not in raw and "secret2" not in raw
    assert "undisclosed-recipients" in raw
    assert envelope_recipients([], [], [Recipient(email="secret1@example.com"), Recipient(email="secret2@example.com")]) \
        == ["secret1@example.com", "secret2@example.com"]


def test_envelope_deduplicates():
    r = [Recipient(email="a@example.com")]
    assert envelope_recipients(r, r, r) == ["a@example.com"]


# ---------------- 投递 ----------------
def test_send_success_records_envelope(smtp_server, settings):
    svc = SMTPService(settings)
    res = svc.send("noreply@test.local", ["u@example.com"], _msg())
    assert res.ok and res.accepted == ["u@example.com"] and res.attempts == 1
    m = smtp_server.state.messages[0]
    assert m["from"] == "noreply@test.local" and m["rcpts"] == ["u@example.com"]
    assert b"Subject:" in m["data"] and m["data"].count(b"\r\n") > 5


def test_send_with_cc_in_envelope(smtp_server, settings):
    SMTPService(settings).send("noreply@test.local", ["u@example.com", "c@example.com"], _msg(cc=("c@example.com",)))
    assert smtp_server.state.messages[0]["rcpts"] == ["u@example.com", "c@example.com"]


def test_recipient_permanently_refused_no_retry(smtp_server, settings):
    smtp_server.state.refuse_rcpts = ["nobody@example.com"]
    res = SMTPService(settings).send("noreply@test.local", ["nobody@example.com"], _msg(("nobody@example.com",)))
    assert not res.ok and res.attempts == 1 and not res.transient
    assert "nobody@example.com" in res.refused and res.refused["nobody@example.com"][0] == 550


def test_partial_refusal_only_sends_to_accepted(smtp_server, settings):
    smtp_server.state.refuse_rcpts = ["bad@example.com"]
    res = SMTPService(settings).send(
        "noreply@test.local", ["good@example.com", "bad@example.com"], _msg(("good@example.com", "bad@example.com")))
    assert res.ok and res.accepted == ["good@example.com"] and "bad@example.com" in res.refused
    assert smtp_server.state.messages[0]["rcpts"] == ["good@example.com"]


def test_transient_451_is_retried_then_succeeds(smtp_server, settings):
    smtp_server.state.transient_rcpts = {"u@example.com": 2}
    res = SMTPService(settings).send("noreply@test.local", ["u@example.com"], _msg())
    assert res.ok and res.attempts == 3


def test_transient_exhausts_retries(smtp_server, tmp_path):
    st = make_settings(tmp_path, smtp_server, smtp_max_retries=2)
    smtp_server.state.transient_rcpts = {"u@example.com": 99}
    res = SMTPService(st).send("noreply@test.local", ["u@example.com"], _msg())
    assert not res.ok and res.attempts == 2 and res.transient
    assert res.refused["u@example.com"][0] == 451


def test_data_transient_failure_retried(smtp_server, settings):
    smtp_server.state.data_fail_times = 1
    res = SMTPService(settings).send("noreply@test.local", ["u@example.com"], _msg())
    assert res.ok and res.attempts == 2 and len(smtp_server.state.messages) == 1


def test_sender_refused_is_permanent(smtp_server, settings):
    smtp_server.state.refuse_from = "noreply@test.local"
    res = SMTPService(settings).send("noreply@test.local", ["u@example.com"], _msg())
    assert not res.ok and res.attempts == 1 and not res.transient
    assert res.refused["u@example.com"][0] == 550


def test_connection_refused_is_transient_with_retries(tmp_path):
    st = make_settings(tmp_path, smtp_host="127.0.0.1", smtp_port=free_port(), smtp_max_retries=3, smtp_timeout=2)
    res = SMTPService(st).send("noreply@test.local", ["u@example.com"], _msg())
    assert not res.ok and res.attempts == 3 and res.transient
    # Windows 上连拒绝的端口常表现为超时，Linux 上为 ConnectionRefusedError，两者都算瞬时错误
    assert ("Timeout" in res.error) or ("Connection" in res.error)


def test_auth_required_and_login(smtp_server, tmp_path):
    srv = FakeSMTPServer().start()
    try:
        srv.state.require_auth = True
        st = make_settings(tmp_path, srv, smtp_username="mailer", smtp_password="s3cret-pw")
        res = SMTPService(st).send("noreply@test.local", ["u@example.com"], _msg())
        assert res.ok and srv.state.messages
        # 密码不得出现在任何日志 / 结果里
        assert "s3cret-pw" not in repr(res)
    finally:
        srv.stop()


def test_auth_failure_is_permanent_and_not_retried(tmp_path):
    srv = FakeSMTPServer().start()
    try:
        srv.state.require_auth = True
        srv.state.auth_ok = False
        st = make_settings(tmp_path, srv, smtp_username="mailer", smtp_password="wrong", smtp_max_retries=5)
        t0 = time.monotonic()
        res = SMTPService(st).send("noreply@test.local", ["u@example.com"], _msg())
        assert not res.ok and res.attempts == 1 and not res.transient
        assert "认证失败" in res.error
        assert time.monotonic() - t0 < 2
    finally:
        srv.stop()


def test_exponential_backoff_sleeps(smtp_server, tmp_path):
    st = make_settings(tmp_path, smtp_server, smtp_max_retries=3, smtp_retry_delay=0.2)
    smtp_server.state.transient_rcpts = {"u@example.com": 99}
    t0 = time.monotonic()
    SMTPService(st).send("noreply@test.local", ["u@example.com"], _msg())
    # 两次重试间隔 0.2 + 0.4 = 0.6s
    assert time.monotonic() - t0 >= 0.55


# ---------------- 错误分类 ----------------
def test_classify_error_codes():
    import smtplib
    assert classify_error(smtplib.SMTPResponseException(451, "busy"))[0] is True
    assert classify_error(smtplib.SMTPResponseException(550, "no"))[0] is False
    assert classify_error(ConnectionResetError())[0] is True
    assert classify_error(smtplib.SMTPAuthenticationError(535, b"bad"))[0] is False
