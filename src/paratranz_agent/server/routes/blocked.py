"""WebUI adapters for the shared blocked queue operations."""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from httpx import HTTPError

from ...client import BATCH_LIMIT, ParaTranzError
from ...models import Stage
from ...pipelines import blocked_ops
from ..deps import Deps
from ..params import as_bool, as_int
from ..redact import redact_diagnostic
from ..settings import join_ref


def _body_ids(body: dict) -> list[int]:
    raw = body.get("ids")
    if not isinstance(raw, list) or not 1 <= len(raw) <= BATCH_LIMIT:
        raise HTTPException(400, f"ids 必须是包含 1 到 {BATCH_LIMIT} 个记录 ID 的数组")
    return [as_int(value, name="id") for value in raw]


def _approval_status(result: dict) -> int:
    if result["ok"]:
        return 200
    if result["unconfirmed"]:
        upstream = result.get("http_status") or 0
        return upstream if 400 <= upstream < 600 else 502
    if result["conflicts"]:
        if all(c["reason"] == "missing" for c in result["conflicts"]) and not result["total_selected"]:
            return 404
        return 409
    return 400


def register(app: FastAPI, d: Deps) -> None:
    ctx, store = d.ctx, d.store

    def _project(settings) -> int | None:
        return ctx.client.project_id if ctx.mock else (int(settings.project_id) if settings.project_id else None)

    @app.get("/api/blocked")
    def list_blocked(
        status: str = Query("pending"),
        q: str = Query(""),
        kind: str = Query("all"),
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        include_counts: bool = Query(True),
    ) -> dict[str, Any]:
        settings = store.load()
        try:
            result = blocked_ops.list_blocked(ctx.store, project=_project(settings), status=status,
                                              q=q, kind=kind, limit=limit, offset=offset,
                                              include_counts=include_counts)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        got, note = settings.resolve_reason("blocked_review")
        result["review_model"] = join_ref(got[0].id, got[1].id) if got else ""
        result["review_model_note"] = note
        return result

    @app.patch("/api/blocked/{row_id}")
    def patch_blocked(row_id: int, body: dict):
        try:
            result = blocked_ops.edit_blocked(ctx.store, row_id, body.get("translation"),
                                              project=_project(store.load()))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if result["ok"]:
            return result
        status = 404 if result["conflicts"][0]["reason"] == "missing" else 409
        return JSONResponse(result, status_code=status)

    @app.post("/api/blocked/approve")
    def approve_blocked(body: dict):
        ids = _body_ids(body)
        force = as_bool(body.get("force"), name="force")
        stage = body.get("stage")
        stage = Stage.TRANSLATED if stage is None else as_int(stage, name="stage")
        settings = store.load()
        project = _project(settings)
        if project is None or (not ctx.mock and not settings.token):
            raise HTTPException(400, "尚未配置 ParaTranz Token 或项目编号")
        try:
            result = blocked_ops.approve_blocked(ctx.store, ctx.client, ids, project=project,
                                                 force=force, stage=stage, dry_run=bool(settings.dry_run),
                                                 write_lock=ctx.write_lock)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (ParaTranzError, HTTPError) as exc:
            upstream = getattr(exc, "status", 0)
            status = upstream if 400 <= upstream < 600 else 502
            raise HTTPException(status, ctx.redact(str(exc))) from exc
        result = redact_diagnostic(result, ctx.redact)
        status = _approval_status(result)
        if status == 200:
            return result
        if result["conflicts"]:
            result.setdefault("error", f"待复核记录存在冲突，已放行 {result['approved']} 条，请刷新后核对")
        elif result["unconfirmed"]:
            result.setdefault("error", "平台写入未全部确认，请回读词条后再处理")
        elif result["skipped_qa"]:
            result["error"] = "所选译文未通过校验，请先修正或确认后强制放行"
        else:
            result["error"] = "所选条目译文均为空，无法写回平台"
        return JSONResponse(result, status_code=status)

    @app.post("/api/blocked/discard")
    def discard_blocked(body: dict):
        ids = _body_ids(body)
        try:
            result = blocked_ops.discard_blocked(ctx.store, ids, project=_project(store.load()), dry_run=False)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if result["ok"]:
            return result
        result["error"] = "部分记录不存在或已处理，请刷新待复核队列"
        return JSONResponse(result, status_code=409)
