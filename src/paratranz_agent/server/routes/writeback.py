"""回写链路：把已确认译文写回游戏文件（提取的反向）。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Query

from ..deps import Deps
from ..params import as_bool, as_int


def _busy_wb_ids(runner) -> set[str]:
    busy: set[str] = set()
    for j in runner.list_jobs(limit=200):
        if j.get("status") not in ("queued", "running"):
            continue
        args = j.get("args") if isinstance(j.get("args"), dict) else {}
        eid = str(args.get("extraction_id") or "").strip()
        if eid:
            busy.add(eid)
    return busy


def register(app: FastAPI, d: Deps) -> None:
    """把本组路由挂到 app 上。"""
    ctx, runner = (
        d.ctx,
        d.runner,
    )

    @app.post("/api/extractions/{jid}/writeback")
    def start_writeback(jid: str, body: dict) -> dict:
        """把平台上确认过的译文回写到游戏文件（提取的反向链路）。

        写文件是本地动作、但可能要拉几千条译文，所以走 job。
        `dry_run` 也只是「不落盘」，仍需拉一遍平台，同样走 job 才有日志。
        """
        from .. import extraction as _ex

        body = body or {}
        try:
            meta = _ex.get_job(ctx.state_dir, jid)
        except _ex.ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        if not meta.get("game_dir"):
            raise HTTPException(400, "该提取记录没有记录游戏目录，无法回写")

        min_stage = as_int(body.get("min_stage"), name="min_stage", default=3)
        if min_stage not in (1, 3, 5):
            raise HTTPException(400, "译文门槛只能是 1/3/5")
        mode = str(body.get("mode") or "").strip().lower()
        if mode and mode not in ("mirror", "patch"):
            raise HTTPException(400, "回写形式只能是 mirror 或 patch")
        in_place = as_bool(body.get("in_place"), name="in_place")
        dry_run = as_bool(body.get("dry_run", True), name="dry_run")
        from ...writeback.pipeline import normalize_placeholder_mode

        raw_ph = (
            body["check_placeholders"]
            if "check_placeholders" in body and body["check_placeholders"] is not None
            else d.store.load().writeback_placeholder_mode
        )
        try:
            ph_mode = normalize_placeholder_mode(raw_ph)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        syntax_check = as_bool(body.get("syntax_check", True), name="syntax_check")
        special_dir = str(body.get("special_dir") or "").strip()
        if in_place and not dry_run and not as_bool(body.get("accept_risk"), name="accept_risk"):
            # 与提取/导入一致：危险动作的前端弹窗只是提醒，
            # 真正的闸门在后端这个字段上，改 DOM 绕不过去。
            raise HTTPException(400, "原地修改游戏文件需要显式确认风险（accept_risk）")

        ctx.guard()
        job = runner.submit(
            "writeback",
            {
                "extraction_id": jid,
                "min_stage": min_stage,
                "out_dir": str(body.get("out_dir") or ""),
                "mode": mode or "mirror",
                "in_place": in_place,
                "accept_risk": as_bool(body.get("accept_risk"), name="accept_risk"),
                "dry_run": dry_run,
                "platform_file": as_int(body.get("platform_file"), name="platform_file"),
                "special_dir": special_dir,
                "check_placeholders": ph_mode,
                "syntax_check": syntax_check,
            },
        )
        ctx.logs.add(
            "回写提取记录 " + jid + "（门槛 stage≥" + str(min_stage) + "，"
            + ("预览" if dry_run else ("原地写" if in_place else
               ("整包镜像" if (mode or "mirror") == "mirror" else "仅改动文件"))) + "）",
            source="extract",
        )
        return {"ok": True, "job": job.as_dict(), "job_id": job.id}

    @app.get("/api/extractions/{jid}/writeback/last")
    def last_writeback(jid: str) -> dict:
        """最近一次回写的报告。job 结束就落盘，页面刷新后还能看到。"""
        from ..writeback_store import load_last

        rep = load_last(ctx.state_dir, jid)
        if rep is None:
            raise HTTPException(404, "该提取记录还没有回写报告")
        return rep

    @app.get("/api/extractions/{jid}/writeback/analysis")
    def get_writeback_analysis(jid: str) -> dict:
        """读取最近一次回写 Agent 诊断报告。"""
        from ..writeback_store import load_analysis

        data = load_analysis(ctx.state_dir, jid)
        if data is None:
            raise HTTPException(404, "该提取记录还没有回写分析报告")
        return data

    @app.post("/api/extractions/{jid}/writeback/analyze")
    def start_writeback_analyze(jid: str) -> dict:
        """提交回写分析 Agent 任务（纯只读查阅游戏源码与词条文件，定位拦截根因并给出修复方案）。"""
        from ..writeback_store import load_last

        if load_last(ctx.state_dir, jid) is None:
            raise HTTPException(400, "该提取记录尚无回写报告，请先执行一次回写或预览")
        ctx.guard()
        s = d.store.load()
        if s.resolve_for("blocked_review") is None:
            raise HTTPException(400, s.routing_problem("blocked_review"))
        job = runner.submit("writeback_analyze", {"extraction_id": jid})
        ctx.logs.add(f"提交回写诊断分析（{jid}，job {job.id}）", source="writeback")
        return {"ok": True, "job": job.as_dict(), "job_id": job.id}

    @app.post("/api/extractions/{jid}/writeback/apply")
    def apply_writeback_fix(jid: str, body: dict) -> dict:
        """执行回写分析 Agent 给出的修复方案（必须由用户在前端弹窗显式确认 confirm=true）。"""
        from ..writeback_store import load_analysis

        body = body or {}
        confirm = as_bool(body.get("confirm"), name="confirm")
        if not confirm:
            raise HTTPException(400, "执行 Agent 修复方案前必须先弹窗确认（confirm=true）")
        action_id = str(body.get("action_id") or "").strip()
        action = body.get("action") if isinstance(body.get("action"), dict) else None
        if action is None:
            if not action_id:
                raise HTTPException(400, "请指定要执行的修复方案（action_id）")
            saved = load_analysis(ctx.state_dir, jid)
            acts = ((saved or {}).get("analysis") or {}).get("actions") or []
            action = next((a for a in acts if str(a.get("id") or "") == action_id), None)
            if action is None:
                raise HTTPException(404, f"分析报告中找不到修复方案：{action_id}")
        params = action.get("params") if isinstance(action.get("params"), dict) else {}
        accept_risk = as_bool(body.get("accept_risk"), name="accept_risk")
        dry_raw = body.get("dry_run")
        dry_opt = None if dry_raw is None else as_bool(dry_raw, name="dry_run")
        if (
            str(action.get("type") or "") == "rerun_writeback"
            and bool(params.get("in_place"))
            and not bool(params.get("dry_run"))
            and not accept_risk
        ):
            raise HTTPException(400, "原地修改游戏文件必须显式确认高危风险（accept_risk=true）")
        ctx.guard()
        job = runner.submit(
            "writeback_apply",
            {
                "extraction_id": jid,
                "action_id": action_id,
                "action": action,
                "confirm": True,
                "accept_risk": accept_risk,
                "dry_run": dry_opt,
            },
        )
        ctx.logs.add(
            f"用户确认后执行回写修复方案 {action.get('title') or action_id}（job {job.id}）",
            level="warn",
            source="writeback",
        )
        return {"ok": True, "job": job.as_dict(), "job_id": job.id}

    @app.get("/api/writeback/storage")
    def get_writeback_storage() -> dict:
        """查看所有回写本地存储（报告、问题明细、诊断分析、原地备份与孤儿目录）及磁盘占用。"""
        from ..writeback_store import list_writeback_storage

        return {"ok": True, **list_writeback_storage(ctx.state_dir)}

    @app.delete("/api/extractions/{jid}/writeback")
    def delete_writeback_storage_api(
        jid: str,
        scope: str = Query("all", description="清理范围：all 全部 / reports 仅报告 / backups 仅备份"),
    ) -> dict:
        """清理指定提取记录的回写本地存储（报告/分析或原地备份）。"""
        from ..extraction import ExtractionError
        from ..writeback_store import delete_writeback_storage

        if jid in _busy_wb_ids(runner):
            raise HTTPException(409, f"提取记录 {jid} 正有回写或同步任务运行中，请稍后再清理")
        try:
            res = delete_writeback_storage(ctx.state_dir, jid, scope=scope)
        except (ExtractionError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if res["existed"]:
            ctx.logs.add(
                f"清理回写存储：{jid}（范围={res['scope']}，释放 {res['freed_bytes']} B）",
                level="warn",
                source="writeback",
            )
        return {"ok": True, **res}

    @app.delete("/api/extractions/{jid}/writeback/backups/{backup_name}")
    def delete_writeback_backup_api(jid: str, backup_name: str) -> dict:
        """精准删除某条提取记录下的单份原地备份目录。"""
        from ..extraction import ExtractionError
        from ..writeback_store import delete_writeback_backup

        if jid in _busy_wb_ids(runner):
            raise HTTPException(409, f"提取记录 {jid} 正有回写任务运行中，请稍后再删除备份")
        try:
            res = delete_writeback_backup(ctx.state_dir, jid, backup_name)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ExtractionError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        ctx.logs.add(
            f"删除回写原地备份：{jid}/{backup_name}（释放 {res['freed_bytes']} B）",
            level="warn",
            source="writeback",
        )
        return {"ok": True, **res}

    @app.post("/api/writeback/storage/cleanup")
    def cleanup_writeback_storage_api(body: dict) -> dict:
        """批量清理回写存储或一键清理全部孤儿回写存储（对应提取记录已删）。"""
        from ..extraction import ExtractionError
        from ..writeback_store import cleanup_writeback_storage

        body = body or {}
        orphans_only = as_bool(body.get("orphans_only"), name="orphans_only")
        scope = str(body.get("scope") or "all").strip().lower()
        raw_ids = body.get("ids")
        if not orphans_only:
            if not isinstance(raw_ids, list) or not raw_ids:
                raise HTTPException(400, "请指定要清理的记录（ids 必须是非空数组）或启用 orphans_only")
            if len(raw_ids) > 200:
                raise HTTPException(400, "单次最多批量清理 200 项回写存储")
        try:
            res = cleanup_writeback_storage(
                ctx.state_dir,
                ids=(None if orphans_only else [str(x) for x in raw_ids]),
                orphans_only=orphans_only,
                scope=scope,
                skip_ids=_busy_wb_ids(runner),
            )
        except (ExtractionError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if res["cleaned_count"]:
            ctx.logs.add(
                f"清理回写存储 {res['cleaned_count']} 项（范围={res['scope']}，释放 {res['freed_bytes']} B）",
                level="warn",
                source="writeback",
            )
        return {"ok": True, **res}
