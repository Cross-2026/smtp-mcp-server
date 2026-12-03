"""
全局配置模块。

设计要点（凭证隔离）：
- 所有配置只从「环境变量 / .env 文件」读取，MCP 工具的入参里永远不包含 SMTP 密码。
- SMTP 密码使用 SecretStr 包装，打印 / repr / 日志时只会显示 ********。
- 本模块对外只暴露一个单例 `settings`，其他模块统一 `from src.config import settings` 取值。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import List

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 项目根目录（src/config.py 的上一级），用于定位 .env / 数据目录
PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """全部运行时配置。字段名即环境变量名（大小写不敏感）。"""

    model_config = SettingsConfigDict(
        # 优先读项目根目录的 .env，环境变量优先级高于 .env
        env_file=(str(PROJECT_ROOT / ".env"), ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---------------- 服务监听 ----------------
    bind_host: str = "127.0.0.1"
    bind_port: int = 8000
    mcp_path: str = "/mcp"
    # Streamable HTTP 是否以纯 JSON 响应（true）而非 SSE 流（false）返回；false 兼容性更好
    json_response: bool = False
    stateless_http: bool = False

    # ---------------- 鉴权 ----------------
    # 调用方 API Key，逗号分隔；留空 = 不鉴权（仅回环地址允许）
    api_keys: str = ""
    # DNS 重绑定保护允许的 Host 列表（逗号分隔，支持 host:* 通配）
    dns_rebinding_allowed_hosts: str = ""

    # ---------------- SMTP（凭证只在这里出现）----------------
    smtp_host: str = "127.0.0.1"
    smtp_port: int = 25
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    # Docker secrets 风格：把密码写进文件，这里只填文件路径（优先级高于 SMTP_PASSWORD）
    smtp_password_file: str = ""
    smtp_use_tls: bool = False       # 465 隐式 SSL
    smtp_starttls: bool = True       # 587 STARTTLS（use_tls=true 时忽略）
    smtp_timeout: float = 15.0
    smtp_max_retries: int = 3
    smtp_retry_delay: float = 2.0    # 指数退避基数（秒）
    default_from: str = ""
    default_from_name: str = "SMTP MCP Server"
    # 允许 Agent 指定的发件地址；留空 = 只允许 default_from
    allowed_from_addresses: str = ""

    # ---------------- 分批与限流 ----------------
    rate_limit_per_minute: int = 60
    batch_size: int = 20
    batch_interval_seconds: float = 2.0
    max_recipients_per_task: int = 500
    max_recipients_per_mail: int = 50

    # ---------------- 审批 ----------------
    approval_threshold: int = 10
    approval_required_domains: str = ""
    auto_approve_single: bool = False

    # ---------------- 附件 ----------------
    attachment_max_size_mb: float = 20.0
    attachment_total_max_size_mb: float = 50.0
    attachment_blocked_ext: str = (
        "exe,bat,cmd,com,scr,ps1,vbs,js,jar,msi,sh,hta,lnk,dll,reg,iso,docm,xlsm,pptm"
    )
    attachment_allowed_dirs: str = ""

    # ---------------- 存储 ----------------
    database_url: str = "sqlite:///./data/smtp_mcp.db"

    # ---------------- 调度 ----------------
    # 后台调度器轮询间隔（秒）
    dispatcher_poll_interval: float = 1.0
    # 调度器内允许并发的发送线程数；SMTP 连接是串行的，一般保持 1
    dispatcher_concurrency: int = 1
    # 服务关闭时等待进行中任务的最长时间（秒）
    dispatcher_shutdown_timeout: float = 30.0

    # ---------------- 日志 ----------------
    log_dir: str = "./logs"
    log_level: str = "INFO"
    log_json: bool = True

    # ------------------------------------------------------------------
    # 校验器
    # ------------------------------------------------------------------
    @field_validator("rate_limit_per_minute", "batch_size", "max_recipients_per_task",
                     "max_recipients_per_mail", "smtp_max_retries")
    @classmethod
    def _must_be_positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("must be > 0")
        return v

    # ------------------------------------------------------------------
    # 便捷属性：把逗号分隔的字符串拆成列表
    # ------------------------------------------------------------------
    @property
    def api_key_list(self) -> List[str]:
        return _split(self.api_keys)

    @property
    def blocked_extensions(self) -> List[str]:
        """小写、不带点的后缀列表。"""
        return [x.lstrip(".").lower() for x in _split(self.attachment_blocked_ext)]

    @property
    def allowed_dirs(self) -> List[Path]:
        """附件可读取目录（已解析为绝对路径）。"""
        return [Path(p).resolve() for p in _split(self.attachment_allowed_dirs)]

    @property
    def allowed_from_list(self) -> List[str]:
        return [x.lower() for x in _split(self.allowed_from_addresses)]

    @property
    def approval_domain_list(self) -> List[str]:
        return [x.lower() for x in _split(self.approval_required_domains)]

    @property
    def allowed_hosts_list(self) -> List[str]:
        return _split(self.dns_rebinding_allowed_hosts)

    @property
    def log_path(self) -> Path:
        return _resolve_path(self.log_dir)

    @property
    def is_loopback(self) -> bool:
        """是否只监听回环地址（本机）。"""
        return self.bind_host in {"127.0.0.1", "localhost", "::1"}

    def get_smtp_password(self) -> str:
        """
        唯一的明文取密入口，仅 smtp_service 在建立连接时调用。
        优先读取 SMTP_PASSWORD_FILE（Docker secrets），其次 SMTP_PASSWORD。
        """
        if self.smtp_password_file:
            return Path(self.smtp_password_file).read_text(encoding="utf-8").strip()
        return self.smtp_password.get_secret_value()

    def redact_secrets(self) -> List[str]:
        """返回需要脱敏的明文列表（密码、API Key），供日志过滤器使用。"""
        vals = [k for k in self.api_key_list if k]
        pwd = self.get_smtp_password()
        if pwd:
            vals.append(pwd)
        return vals


def _split(raw: str) -> List[str]:
    """把 'a, b ,c' 拆成 ['a','b','c']，自动去空白、去空项。"""
    return [x.strip() for x in raw.split(",") if x.strip()] if raw else []


def _resolve_path(p: str) -> Path:
    """相对路径统一相对项目根目录解析，避免受启动目录影响。"""
    path = Path(p)
    return path if path.is_absolute() else PROJECT_ROOT / path


@lru_cache
def get_settings() -> Settings:
    """惰性单例：首次访问时才读取环境变量，便于测试里 monkeypatch 环境后 reset。"""
    return Settings()


# 全局单例；各服务类通过构造参数注入，测试里可传入自定义 Settings 实例
settings = get_settings()
