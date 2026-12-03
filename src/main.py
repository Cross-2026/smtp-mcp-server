"""
MCP 服务入口（Streamable HTTP）。

职责：
1. 组装依赖：Settings → Database → TaskRepository → QueueService；
2. 创建 MCPServer，注册工具与 /health 路由，lifespan 内启动 / 停止后台调度线程；
3. 套上 API Key 鉴权中间件（Bearer / X-API-Key），只监听内网地址；
4. uvicorn 启动。

安全：
- 未配置 API_KEYS 且监听地址不是回环 → 拒绝启动（防止裸奔）。
- SMTP 凭证只在 Settings 中，由 smtp_service 在建立连接时读取，本文件不接触明文密码。
"""

from __future__ import annotations

import asyncio
import hmac
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

from src.config import Settings, settings as default_settings
from src.service.queue_service import QueueService
from src.service.smtp_service import SMTPService
from src.service.validator_service import ValidatorService
from src.storage.db import Database
from src.storage.task_repo import TaskRepository
from src.tools.send_bulk_email import register_send_bulk_email
from src.tools.send_email import register_send_email
from src.tools.task_query import register_task_query
from src.utils.logger import get_logger, setup_logging

log = get_logger(__name__)


# ----------------------------------------------------------------------
# 依赖容器
# ----------------------------------------------------------------------
@dataclass
class AppContext:
    """进程级共享对象（线程安全：仓储每次操作独立连接，QueueService 自带锁）。"""

    settings: Settings
    db: Database
    repo: TaskRepository
    queue: QueueService


def build_context(settings: Optional[Settings] = None) -> AppContext:
    """根据配置装配数据库、仓储、队列服务，并确保表结构存在。"""
    st = settings or default_settings
    db = Database(st.database_url)
    db.init_schema()
    repo = TaskRepository(db)
    queue = QueueService(repo, ValidatorService(st), SMTPService(st), st)
    return AppContext(settings=st, db=db, repo=repo, queue=queue)


# ----------------------------------------------------------------------
# 鉴权中间件（纯 ASGI，避免依赖 Starlette 版本差异）
# ----------------------------------------------------------------------
class APIKeyMiddleware:
    """
    校证请求是否携带合法 API Key。

    接受两种写法：
        Authorization: Bearer <api-key>
        X-API-Key: <api-key>
    /health 不鉴权。未配置 API_KEYS 时放行（main() 已保证此时只可能是回环监听）。
    """

    def __init__(self, app: Callable, api_keys: List[str], exempt_paths: Tuple[str, ...] = ("/health",)) -> None:
        self.app = app
        self.api_keys = api_keys
        self.exempt_paths = exempt_paths

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http" or scope.get("path") in self.exempt_paths or not self.api_keys:
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        presented = ""
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            presented = auth[7:].strip()
        elif headers.get("x-api-key"):
            presented = headers["x-api-key"].strip()

        if presented and any(hmac.compare_digest(presented, k) for k in self.api_keys):
            # 把调用方标识写进 scope，便于审计日志区分不同 Agent
            scope.setdefault("state", {})["client_id"] = "key-" + hmac.new(
                presented.encode(), b"smtp-mcp", digestmod="sha256").hexdigest()[:8]
            await self.app(scope, receive, send)
            return

        log.warning("unauthorized request", extra={"path": scope.get("path"), "client": scope.get("client")})
        await send({
            "type": "http.response.start", "status": 401,
            "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")],
        })
        await send({"type": "http.response.body", "body": b'{"error":"unauthorized: missing or invalid API key"}'})


