"""
结构化日志。

- 控制台：开发时用可读文本，生产（LOG_JSON=true）用 JSON 行，便于采集进 ELK / Loki。
- 文件：按大小轮转（10MB × 5 份），始终为 JSON 行。
- 安全：内置脱敏过滤器，任何日志消息里出现 SMTP 密码 / API Key 都会被替换为 ***。
"""

from __future__ import annotations

import json
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Optional

# 服务名，出现在每条 JSON 日志里，便于多服务统一检索
SERVICE_NAME = "smtp-mcp-server"

# 日志记录里允许从 extra 带出的字段黑名单（这些由 formatter 自己生成）
_RESERVED = {
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
    "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
    "created", "msecs", "relativeCreated", "thread", "threadName",
    "processName", "process", "taskName", "asctime", "message",
}


class SensitiveDataFilter(logging.Filter):
    """把消息与 extra 中出现的敏感明文替换成 ***。"""

    def __init__(self, secrets: Optional[List[str]] = None) -> None:
        super().__init__()
        # 只保留长度 >= 4 的敏感值，避免把空串/短串误替换
        self.secrets = [s for s in (secrets or []) if len(s) >= 4]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for s in self.secrets:
            if s in msg:
                msg = msg.replace(s, "***")
                record.msg = msg
                record.args = ()
        # extra 中的字符串字段同样脱敏
        for k, v in list(record.__dict__.items()):
            if k in _RESERVED or not isinstance(v, str):
                continue
            for s in self.secrets:
                if s in v:
                    record.__dict__[k] = v.replace(s, "***")
                    break
        return True


class JsonFormatter(logging.Formatter):
    """把 LogRecord 序列化成单行 JSON。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": self.formatTime(record, datefmt="%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "service": SERVICE_NAME,
            "message": record.getMessage(),
        }
        # 附加字段：logger.info("...", extra={"task_id": ...}) 里的自定义键
        for k, v in record.__dict__.items():
            if k not in _RESERVED and not k.startswith("_"):
                try:
                    json.dumps(v)
                    payload[k] = v
                except (TypeError, ValueError):
                    payload[k] = repr(v)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class ConsoleFormatter(logging.Formatter):
    """开发用可读格式。"""

    fmt = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"

    def __init__(self) -> None:
        super().__init__(self.fmt, datefmt="%H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        base = super().format(record)
        extras = [
            f"{k}={v}" for k, v in record.__dict__.items()
            if k not in _RESERVED and not k.startswith("_")
        ]
        return f"{base}  {' '.join(extras)}" if extras else base


_configured = False


def setup_logging(level: str = "INFO", log_dir: Optional[Path] = None,
                  json_console: bool = True, secrets: Optional[List[str]] = None) -> None:
    """
    初始化全局日志。重复调用安全（幂等）。

    :param level: 日志级别，如 INFO / DEBUG
    :param log_dir: 文件日志目录；None 则不写文件
    :param json_console: 控制台是否输出 JSON 行
    :param secrets: 需要脱敏的明文列表
    """
    global _configured
    if _configured:
        return

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # 清空 uvicorn / 旧 handler 可能带入的重复输出
    root.handlers.clear()

    sensitive = SensitiveDataFilter(secrets)

    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(JsonFormatter() if json_console else ConsoleFormatter())
    console.addFilter(sensitive)
    root.addHandler(console)

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_dir / "smtp-mcp-server.log", maxBytes=10 * 1024 * 1024,
            backupCount=5, encoding="utf-8",
        )
        file_handler.setFormatter(JsonFormatter())
        file_handler.addFilter(sensitive)
        root.addHandler(file_handler)

    # 第三方库降噪
    for noisy in ("httpx", "httpcore", "mcp", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _configured = True


def get_logger(name: str) -> logging.Logger:
    """获取带服务前缀的 logger，例如 src.queue_service。"""
    return logging.getLogger(name)


def reset_logging_for_tests() -> None:
    """测试用：重置全局日志状态，便于重新 setup。"""
    global _configured
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    _configured = False
