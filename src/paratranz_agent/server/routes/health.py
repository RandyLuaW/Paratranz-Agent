"""服务状态与实时事件：健康探针、工具清单、SSE 日志流。"""

from __future__ import annotations

import asyncio
import json
import queue

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

from ..deps import Deps
from ..tools import TOOL_SPECS


def register(app: FastAPI, d: Deps) -> None:
    """把本组路由挂到 app 上。"""
    store, bus, runner, mock = (
        d.store,
        d.bus,
        d.runner,
        d.mock,
    )

    @app.get("/api/health")
    def health() -> dict:
        from ... import __version__

        s = store.load()
        return {
            "ok": True,
            "version": __version__,
            "mock": mock,
            "configured": mock or bool(s.token and s.project_id),
            "project_id": s.project_id,
            "llm": any(x.enabled and x.api_key for x in s.providers),
            "providers": len(s.providers),
            "dry_run": s.dry_run,
            "jobs": len(runner.jobs),
        }

    @app.get("/api/tools")
    def tools() -> dict:
        return {"tools": TOOL_SPECS}

    @app.get("/api/notice")
    def get_notice() -> dict:
        """首次启动的免费声明：`pending=true` 时前端弹一次，确认后不再弹。"""
        from ..notice import payload

        return payload(d.ctx.state_dir)

    @app.post("/api/notice/ack")
    def ack_notice() -> dict:
        """记下「已确认」。幂等：重复调用只是再写一次同样的标记。"""
        from ..notice import acknowledge, payload

        acknowledge(d.ctx.state_dir)
        return {"ok": True, **payload(d.ctx.state_dir)}

    @app.post("/api/fs/pick")
    def pick_local_path(body: dict | None = None) -> dict:
        """拉起本机系统原生文件管理器，让用户可视化选择目录或文件。"""
        from ..fs_picker import (
            PickerBusyError,
            PickerError,
            PickerUnsupportedError,
            pick_path,
        )

        data = body or {}
        kind = str(data.get("kind") or "dir").strip().lower()
        title = str(data.get("title") or "")
        initial_dir = str(data.get("initial_dir") or "")
        exts = str(data.get("exts") or "")
        try:
            res = pick_path(kind=kind, title=title, initial_dir=initial_dir, exts=exts)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except PickerBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except PickerUnsupportedError as exc:
            raise HTTPException(501, str(exc)) from exc
        except PickerError as exc:
            raise HTTPException(500, str(exc)) from exc
        return {"ok": True, **res}

    @app.get("/api/events")
    async def events(request: Request) -> StreamingResponse:
        q = bus.subscribe()

        async def gen():
            try:
                yield ": connected\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev = q.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.25)
                        yield ": ping\n\n"
                        continue
                    yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
            finally:
                bus.unsubscribe(q)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
