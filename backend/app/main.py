"""服务入口：容器内运行的服务启动点。

- 统一脱敏日志（T19）
- 启动恢复（lease 回收/孤儿识别）
- 前端静态资源由后端服务（spec §3）
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from backend.app.api.app import create_app
from backend.app.observability.redaction import configure_root_logging
from backend.app.service import ServiceContainer

FRONTEND_DIST_CANDIDATES = [
    Path(os.environ.get("FRONTEND_DIST", "/app/frontend/dist")),
    Path(__file__).resolve().parents[2] / "frontend" / "dist",
]


def build_container() -> ServiceContainer:
    from backend.app.persistence.db import resolve_db_url
    from backend.app.service import build_default_adapter

    config_dir = os.environ.get("CONFIG_DIR", "/config")
    container = ServiceContainer(
        db_url=resolve_db_url(os.environ.get("ICLOUD_BACKUP_DB")),
        adapter=build_default_adapter(config_dir),
        storage_root_path=os.environ.get("PHOTOS_DIR", "/photos"),
    )
    container.bootstrap_account()
    return container


def mount_frontend(app) -> None:  # noqa: ANN001
    from fastapi.staticfiles import StaticFiles
    from starlette.responses import FileResponse

    for candidate in FRONTEND_DIST_CANDIDATES:
        if candidate.is_dir():
            assets = candidate / "assets"
            if assets.is_dir():
                app.mount(
                    "/assets",
                    StaticFiles(directory=assets),
                    name="assets",
                )

            index_file = candidate / "index.html"

            @app.get("/", include_in_schema=False)
            async def index(_file: Path = index_file):  # noqa: ANN202
                return FileResponse(_file)

            @app.get("/{full_path:path}", include_in_schema=False)
            async def spa_fallback(full_path: str, _file: Path = index_file, _root: Path = candidate):  # noqa: ANN202
                """SPA history 路由回退：非 API/健康检查/已挂载资产的路径一律回落 index.html。

                注册顺序在全部 API 路由之后，因此不会遮蔽真实端点；
                未知 /api 路径仍返回 JSON 404。
                """
                from fastapi import HTTPException

                if full_path.startswith(("api/", "health")):
                    raise HTTPException(status_code=404, detail="Not Found")
                direct = _root / full_path
                if direct.is_file():
                    return FileResponse(direct)
                return FileResponse(_file)

            logging.getLogger(__name__).info("serving frontend from %s", candidate)
            return
    logging.getLogger(__name__).warning("frontend dist not found; API-only mode")


def main() -> None:
    configure_root_logging()
    logger = logging.getLogger("main")
    container = build_container()
    config_dir = os.environ.get("CONFIG_DIR", "/config")

    from backend.app.channel import TelegramControl
    from backend.app.scheduler.scheduler import BackupScheduler

    # Telegram 渠道控制面：装配/热重启/状态（WebUI 端点与扇出线程共用同一实例）
    telegram = TelegramControl(container, config_dir=config_dir)
    telegram.start()
    # scheduler 先于 app 构造：PATCH /settings 写库后经 app 调 apply_settings() 即时生效
    # （此前硬编码默认值，daily_scan_enabled 等设置写入全项目无人读取）
    scheduler = BackupScheduler(container)
    app = create_app(container, config_dir=config_dir, telegram_control=telegram, scheduler=scheduler)
    mount_frontend(app)

    scheduler.start()
    # 备份完成信号线程（Telegram 完成汇总 / Webhook「备份完成」通知的数据源）
    container.sync_watcher.start()
    # 上次未跑完的本地索引文件哈希核验：启动即续跑（无待核验文件时不起线程）
    container.start_background_verification()
    logger.info("service starting")

    try:
        import uvicorn

        uvicorn.run(
            app,
            host=os.environ.get("BIND_HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "7788")),
            log_config=None,  # 使用已配置的脱敏日志
            access_log=False,
        )
    finally:
        scheduler.shutdown()
        container.sync_watcher.stop()
        telegram.stop()
        # 渠道线程挂在 telegram.manager 上，已随 manager.stop() 停止扇出；
        # 这里显式停 webhook 自己的投递线程（允许在途请求收尾，超时 5s）
        app.state.webhook.stop()
        container.stop_workers()
    _ = sys


if __name__ == "__main__":
    main()
