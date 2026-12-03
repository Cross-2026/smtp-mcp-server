"""
前置校验服务：在任务入库 / 发送之前把不合规的请求挡住。

校验项：
1. 收件人：格式合法（去重）、非空、数量不超过单任务上限；
2. 发件人：只能使用 default_from 或白名单地址，防止 Agent 伪造任意发件人；
3. 附件：
   - 必须是绝对路径、真实文件、位于允许目录内（路径沙箱，防目录穿越）；
   - 后缀不在黑名单（可执行文件、脚本、宏文档等）；
   - 单文件大小 / 总大小不超过限制；
   - 文件名不含控制字符；
4. 审批判定：收件人数达到阈值、或收件域名命中需审批列表 → 必须人工审批。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Set, Tuple

from src.config import Settings
from src.models.email_task import Attachment, Recipient
from src.utils.logger import get_logger

log = get_logger(__name__)

# 简化版邮箱正则：本地部分@域名；够用于前置过滤，最终由 SMTP 服务器裁决
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

# 文件名中的控制字符
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


class ValidationFailed(Exception):
    """校验失败；errors 为全部错误列表（一次性反馈给 Agent，便于一次性修正）。"""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


@dataclass
class ValidationResult:
    """一次完整校验的结果。"""

    passed: bool = True
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    need_approval: bool = False
    approval_reason: str = ""


class ValidatorService:
    """无状态校验器，所有阈值来自 Settings。"""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or Settings()

    # ------------------------------------------------------------------
    # 收件人 / 发件人
    # ------------------------------------------------------------------
    @staticmethod
    def is_valid_email(addr: str) -> bool:
        """判断邮箱格式是否合法。"""
        return bool(_EMAIL_RE.match(addr.strip()))

    def normalize_recipients(self, items: Iterable[object], field_name: str = "to",
                             errors: Optional[List[str]] = None) -> List[Recipient]:
        """
        规范化收件人列表：
        - 接受 "a@b.c" / "名字 <a@b.c>" / dict / Recipient；
        - 统一小写去重（保持顺序）；
        - 非法格式记入 errors 并跳过。
        """
        errors = errors if errors is not None else []
        seen: Set[str] = set()
        result: List[Recipient] = []
        for item in items:
            email, name = _parse_recipient(item)
            if not email:
                errors.append(f"{field_name}: 无法解析收件人 {item!r}")
                continue
            email = email.strip().lower()
            if not self.is_valid_email(email):
                errors.append(f"{field_name}: 邮箱格式非法 {email}")
                continue
            if email in seen:
                continue  # 静默去重
            seen.add(email)
            result.append(Recipient(email=email, name=name))
        return result

    def check_recipient_count(self, count: int, errors: List[str]) -> None:
        """收件人数量上限。"""
        limit = self.settings.max_recipients_per_task
        if count > limit:
            errors.append(f"收件人数量 {count} 超过单任务上限 {limit}，请拆分为多个任务")

    def check_sender(self, from_addr: Optional[str]) -> Tuple[str, List[str]]:
        """
        校验发件地址。
        返回 (实际使用的发件地址, 错误列表)。None / 空字符串 → 使用 default_from。
        """
        errors: List[str] = []
        default = self.settings.default_from.strip().lower()
        if not from_addr:
            if not default:
                errors.append("未配置 DEFAULT_FROM，且调用方未指定 from_addr")
            return default, errors
        addr = from_addr.strip().lower()
        if not self.is_valid_email(addr):
            errors.append(f"发件地址格式非法: {from_addr}")
            return addr, errors
        allowed = {default, *self.settings.allowed_from_list} if default else set(self.settings.allowed_from_list)
        if addr not in allowed:
            errors.append(f"发件地址 {addr} 不在允许列表内（仅允许 {sorted(allowed)}）")
        return addr, errors

    # ------------------------------------------------------------------
    # 附件
    # ------------------------------------------------------------------
    def check_attachments(self, paths: Sequence[str], errors: List[str]) -> List[Attachment]:
        """
        校验并生成附件元数据列表（不读取文件内容）。
        任一附件不合规即记录错误；调用方在 errors 非空时应拒绝整个任务。
        """
        result: List[Attachment] = []
        seen: Set[str] = set()
        total = 0
        max_each = int(self.settings.attachment_max_size_mb * 1024 * 1024)
        max_total = int(self.settings.attachment_total_max_size_mb * 1024 * 1024)
        allowed_dirs = self.settings.allowed_dirs

        for raw in paths:
            p = _to_abs_path(raw)
            key = str(p).lower()
            if key in seen:
                errors.append(f"附件重复: {raw}")
                continue
            seen.add(key)

            # 1) 存在性
            if not p.is_file():
                errors.append(f"附件不存在或不是文件: {raw}")
                continue

            # 2) 路径沙箱：解析符号链接后必须落在允许目录内
            real = p.resolve()
            if allowed_dirs and not any(_is_relative_to(real, d) for d in allowed_dirs):
                errors.append(f"附件 {raw} 不在允许目录内（{[str(d) for d in allowed_dirs]}）")
                continue

            # 3) 文件名安全 + 后缀黑名单
            filename = p.name
            if _CTRL_RE.search(filename) or len(filename) > 200:
                errors.append(f"附件文件名非法: {filename!r}")
                continue
            ext = p.suffix.lstrip(".").lower()
            if ext in self.settings.blocked_extensions:
                errors.append(f"附件 {filename} 的后缀 .{ext} 在黑名单中，禁止发送")
                continue
            # 双扩展名陷阱（如 report.pdf.exe 已被上面拦截；这里补充无扩展名 + 尾随点/空格）
            if filename.endswith((" ", ".")):
                errors.append(f"附件文件名以空格或点结尾: {filename!r}")
                continue

            # 4) 大小限制
            size = p.stat().st_size
            if size == 0:
                errors.append(f"附件 {filename} 为空文件")
                continue
            if size > max_each:
                errors.append(
                    f"附件 {filename} 大小 {size / 1024 / 1024:.1f}MB 超过单文件上限 "
                    f"{self.settings.attachment_max_size_mb}MB"
                )
                continue
            total += size
            if total > max_total:
                errors.append(
                    f"附件总大小超过上限 {self.settings.attachment_total_max_size_mb}MB（{filename} 之后）"
                )
                break

            result.append(Attachment(path=str(real), filename=filename, size=size, sha256=_sha256(real)))
        return result

    # ------------------------------------------------------------------
    # 审批判定
    # ------------------------------------------------------------------
    def needs_approval(self, kind: str, recipients: Sequence[Recipient]) -> Tuple[bool, str]:
        """
        判断任务是否需要人工审批。返回 (是否需要, 原因)。

        规则（任一命中即需要）：
        - 批量任务且收件人数 >= APPROVAL_THRESHOLD；
        - 单发任务收件人数 >= APPROVAL_THRESHOLD（除非 AUTO_APPROVE_SINGLE=true）；
        - 任一收件域名命中 APPROVAL_REQUIRED_DOMAINS（支持后缀匹配，如 qq.com 匹配 xxx@qq.com）。
        """
        domains_required = self.settings.approval_domain_list
        count = len(recipients)
        threshold = self.settings.approval_threshold

        if domains_required:
            for r in recipients:
                domain = str(r.email).rsplit("@", 1)[-1]
                if any(domain == d or domain.endswith("." + d) for d in domains_required):
                    return True, f"收件域名 {domain} 在需审批列表中"
        if count >= threshold and not (kind == "single" and self.settings.auto_approve_single):
            return True, f"收件人数 {count} 达到审批阈值 {threshold}"
        return False, ""

    # ------------------------------------------------------------------
    # 组合校验
    # ------------------------------------------------------------------
    def validate_request(
        self,
        *,
        kind: str,
        from_addr: Optional[str],
        to: Iterable[object],
        cc: Iterable[object],
        attachments: Sequence[str],
        body: str,
        subject: str,
    ) -> Tuple[List[Recipient], List[Recipient], str, List[Attachment], ValidationResult]:
        """
        一次性校验整个发送请求。

        返回 (to, cc, from_addr, attachments, ValidationResult)。
        passed=False 时 errors 非空；need_approval=True 时调用方应把任务置为 PENDING。
        """
        res = ValidationResult()
        errors: List[str] = res.errors

        if not subject or not subject.strip():
            errors.append("subject 不能为空")
        elif "\n" in subject or "\r" in subject:
            errors.append("subject 不能包含换行符")
        if not body or not body.strip():
            errors.append("body 不能为空")
        elif len(body) > 200_000:
            errors.append("body 超过 200000 字符上限")

        recipients_to = self.normalize_recipients(to, "to", errors)
        recipients_cc = self.normalize_recipients(cc, "cc", errors)
        # 抄送不能与收件人重复
        to_set = {str(r.email) for r in recipients_to}
        recipients_cc = [r for r in recipients_cc if str(r.email) not in to_set]
        if not recipients_to:
            errors.append("to 至少需要一个有效收件人")
        self.check_recipient_count(len(recipients_to) + len(recipients_cc), errors)

        sender, sender_errors = self.check_sender(from_addr)
        errors.extend(sender_errors)
        atts = self.check_attachments(attachments, errors)

        res.passed = not errors
        if res.passed:
            res.need_approval, res.approval_reason = self.needs_approval(kind, recipients_to + recipients_cc)
        return recipients_to, recipients_cc, sender, atts, res


# ----------------------------------------------------------------------
# 辅助函数
# ----------------------------------------------------------------------
def _parse_recipient(item: object) -> Tuple[str, str]:
    """把多种输入形态解析为 (email, name)。"""
    if isinstance(item, Recipient):
        return str(item.email), item.name
    if isinstance(item, dict):
        return str(item.get("email", "")), str(item.get("name", "") or "")
    if isinstance(item, str):
        s = item.strip()
        m = re.match(r'^(?:"?([^"<]*)"?\s*)<([^>]+)>$', s)
        if m:
            return m.group(2).strip(), m.group(1).strip()
        return s, ""
    return "", ""


def _to_abs_path(raw: str) -> Path:
    """相对路径按当前工作目录解析为绝对路径（Path.resolve 在后面统一做）。"""
    return Path(raw).expanduser() if Path(raw).is_absolute() else Path.cwd() / raw


def _is_relative_to(path: Path, parent: Path) -> bool:
    """Python 3.9 兼容写法：判断 path 是否位于 parent 目录内。"""
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _sha256(path: Path, chunk: int = 1 << 20) -> str:
    """流式计算文件 sha256，用于审计去重。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


__all__ = ["ValidatorService", "ValidationFailed", "ValidationResult"]
