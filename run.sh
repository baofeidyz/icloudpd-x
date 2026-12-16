#!/bin/sh
# 应用启动：迁移先行，随后服务（SIGTERM 由 tini 转发，uvicorn 优雅停机）
set -e
cd /app
python -m alembic upgrade head
exec python -m backend.app.main
