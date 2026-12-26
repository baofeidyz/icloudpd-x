# 多阶段构建：
#   stage 1  node      — 前端编译（产物 dist，不进最终镜像）
#   stage 2  builder   — Python 依赖装进 venv（与 runtime 同基座，避免 glibc/ABI 错配）
#   stage 3  runtime   — python:3.13-slim-bookworm（与 CI 测试的 Python 3.13 对齐；
#                        显式 pin bookworm：tailscale apt 源与 entrypoint 语义锚定 Debian 12）
# CI/本地均无需预编译 frontend/dist——镜像构建自包含。

# ---------- stage 1: 前端 ----------
FROM --platform=$BUILDPLATFORM node:22-alpine AS frontend-build
WORKDIR /fe
COPY frontend/package.json ./
RUN npm install --no-package-lock --registry=https://registry.npmjs.org/
COPY frontend/ ./
RUN npm run build

# ---------- stage 2: Python 依赖 ----------
FROM python:3.13-slim-bookworm AS builder

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt /build/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /build/requirements.txt

# ---------- stage 3: 运行时 ----------
# 非 root、最小依赖；PUID/PGID 降权语义由 entrypoint.sh 实现（本文件不承载）
FROM python:3.13-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive
# tailscale 来自官方 apt 源的 stable 频道（bookworm.list 即指向 /stable/debian），
# 供内置 Tailscale 模块使用（TAILSCALE_ENABLED 默认 true；设 false 可关闭）。
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        gosu tini curl ca-certificates sudo \
    && curl -fsSL https://pkgs.tailscale.com/stable/debian/bookworm.noarmor.gpg \
        -o /usr/share/keyrings/tailscale-archive-keyring.gpg \
    && curl -fsSL https://pkgs.tailscale.com/stable/debian/bookworm.list \
        -o /etc/apt/sources.list.d/tailscale.list \
    && sed -i 's|^deb |deb [signed-by=/usr/share/keyrings/tailscale-archive-keyring.gpg] |' \
        /etc/apt/sources.list.d/tailscale.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends tailscale \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -r icloudx \
    && useradd -r -g icloudx -d /config -s /usr/sbin/nologin icloudx

COPY --from=builder /opt/venv /opt/venv
COPY backend /app/backend
COPY alembic.ini /app/alembic.ini
COPY entrypoint.sh /entrypoint.sh
COPY run.sh /run.sh
# 前端产物：来自 stage 1（镜像构建自包含，本地/CI 行为一致）
COPY --from=frontend-build /fe/dist /app/frontend/dist

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    ICLOUD_BACKUP_DB=/database/icloud_backup.db \
    PHOTOS_DIR=/photos \
    PUID=1000 \
    PGID=1000

RUN chmod +x /entrypoint.sh /run.sh \
    && mkdir -p /config /database /photos \
    && chown -R icloudx:icloudx /config /database /photos

EXPOSE 7788
# 探针打 /health/ready（含 DB SELECT 1）：healthy = 进程活着且数据库可用，
# 即「服务真正可用」；/health/live 只证明进程存活，uvicorn 一监听就 200，
# 不足以判定服务可用。interval 收紧到 10s：uvicorn 监听后尽快翻转 healthy。
# 注意 HEALTHCHECK 只影响 docker ps 的 (healthy) 标记与 `docker compose up --wait`，
# 不影响 `docker compose up -d` 的返回时机（后者本就不等健康检查）。
HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:7788/health/ready || exit 1

# tini：正确转发 SIGTERM（stop_grace_period 内安全收尾）
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/venv/bin/python", "-I", "/app/backend/app/lifecycle.py"]
