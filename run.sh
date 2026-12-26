#!/bin/sh
# 应用启动：迁移先行，随后服务（SIGTERM 由 lifecycle 监督进程转发到本进程组，应用在时限内优雅停机）
set -e
cd /app

log() { printf '[run] %s\n' "$*"; }

# 迁移可能耗时（大库/慢盘），必须显式输出进度，否则网页未通期间 docker logs 无从判断
log "applying database migrations (alembic upgrade head)..."
python -m alembic upgrade head
log "migrations done; starting service"
exec python -m backend.app.main
