# 多阶段构建；基座为 Debian 稳定版（显式 pin tag，防 latest 漂移导致构建突变）
FROM debian:bookworm-slim AS builder

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 python3-venv python3-pip build-essential \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt /build/requirements.txt
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r /build/requirements.txt

# 运行阶段：非 root、最小依赖
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive
# tailscale 来自官方 apt 源的 stable 频道（bookworm.list 即指向 /stable/debian），
# 仅供 TAILSCALE_ENABLED=true 时使用；默认不启动，零额外进程。
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 gosu tini curl ca-certificates \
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
# 前端产物（CI/构建前由 npm run build 生成；本地构建同样）
COPY frontend/dist /app/frontend/dist

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    ICLOUD_BACKUP_DB=/database/icloud_backup.db \
    PHOTOS_DIR=/photos \
    PUID=1000 \
    PGID=1000

RUN chmod +x /entrypoint.sh /run.sh \
    && mkdir -p /config /database /photos \
    && chown -R icloudx:icloudx /config /database /photos

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8080/health/live || exit 1

# tini：正确转发 SIGTERM（stop_grace_period 内安全收尾）
ENTRYPOINT ["/usr/bin/tini", "--", "/entrypoint.sh"]