# ----------------------------------------------------------------------
# MCP Server 与 ASGI 应用
# ----------------------------------------------------------------------
def create_server(ctx: AppContext):
    """创建 MCPServer：注册工具、健康检查路由、lifespan。"""
    from mcp.server.mcpserver import MCPServer
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    @asynccontextmanager
    async def lifespan(server: MCPServer) -> AsyncIterator[Dict[str, Any]]:
        # 启动后台调度线程（独立于事件循环，不阻塞 MCP 请求处理）
        ctx.queue.start_dispatcher("dispatcher")
        try:
            yield {"queue": ctx.queue}
        finally:
            # 停止时等待当前批次收尾，未发完的任务回到队列，重启后续发
            await asyncio.to_thread(ctx.queue.stop_dispatcher)

    server = MCPServer(
        name="smtp-mcp-server",
        instructions=(
            "内网邮件发送服务。使用 send_email 发送单封邮件，send_bulk_email 批量群发（自动分批限流）；"
            "群发可能进入人工审批队列，用 get_email_task 查询进度。所有 SMTP 凭证由服务端持有，工具参数中无需也不允许传入。"
        ),
        lifespan=lifespan,
    )

    # 注册工具（闭包捕获队列服务）
    register_send_email(server, ctx.queue)
    register_send_bulk_email(server, ctx.queue)
    register_task_query(server, ctx.queue)

    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        """健康检查：只暴露最小信息，不含任何凭证。"""
        return JSONResponse({"status": "ok", "service": "smtp-mcp-server",
                             "dispatcher_alive": any(t.is_alive() for t in ctx.queue._threads)})

    return server


def create_app(ctx: Optional[AppContext] = None):
    """构建完整的 ASGI 应用（含鉴权中间件）。供 uvicorn 与测试使用。"""
    from mcp.server.transport_security import TransportSecuritySettings

    ctx = ctx or build_context()
    st = ctx.settings
    server = create_server(ctx)
    # 回环地址：SDK 默认的本地 Host 白名单；内网地址：必须显式配置 DNS_REBINDING_ALLOWED_HOSTS，
    # 否则只能关闭保护（并给出警告），避免出现「全部请求被 421 拒绝」的假死状态
    if st.is_loopback:
        protection, allowed_hosts = True, (st.allowed_hosts_list or ["127.0.0.1:*", "localhost:*", "[::1]:*"])
    elif st.allowed_hosts_list:
        protection, allowed_hosts = True, st.allowed_hosts_list
    else:
        protection, allowed_hosts = False, []
        log.warning("非回环监听且未配置 DNS_REBINDING_ALLOWED_HOSTS，已关闭 DNS 重绑定保护；"
                    "内网部署建议配置为 BIND_HOST:port")
    # Origin 白名单由 Host 白名单推导（host:* → http://host:*）。
    # SDK 规定：请求一旦带 Origin 头就必须命中白名单，否则 403，所以两者要保持一致
    allowed_origins = ["http://" + h for h in allowed_hosts]
    app = server.streamable_http_app(
        streamable_http_path=st.mcp_path,
        json_response=st.json_response,
        stateless_http=st.stateless_http,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=protection,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        ),
        host=st.bind_host,
    )
    # 中间件必须在应用启动前添加
    app.add_middleware(APIKeyMiddleware, api_keys=st.api_key_list)  # type: ignore[arg-type]
    return app


# ----------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------
def _preflight(st: Settings) -> None:
    """启动前安全检查：不满足则直接退出。"""
    if not st.api_key_list and not st.is_loopback:
        sys.exit(
            f"[安全拒绝] BIND_HOST={st.bind_host} 不是回环地址，但未配置 API_KEYS；"
            f"内网部署必须设置 API_KEYS（参考 .env.example）。"
        )
    if not st.default_from:
        log.warning("DEFAULT_FROM 未配置，调用方必须在 from_addr 中显式指定发件地址")
    if not st.attachment_allowed_dirs:
        log.warning("ATTACHMENT_ALLOWED_DIRS 未配置，附件路径不受沙箱限制（仅建议开发环境）")


def main() -> None:
    """命令行入口：`smtp-mcp-server` 或 `python -m src.main`。"""
    import uvicorn

    st = default_settings
    setup_logging(st.log_level, st.log_path, st.log_json, st.redact_secrets())
    _preflight(st)

    ctx = build_context(st)
    app = create_app(ctx)

    log.info("smtp-mcp-server starting", extra={
        "host": st.bind_host, "port": st.bind_port, "path": st.mcp_path,
        "auth": "api-key" if st.api_key_list else "none(loopback)",
        "smtp_host": st.smtp_host, "smtp_port": st.smtp_port,
        "db": ctx.db.dialect,
    })
    uvicorn.run(
        app,
        host=st.bind_host,
        port=st.bind_port,
        log_level="warning",   # 日志交给本模块的结构化 logger
        access_log=False,
    )


if __name__ == "__main__":
    main()
