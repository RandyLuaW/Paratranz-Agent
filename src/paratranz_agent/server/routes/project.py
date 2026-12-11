"""平台数据查询与版本维护：项目概览、项目版本号、文件列表、任务列表。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from ...client import ParaTranzError
from ..deps import Deps
from ..params import as_bool


def register(app: FastAPI, d: Deps) -> None:
    """把本组路由挂到 app 上。"""
    ctx, registry = (
        d.ctx,
        d.registry,
    )

    @app.get("/api/project")
    def project() -> dict:
        try:
            return registry["status"]()
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ParaTranzError as exc:
            raise HTTPException(exc.status or 502, str(exc)) from exc

    @app.put("/api/project/version")
    def update_project_version_api(body: dict) -> dict:
        """读取/更新 ParaTranz 项目设置中的游戏版本（extra.compatible）与项目版本（extra.version）。"""
        body = body or {}
        gv = body.get("game_version") if "game_version" in body else None
        pv = body.get("project_version") if "project_version" in body else None
        dry_raw = body.get("dry_run")
        dry = None if dry_raw is None else as_bool(dry_raw, name="dry_run")
        try:
            return registry["project_version"](
                game_version=gv,
                project_version=pv,
                dry_run=dry,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ParaTranzError as exc:
            raise HTTPException(exc.status or 502, str(exc)) from exc

    @app.get("/api/files")
    def files() -> dict:
        try:
            return registry["files"]()
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ParaTranzError as exc:
            raise HTTPException(exc.status or 502, str(exc)) from exc

    @app.get("/api/tasks")
    def tasks() -> dict:
        try:
            rows = ctx.client.list_tasks(page=1, page_size=50)
        except ParaTranzError as exc:
            return {"tasks": [], "error": str(exc)}
        return {
            "tasks": [
                {
                    "id": t.id,
                    "title": t.title,
                    "status": t.status,
                    "files": [
                        {"name": tf.file_name, "total": tf.total, "translated": tf.translated,
                         "checked": tf.checked, "progress": tf.progress}
                        for tf in t.taskFiles
                    ],
                }
                for t in rows
            ]
        }
