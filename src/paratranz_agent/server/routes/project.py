"""平台数据查询与版本维护：项目概览、项目版本号、文件列表、任务列表。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from ...client import ParaTranzError
from ..deps import Deps
from ..params import as_bool


def register(app: FastAPI, d: Deps) -> None:
    """把本组路由挂到 app 上。"""
    ctx, registry, runner = (
        d.ctx,
        d.registry,
        d.runner,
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

    @app.post("/api/files/sync-progress")
    def sync_files_progress_api(body: dict | None = None) -> dict:
        """一键触发平台文件进度重算（修复 API 写词条后平台文件统计滞后的问题）。"""
        body = body or {}
        raw_ids = body.get("file_ids")
        if raw_ids is not None and not isinstance(raw_ids, list):
            raise HTTPException(400, "file_ids 必须是数组")
        try:
            ctx.guard()
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        job = runner.submit("sync_progress", {"file_ids": raw_ids})
        ctx.logs.add(f"提交修复文件进度任务（job {job.id}）", source="project")
        return {"ok": True, "job": job.as_dict(), "job_id": job.id}

    @app.get("/api/tm/stats")
    def tm_stats_api() -> dict:
        """读取本地 FTS5 翻译记忆统计（当前项目总量、高质条数与全库总量）。"""
        pid = int(ctx.settings.project_id or (ctx.client.project_id if ctx.mock else 0))
        stats = ctx.store.tm_stats(project=pid if pid > 0 else None)
        return {
            "ok": True,
            "project_id": pid,
            "total_all": ctx.store.tm_size(),
            **stats,
        }

    @app.post("/api/tm/sync")
    def sync_tm_api(body: dict | None = None) -> dict:
        """从 ParaTranz 平台拉取高质量译文预热本地 FTS5 翻译记忆。"""
        body = body or {}
        args: dict[str, object] = {}
        if "min_stage" in body and body.get("min_stage") is not None:
            try:
                ms = int(body.get("min_stage"))
            except (TypeError, ValueError) as exc:
                raise HTTPException(400, "min_stage 必须是 1 / 3 / 5") from exc
            if ms not in (1, 3, 5):
                raise HTTPException(400, "min_stage 只能是 1（已翻译）、3（已检查）或 5（已审核）")
            args["min_stage"] = ms
        if body.get("files") is not None:
            args["files"] = body.get("files")
        if body.get("max_items") is not None:
            args["max_items"] = body.get("max_items")
        if body.get("placeholder_mode") is not None:
            args["placeholder_mode"] = body.get("placeholder_mode")
        if "dry_run" in body and body.get("dry_run") is not None:
            args["dry_run"] = as_bool(body.get("dry_run"), name="dry_run")
        try:
            ctx.guard()
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        job = runner.submit("sync_tm", args)
        ctx.logs.add(
            f"提交同步高质 TM 任务（job {job.id}，min_stage={args.get('min_stage', 3)}）",
            source="project",
        )
        return {"ok": True, "job": job.as_dict(), "job_id": job.id}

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
