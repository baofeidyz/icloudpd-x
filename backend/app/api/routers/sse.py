"""SSE 实时事件流：状态快照 + 扫描日志回放 + EventHub 实时事件。"""

from __future__ import annotations

import asyncio
import json
import queue

from fastapi import APIRouter, Query, Request
from sse_starlette.sse import EventSourceResponse

from backend.app.api.common import (
    ApiContext,
)
from backend.app.lifecycle import stopping


def register(app, ctx: ApiContext):
    """注册本域路由（order-preserving；body 与拆分前逐字一致）。"""
    container = ctx.container
    completion_cache = ctx.completion_cache
    require_admin = ctx.require_admin

    router = APIRouter()

    @router.get("/api/v1/events")
    async def sse_events(request: Request, after_seq: int = Query(0, ge=0)):
        """实时事件流：状态快照 + 扫描日志回放（环形缓冲）+ EventHub 实时事件。

        数据源为线程安全的 EventHub（TaskQueue/扫描器/Telegram 共享）；
        订阅先于回放，重复事件由客户端按 seq 去重，断线重连时浏览器
        重放原 after_seq，由环形缓冲回放补齐缺口。
        """
        require_admin(request)
        hub_queue = container.hub.subscribe()

        async def stream():
            try:
                yield {"event": "snapshot", "data": json.dumps(global_status_snapshot())}
                # 回放 after_seq 之后的既有日志（订阅已建立，不会漏；重复由 seq 去重）
                for entry in container.scan_logs(after_seq=after_seq, limit=500)["entries"]:
                    yield {"event": "scan_progress", "data": json.dumps(entry)}
                ticks = 0
                while not stopping.is_set():
                    if await request.is_disconnected():
                        break
                    try:
                        # EventHub 在工作线程发布：阻塞 get 放到线程池，避免占用事件循环
                        event = await asyncio.to_thread(hub_queue.get, True, 0.5)
                        yield {"event": event.get("type", "update"), "data": json.dumps(event)}
                    except queue.Empty:
                        ticks += 1
                        if ticks % 30 == 0:
                            yield {"event": "ping", "data": "{}"}
            finally:
                container.hub.unsubscribe(hub_queue)

        return EventSourceResponse(stream())

    def global_status_snapshot() -> dict:
        # 与 /api/v1/status 同一份缓存快照：SSE 每次建连（含每次刷新页面）不再重算
        completion, _accounts = completion_cache.get()
        return {
            "completion": completion,
            "adapter": container.adapter_kind,
        }

    app.include_router(router)
