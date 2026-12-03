"""前置校验服务测试：收件人、发件人、附件、审批规则。"""

import pytest

from src.service.validator_service import ValidatorService, ValidationFailed
from tests.conftest import make_settings


@pytest.fixture
def svc(tmp_path):
    return ValidatorService(make_settings(tmp_path))


def _submit(svc, **kw):
    """便捷：走 validate_request；校验不通过时像 QueueService.submit 一样抛 ValidationFailed。"""
    args = dict(kind="single", from_addr=None, to=["a@example.com"], cc=[], attachments=[],
                body="hi", subject="hello")
    args.update(kw)
    result = svc.validate_request(**args)
    if not result[4].passed:
        raise ValidationFailed(result[4].errors)
    return result


# ---------------- 收件人 ----------------
def test_valid_request_passes(svc):
    to, cc, sender, atts, res = _submit(svc, to=["A@example.com", "Bob <bob@example.org>"], cc=["c@example.com"])
    assert res.passed and not res.need_approval
    assert [r.email for r in to] == ["a@example.com", "bob@example.org"]
    assert to[1].name == "Bob"
    assert sender == "noreply@test.local"
    assert atts == []


def test_invalid_email_is_rejected(svc):
    with pytest.raises(ValidationFailed) as ei:
        _submit(svc, to=["not-an-email"])
    assert any("邮箱格式非法" in e for e in ei.value.errors)


def test_empty_to_is_rejected(svc):
    with pytest.raises(ValidationFailed):
        _submit(svc, to=[])


def test_duplicates_are_silently_removed(svc):
    to, *_ = _submit(svc, to=["a@example.com", "A@example.com", "a@example.com"])
    assert len(to) == 1


def test_cc_overlapping_to_is_removed(svc):
    to, cc, *_ = _submit(svc, to=["a@example.com"], cc=["a@example.com", "c@example.com"])
    assert [r.email for r in cc] == ["c@example.com"]


def test_recipient_limit(tmp_path):
    st = make_settings(tmp_path, max_recipients_per_task=3)
    svc = ValidatorService(st)
    with pytest.raises(ValidationFailed) as ei:
        _submit(svc, to=[f"u{i}@example.com" for i in range(4)])
    assert any("上限" in e for e in ei.value.errors)


# ---------------- 发件人 ----------------
def test_sender_default_when_omitted(svc):
    _, _, sender, *_ = _submit(svc, from_addr=None)
    assert sender == "noreply@test.local"


def test_sender_must_be_in_allow_list(tmp_path):
    st = make_settings(tmp_path, allowed_from_addresses="boss@example.com")
    svc = ValidatorService(st)
    _, _, sender, *_ = _submit(svc, from_addr="boss@example.com")
    assert sender == "boss@example.com"
    with pytest.raises(ValidationFailed) as ei:
        _submit(svc, from_addr="spoof@example.com")
    assert any("不在允许列表" in e for e in ei.value.errors)


def test_subject_header_injection_rejected(svc):
    with pytest.raises(ValidationFailed) as ei:
        _submit(svc, subject="hi\r\nBcc: victim@example.com")
    assert any("换行" in e for e in ei.value.errors)


# ---------------- 附件 ----------------
def test_attachment_ok(svc, tmp_path):
    f = tmp_path / "报告.pdf"
    f.write_bytes(b"%PDF-1.4 test")
    *_, atts, res = _submit(svc, attachments=[str(f)])
    assert res.passed and len(atts) == 1
    assert atts[0].size == 13 and len(atts[0].sha256) == 64


def test_attachment_blocked_extension(svc, tmp_path):
    f = tmp_path / "setup.exe"
    f.write_bytes(b"MZ")
    with pytest.raises(ValidationFailed) as ei:
        _submit(svc, attachments=[str(f)])
    assert any("黑名单" in e for e in ei.value.errors)


@pytest.mark.parametrize("name", ["a.bat", "b.ps1", "c.xlsm", "d.EXE", "e.JAR"])
def test_blocked_extensions_case_insensitive(svc, tmp_path, name):
    f = tmp_path / name
    f.write_bytes(b"x")
    with pytest.raises(ValidationFailed):
        _submit(svc, attachments=[str(f)])


def test_attachment_too_large(tmp_path):
    st = make_settings(tmp_path, attachment_max_size_mb=0.001)  # ≈1KB
    f = tmp_path / "big.bin"
    f.write_bytes(b"0" * 5000)
    with pytest.raises(ValidationFailed) as ei:
        _submit(ValidatorService(st), attachments=[str(f)])
    assert any("单文件上限" in e for e in ei.value.errors)


def test_attachment_total_too_large(tmp_path):
    st = make_settings(tmp_path, attachment_max_size_mb=0.01, attachment_total_max_size_mb=0.015)
    for i in range(3):
        (tmp_path / f"p{i}.bin").write_bytes(b"0" * 6000)
    with pytest.raises(ValidationFailed) as ei:
        _submit(ValidatorService(st), attachments=[str(tmp_path / f"p{i}.bin") for i in range(3)])
    assert any("总大小" in e for e in ei.value.errors)


def test_attachment_outside_allowed_dir(tmp_path, svc):
    outside = tmp_path.parent / "outside-secret.pdf"
    outside.write_bytes(b"x")
    try:
        with pytest.raises(ValidationFailed) as ei:
            _submit(svc, attachments=[str(outside)])
        assert any("不在允许目录" in e for e in ei.value.errors)
    finally:
        outside.unlink()


def test_attachment_missing_file(svc, tmp_path):
    with pytest.raises(ValidationFailed) as ei:
        _submit(svc, attachments=[str(tmp_path / "nope.pdf")])
    assert any("不存在" in e for e in ei.value.errors)


def test_attachment_empty_file(svc, tmp_path):
    f = tmp_path / "empty.pdf"
    f.write_bytes(b"")
    with pytest.raises(ValidationFailed) as ei:
        _submit(svc, attachments=[str(f)])
    assert any("空文件" in e for e in ei.value.errors)


# ---------------- 审批规则 ----------------
def test_approval_by_threshold(tmp_path):
    st = make_settings(tmp_path, approval_threshold=3)
    svc = ValidatorService(st)
    *_, res = _submit(svc, to=[f"u{i}@example.com" for i in range(3)])
    assert res.need_approval and "阈值" in res.approval_reason
    *_, res = _submit(svc, to=[f"u{i}@example.com" for i in range(2)])
    assert not res.need_approval


def test_approval_by_domain_suffix(tmp_path):
    st = make_settings(tmp_path, approval_required_domains="qq.com")
    svc = ValidatorService(st)
    *_, res = _submit(svc, to=["someone@qq.com"])
    assert res.need_approval and "qq.com" in res.approval_reason
    *_, res = _submit(svc, to=["someone@mail.qq.com"])
    assert res.need_approval
    *_, res = _submit(svc, to=["someone@example.com"])
    assert not res.need_approval


def test_single_auto_approve_override(tmp_path):
    st = make_settings(tmp_path, approval_threshold=2, auto_approve_single=True)
    svc = ValidatorService(st)
    *_, res = _submit(svc, kind="single", to=["a@example.com", "b@example.com"])
    assert not res.need_approval
    *_, res = _submit(svc, kind="bulk", to=["a@example.com", "b@example.com"])
    assert res.need_approval
