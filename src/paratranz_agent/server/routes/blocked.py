"""被拦译文复核队列路由：查询、编辑、放行写回平台、丢弃。"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Query

from ...client import ParaTranzError
from ...models import Stage
from ...qa import check_names, check_placeholders, is_link_localization_false_positive, name_terms
from ...store import BLOCKED_KINDS, is_guard_natural_omission
from ..deps import Deps
from ..params import as_bool, as_int
from ..settings import join_ref


def _attach_qa(item: dict[str, Any], *, terms: dict[str, dict], names: dict[str, str]) -> dict[str, Any]:
    """实时校验占位符和正文译名，与普通放行保持一致。"""
    orig = item.get("original") or ""
    tr = item.get("translation") or ""
    issues = check_placeholders(orig, tr, terms=terms)
    issues.extend(check_names(orig, tr, names))
    msgs = [i.message for i in issues]
    if not tr.strip():
        msgs.append("译文为空")
    return {
        **item,
        "qa_ok": not msgs,
        "qa_issues": msgs,
        "is_link_false_positive": is_link_localization_false_positive(orig, tr, issues=issues),
        "is_guard_natural_omission": is_guard_natural_omission(
            orig, tr, str(item.get("review_note") or ""), issues=issues
        ),
    }


def register(app: FastAPI, d: Deps) -> None:
    ctx, store = d.ctx, d.store

    def _project_filter() -> int | None:
        pid = store.load().project_id
        return int(pid) if pid else None

    @app.get("/api/blocked")
    def list_blocked(
        status: str = Query("pending"),
        q: str = Query(""),
        kind: str = Query("all"),
        limit: int = Query(100, ge=1, le=500),
        offset: int = Query(0, ge=0),
        include_counts: bool = Query(True),
    ) -> dict[str, Any]:
        st = (status or "pending").strip().lower()
        if st not in ("pending", "approved", "discarded", "all"):
            raise HTTPException(400, "status 只能是 pending / approved / discarded / all")
        kd = (kind or "all").strip().lower()
        if kd not in BLOCKED_KINDS:
            raise HTTPException(400, f"kind 只能是 {' / '.join(BLOCKED_KINDS)}")
        res = ctx.store.blocked_list(
            project=_project_filter(),
            status=st,
            q=q,
            kind=kd,
            limit=limit,
            offset=offset,
            include_counts=bool(include_counts),
        )
        terms = ctx.store.term_all(project=_project_filter())
        names = name_terms(terms)
        res["items"] = [_attach_qa(it, terms=terms, names=names) for it in res.get("items") or []]
        s = store.load()
        got, note = s.resolve_reason("blocked_review")
        res["review_model"] = join_ref(got[0].id, got[1].id) if got else ""
        res["review_model_note"] = note
        return res

    @app.patch("/api/blocked/{row_id}")
    def patch_blocked(row_id: int, body: dict) -> dict[str, Any]:
        if not isinstance(body, dict) or not isinstance(body.get("translation"), str):
            raise HTTPException(400, "translation 必须是字符串")
        updated = ctx.store.blocked_update_translation(
            int(row_id), body["translation"], project=_project_filter()
        )
        if updated is None:
            raise HTTPException(404, "待复核记录不存在")
        terms = ctx.store.term_all(project=_project_filter())
        return {"ok": True, "item": _attach_qa(updated, terms=terms, names=name_terms(terms))}

    @app.post("/api/blocked/approve")
    def approve_blocked(body: dict) -> dict[str, Any]:
        raw_ids = (body or {}).get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise HTTPException(400, "ids 必须是非空数组")
        ids: list[int] = []
        for x in raw_ids[:500]:
            try:
                v = int(x)
            except (TypeError, ValueError) as exc:
                raise HTTPException(400, f"非法 id: {x!r}") from exc
            if v > 0:
                ids.append(v)
        if not ids:
            raise HTTPException(400, "没有有效的记录 id")
        force_pass = as_bool((body or {}).get("force"), name="force")
        raw_stage = (body or {}).get("stage")
        if raw_stage is None:
            stage_val = int(Stage.TRANSLATED)
        else:
            stage_val = as_int(raw_stage, name="stage")
            if stage_val not in (int(Stage.TRANSLATED), int(Stage.DISPUTED), int(Stage.CHECKED), int(Stage.REVIEWED)):
                raise HTTPException(400, f"stage 取值非法：{stage_val}（仅支持 1/2/3/5）")

        proj = _project_filter()
        rows = ctx.store.blocked_get_by_ids(ids, project=proj)
        if not rows:
            raise HTTPException(404, "未找到对应的待复核记录")

        terms = ctx.store.term_all(project=proj) if not force_pass else None
        names = name_terms(terms)
        to_write: list[dict[str, Any]] = []
        skipped_empty: list[int] = []
        skipped_qa: list[dict[str, Any]] = []
        for r in rows:
            orig = r.get("original") or ""
            tr = r.get("translation") or ""
            if not tr.strip():
                skipped_empty.append(int(r["id"]))
                continue
            if not force_pass:
                issues = check_placeholders(orig, tr, terms=terms)
                issues.extend(check_names(orig, tr, names))
                if issues:
                    skipped_qa.append(
                        {
                            "id": int(r["id"]),
                            "string_id": int(r["string_id"]),
                            "reason": "; ".join(i.message for i in issues),
                        }
                    )
                    continue
            to_write.append(
                {
                    "_row_id": int(r["id"]),
                    "_file_id": int(r.get("file_id") or 0),
                    "id": int(r["string_id"]),
                    "original": orig,
                    "translation": tr,
                    "stage": stage_val,
                }
            )

        if not to_write:
            if skipped_qa:
                raise HTTPException(
                    400,
                    f"所选 {len(skipped_qa)} 条译文仍未通过校验（例：{skipped_qa[0]['reason'][:80]}），"
                    "请先修正译文，或确认无误后点「强制放行」",
                )
            raise HTTPException(400, "所选条目译文均为空，无法写回平台（请先补充译文）")

        dry = bool(ctx.settings.dry_run)
        if dry:
            return {
                "ok": True,
                "dry_run": True,
                "would_write": len(to_write),
                "skipped_empty": skipped_empty,
                "skipped_qa": skipped_qa,
            }

        if not ctx.mock and (not ctx.settings.token or not ctx.settings.project_id):
            raise HTTPException(400, "尚未配置 ParaTranz Token 或项目编号")

        payload = [{"id": w["id"], "translation": w["translation"], "stage": w["stage"]} for w in to_write]
        try:
            with ctx.write_lock:
                done = ctx.client.batch_edit_strings(payload)
        except ParaTranzError as exc:
            raise HTTPException(exc.status or 502, str(exc)) from exc

        confirmed_ids = set(int(x) for x in done) if done else set()
        if not confirmed_ids and done.reported >= len(payload):
            confirmed_ids = {int(w["id"]) for w in payload}

        if not confirmed_ids:
            raise HTTPException(502, f"平台未确认写入（报告更新 {done.reported} 条）")

        approved_row_ids = [int(w["_row_id"]) for w in to_write if int(w["id"]) in confirmed_ids]
        ctx.store.blocked_set_status(approved_row_ids, "approved", project=proj)
        try:
            if stage_val != int(Stage.DISPUTED):
                tm_rows = [
                    (w["original"], w["translation"])
                    for w in to_write
                    if int(w["id"]) in confirmed_ids and (w["original"] or "").strip() and (w["translation"] or "").strip()
                ]
                if tm_rows:
                    ctx.store.tm_add_many(tm_rows, project=ctx.client.project_id, origin="manual_blocked")
            for w in to_write:
                if int(w["id"]) in confirmed_ids:
                    ctx.store.ledger_mark(
                        "translate",
                        str(w["id"]),
                        "write" if stage_val != int(Stage.DISPUTED) else "dispute",
                        "blocked_approve_force" if force_pass else "blocked_approve",
                        replace=True,
                        project=ctx.client.project_id,
                        file_id=int(w.get("_file_id") or 0),
                    )
            touched = sorted(
                {int(w.get("_file_id") or 0) for w in to_write if int(w["id"]) in confirmed_ids and int(w.get("_file_id") or 0) > 0}
            )
            if touched and hasattr(ctx.client, "sync_file_progress"):
                ctx.client.sync_file_progress(touched)
        except Exception:  # noqa: BLE001 - 记账或刷新进度失败不影响已落库结果
            pass

        return {
            "ok": len(approved_row_ids) == len(to_write),
            "dry_run": False,
            "approved": len(approved_row_ids),
            "total_selected": len(to_write),
            "skipped_empty": skipped_empty,
            "skipped_qa": skipped_qa,
        }

    @app.post("/api/blocked/discard")
    def discard_blocked(body: dict) -> dict[str, Any]:
        raw_ids = (body or {}).get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise HTTPException(400, "ids 必须是非空数组")
        ids: list[int] = []
        for x in raw_ids[:500]:
            try:
                v = int(x)
            except (TypeError, ValueError) as exc:
                raise HTTPException(400, f"非法 id: {x!r}") from exc
            if v > 0:
                ids.append(v)
        if not ids:
            raise HTTPException(400, "没有有效的记录 id")
        updated = ctx.store.blocked_set_status(ids, "discarded", project=_project_filter())
        return {"ok": True, "discarded": updated}
