# syntax=docker/dockerfile:1
# ============================================================
# SMTP MCP Server 镜像
# 宿主机验证发信成功后再构建：docker build -t smtp-mcp-server:0.1.0 .
# 镜像源不通时：docker build --build-arg PIP_INDEX_URL=https://pypi.org/simple .
# ============================================================
FROM python:3.11-slim AS base

# 禁止生成 .pyc、强制 stdout/stderr 不缓冲（日志实时输出）
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 镜像源作为构建参数，换网络环境时可用 --build-arg 覆盖
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ENV PIP_INDEX_URL=${PIP_INDEX_URL}

WORKDIR /app

# ---- 应用 + 依赖：直接 `pip install .`，依赖清单只在 pyproject.toml 维护一份，
#      避免 Dockerfile 手抄一遍导致版本漂移（代价是改代码时会重新装依赖，可接受）----
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir .

# 数据 / 日志 / 附件目录（运行时由 compose 挂载卷覆盖）
RUN mkdir -p /app/data /app/logs /app/attachments && \
    useradd -m -u 1000 mailer && chown -R mailer:mailer /app
USER mailer

VOLUME ["/app/data", "/app/logs", "/app/attachments"]

EXPOSE 8000

# 健康检查：仅探测 /health（该路由不鉴权、不含敏感信息）
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status==200 else 1)"

# 不写 CMD 中的任何凭证；全部通过 compose env_file / secrets 注入。
# pip install . 后也可以直接用入口命令 smtp-mcp-server / smtp-mcp-admin
CMD ["python", "-m", "src.main"]
