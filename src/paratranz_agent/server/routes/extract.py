"""提取链路：提取器管理、运行、产物校验/导出/导入、目录画像。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Query

from ..deps import Deps
from ..params import LIST_LIMIT, PAGE_LIMIT, as_bool, as_int



def _redact_log(ctx, text: str) -> str:
    """把提取器日志里的已知密钥与密钥形态串抹掉再回给前端。

    已知密钥 = 当前配置里的平台 token / 旧的 llm_key / 所有 provider 的 api_key
    （与日志脱敏用的是同一批，见 `AppContext` 里 LogStore 的构造）。
    """
    from ..redact import redact

    s = ctx.settings
    secrets = [s.token, s.llm_key] + [p.api_key for p in s.providers if p.api_key]
    return redact(text or "", secrets)


def _busy_extraction_ids(runner) -> set[str]:
    """收集当前仍在排队或运行中的任务所占用的 extraction_id，防止边读边删。"""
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
    ctx, store, runner = (
        d.ctx,
        d.store,
        d.runner,
    )

    @app.get("/api/extractors")
    def list_extractors_api() -> dict:
        from ..extraction import list_extractors

        return {"extractors": [m.as_dict() for m in list_extractors(ctx.state_dir)]}

    @app.post("/api/extractors")
    def install_extractor_api(body: dict) -> dict:
        from ..extraction import ExtractionError, install_extractor, list_extractors

        path = str((body or {}).get("path") or "").strip()
        if not path:
            raise HTTPException(400, "填提取器目录路径")
        try:
            meta = install_extractor(ctx.state_dir, path)
        except ExtractionError as exc:
            raise HTTPException(400, str(exc)) from exc
        ctx.logs.add(f"导入提取器：{meta.id}", source="extract")
        return {"ok": True, "extractor": meta.as_dict(),
                "extractors": [m.as_dict() for m in list_extractors(ctx.state_dir)]}

    @app.delete("/api/extractors/{eid}")
    def remove_extractor_api(eid: str) -> dict:
        from ..extraction import ExtractionError, list_extractors, remove_extractor

        try:
            remove_extractor(ctx.state_dir, eid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        ctx.logs.add(f"删除提取器：{eid}", level="warn", source="extract")
        return {"ok": True, "extractors": [m.as_dict() for m in list_extractors(ctx.state_dir)]}

    @app.post("/api/extractors/{eid}/run")
    def run_extractor_api(eid: str, body: dict) -> dict:
        """提交成 job（可能跑几分钟，走队列能看到日志）。"""
        from ..extraction import ExtractionError, get_extractor

        try:
            get_extractor(ctx.state_dir, eid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        body = body or {}
        # 提取器脚本会在本机以当前用户权限执行任意代码，必须显式确认
        if not body.get("accept_risk"):
            raise HTTPException(
                400,
                "执行提取器等于在本机运行任意代码，需要先勾选风险确认（accept_risk=true）",
            )
        game_dir = str(body.get("game_dir") or "").strip()
        if not game_dir:
            raise HTTPException(400, "填游戏目录")
        from ..extraction import ExtractionError, check_game_dir

        try:
            game_dir = str(check_game_dir(game_dir))
        except ExtractionError as exc:
            raise HTTPException(400, str(exc)) from exc
        job = runner.submit(
            "extract",
            # accept_risk 要一起带进 job：工具层还有一道闸（防止改走 /api/jobs 绕过），
            # 路由这里已经确认过了，所以直接透传 True
            {"extractor_id": eid, "game_dir": game_dir,
             "options": body.get("options") or {}, "accept_risk": True},
        )
        ctx.logs.add(
            f"用户确认风险后运行提取器 {eid}（{game_dir}）", level="warn", source="extract"
        )
        return {"ok": True, "job": job.as_dict()}

    @app.post("/api/extractors/generate")
    def generate_extractor_api(body: dict) -> dict:
        """让 Agent 扫描目录并写一个提取器（走 job，能看到进度）。"""
        from ..extraction import ExtractionError, check_game_dir

        body = body or {}
        if not body.get("accept_risk"):
            raise HTTPException(
                400, "生成后会立即试跑（等于执行代码），需要先确认风险（accept_risk=true）"
            )
        game_dir = str(body.get("game_dir") or "").strip()
        if not game_dir:
            raise HTTPException(400, "填游戏目录")
        try:
            game_dir = str(check_game_dir(game_dir))
        except ExtractionError as exc:
            raise HTTPException(400, str(exc)) from exc
        s = store.load()
        if s.resolve_for("extractor") is None:
            raise HTTPException(400, s.routing_problem("extractor"))
        job = runner.submit(
            "extractor_generate",
            {"game_dir": game_dir, "hint": str(body.get("hint") or "")[:500],
             "accept_risk": True},
        )
        ctx.logs.add("Agent 开始生成提取器：" + game_dir, level="warn", source="extract")
        return {"ok": True, "job": job.as_dict()}

    @app.post("/api/extractors/{eid}/improve")
    def improve_extractor_api(eid: str, body: dict) -> dict:
        """让 Agent 在现有提取器上继续改进。"""
        from ..extraction import ExtractionError, check_game_dir, get_extractor

        body = body or {}
        if not body.get("accept_risk"):
            raise HTTPException(
                400, "改进后会立即试跑（等于执行代码），需要先确认风险（accept_risk=true）"
            )
        try:
            get_extractor(ctx.state_dir, eid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        game_dir = str(body.get("game_dir") or "").strip()
        if not game_dir:
            raise HTTPException(400, "填游戏目录（Agent 需要看文件才能改进）")
        try:
            game_dir = str(check_game_dir(game_dir))
        except ExtractionError as exc:
            raise HTTPException(400, str(exc)) from exc
        _s = store.load()
        if _s.resolve_for("extractor") is None:
            raise HTTPException(400, _s.routing_problem("extractor"))
        job = runner.submit(
            "extractor_improve",
            {"extractor_id": eid, "game_dir": game_dir,
             "feedback": str(body.get("feedback") or "")[:1000], "accept_risk": True},
        )
        ctx.logs.add("Agent 开始改进提取器：" + eid, level="warn", source="extract")
        return {"ok": True, "job": job.as_dict()}

    @app.get("/api/extractions")
    def list_extractions(limit: int = LIST_LIMIT) -> dict:
        from ..extraction import list_jobs

        return {"rows": list_jobs(ctx.state_dir, limit=limit)}

    @app.delete("/api/extractions/{jid}")
    def delete_extraction_api(
        jid: str,
        with_writeback: bool = Query(True, description="是否同时删除关联的回写报告与本地备份"),
    ) -> dict:
        """删除单条提取记录（可选联动清理关联回写存储）。"""
        from ..extraction import ExtractionError, delete_job

        if jid in _busy_extraction_ids(runner):
            raise HTTPException(409, f"提取记录 {jid} 正被运行中的后台任务使用，请等任务结束后再删除")
        try:
            res = delete_job(ctx.state_dir, jid, with_writeback=with_writeback)
        except ExtractionError as exc:
            status = 404 if "不存在" in str(exc) else 400
            raise HTTPException(status, str(exc)) from exc
        ctx.logs.add(
            f"删除提取记录：{jid}（释放 {res['freed_bytes']} B"
            + ("，含关联回写存储" if res["writeback_deleted"] else "")
            + "）",
            level="warn",
            source="extract",
        )
        return {"ok": True, **res}

    @app.post("/api/extractions/batch-delete")
    def batch_delete_extractions_api(body: dict) -> dict:
        """批量删除提取记录，或一键清理全部失败的旧提取记录。"""
        from ..extraction import ExtractionError, delete_jobs

        body = body or {}
        failed_only = as_bool(body.get("failed_only"), name="failed_only")
        with_wb = as_bool(body.get("with_writeback", True), name="with_writeback", default=True)
        raw_ids = body.get("ids")
        if not failed_only:
            if not isinstance(raw_ids, list) or not raw_ids:
                raise HTTPException(400, "请选择要删除的提取记录（ids 必须是非空数组）")
            if len(raw_ids) > 200:
                raise HTTPException(400, "单次最多批量删除 200 条提取记录")
        try:
            res = delete_jobs(
                ctx.state_dir,
                job_ids=(None if failed_only else [str(x) for x in raw_ids]),
                failed_only=failed_only,
                with_writeback=with_wb,
                skip_ids=_busy_extraction_ids(runner),
            )
        except ExtractionError as exc:
            raise HTTPException(400, str(exc)) from exc
        if res["deleted_count"]:
            ctx.logs.add(
                f"批量删除提取记录 {res['deleted_count']} 条（释放 {res['freed_bytes']} B"
                + (f"，跳过运行中 {len(res['skipped_busy'])} 条" if res["skipped_busy"] else "")
                + "）",
                level="warn",
                source="extract",
            )
        return {"ok": True, **res}

    @app.get("/api/extractions/{jid}")
    def get_extraction(jid: str, limit: int = PAGE_LIMIT,
                       offset: int = Query(0, ge=0, description="跳过条数")) -> dict:
        from ..extraction import ExtractionError, get_job, job_log, load_entries

        try:
            meta = get_job(ctx.state_dir, jid)
            # 只读这一页：原先全量解析 entries.jsonl 再切片，
            # 9087 条的记录约 2 MB，每翻一页就白解析一遍
            entries = load_entries(ctx.state_dir, jid, offset=offset, limit=limit)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {
            "meta": meta,
            "entries": entries,
            # 总条数取自 meta（提取完成时就写好了）。取不到就返回 None ——
            # 以前退化成 `len(entries)`（当前页长度），页脚于是写「共 100 条」，
            # 而实际还有几千条没显示。0 和「不知道」必须能区分。
            "total": int(meta["entries"]) if meta.get("entries") is not None else None,
            # 日志来自提取器子进程的 stdout，是本工具唯一「不经过 LogStore」的
            # 文本通道。子进程环境变量里已经剔掉凭据（见 extraction/runner.py），
            # 这里再过一遍脱敏，挡的是「提取器自己读文件读到了密钥」那种情况。
            "log": _redact_log(ctx, job_log(ctx.state_dir, jid)),
        }

    @app.post("/api/extractions/{jid}/validate")
    def validate_extraction(jid: str) -> dict:
        from ..extraction import ExtractionError, load_entries, normalize, validate

        try:
            entries = load_entries(ctx.state_dir, jid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        # 先校验**原始**数据：normalize 会去重，先归并就再也发现不了 dup_key
        report = validate(entries)
        merged, merge_stats = normalize(entries)
        report["merge"] = merge_stats
        report["stats"]["after_merge"] = len(merged)
        return report

    @app.post("/api/extractions/{jid}/export")
    def export_extraction(jid: str) -> dict:
        """导出 ParaTranz items（可直接给 update_file_translation）。"""
        from ..extraction import (
            ExtractionError,
            export_paratranz,
            load_entries,
            normalize,
        )

        try:
            entries = load_entries(ctx.state_dir, jid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        merged, stats = normalize(entries)
        items = export_paratranz(merged)
        return {"items": items, "count": len(items), "merge": stats}

    @app.post("/api/extractions/{jid}/import")
    def import_extraction(jid: str, body: dict) -> dict:
        """导入提取结果到平台文件。

        两条路，职责分明：
        - **预览**（`dry_run`）就地算一遍：校验报告 + 按平台现状算新增/跳过 + 前 20 条样例；
        - **正式导入**只校验参数并提交 job —— 取材/校验/写入全部由工具
          `extraction_import` 做一次。原先这里也跑了 load→validate→normalize→export，
          于是同一次导入把 entries.jsonl 解析两遍、校验两遍，纯属重复。
        """
        from ..extraction import (
            ExtractionError,
            export_paratranz,
            load_entries,
            normalize,
            validate,
        )

        body = body or {}
        file_id = body.get("file_id")
        if not file_id:
            raise HTTPException(400, "选择目标文件")
        file_id_int = as_int(file_id, name="file_id")
        filename = str(body.get("filename") or "extract.json")

        if not body.get("dry_run"):
            ctx.guard()
            job = runner.submit(
                "extraction_import",
                {"extraction_id": jid, "file_id": file_id_int,
                 "force": bool(body.get("force"))},
            )
            ctx.logs.add(
                "导入 " + jid + " 到文件 " + str(file_id) + "（job " + job.id + "）",
                source="extract",
            )
            return {"ok": True, "job": job.as_dict(), "filename": filename}

        try:
            entries = load_entries(ctx.state_dir, jid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        # 先校验**原始**数据：normalize 会去重，先归并就再也发现不了 dup_key
        report = validate(entries)
        if report["errors"] and not body.get("force"):
            raise HTTPException(
                400,
                "校验有 " + str(report["stats"]["error_count"]) + " 个错误，先修或勾选强制导入",
            )
        merged, _ = normalize(entries)
        items = export_paratranz(merged)

        try:
            existing = ctx.client.existing_keys(file_id_int)
        except Exception as exc:  # noqa: BLE001 - 平台不可达要明确报错
            # 以前这里是 `existing, to_create = set(), items`，平台一挂就显示
            # 「将发送全部 N 条」——把失败伪装成成功预览。宁可报错。
            raise HTTPException(
                502, "读取平台现有词条失败，无法给出准确预览：" + str(exc)
            ) from exc
        to_create = [it for it in items if it["key"] not in existing]
        return {
            "ok": True,
            "dry_run": True,
            "count": len(to_create),
            "already": len(items) - len(to_create),
            "sample": to_create[:20],
            "report": report,
            "filename": filename,
            "file_id": file_id_int,
        }

    @app.post("/api/extractions/{jid}/export-mirror")
    def export_mirror_extraction(jid: str, body: dict) -> dict:
        """按原游戏目录结构 1:1 镜像导出为本地 ParaTranz 5 字段 JSON 文件树。"""
        from ..extraction import (
            ExtractionError,
            export_mirrored_dir,
            get_job,
            load_entries,
            normalize,
        )

        body = body or {}
        out_dir = str(body.get("out_dir") or "").strip()
        if not out_dir:
            raise HTTPException(400, "填导出目录路径（out_dir）")
        dry_run = as_bool(body.get("dry_run"), name="dry_run")
        clean = as_bool(body.get("clean"), name="clean")
        try:
            meta = get_job(ctx.state_dir, jid)
            entries = load_entries(ctx.state_dir, jid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        merged, merge_stats = normalize(entries)
        try:
            res = export_mirrored_dir(
                merged,
                out_dir,
                game_dir=meta.get("game_dir") or None,
                clean=clean,
                dry_run=dry_run,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not dry_run:
            ctx.logs.add(
                f"1:1 镜像导出 {jid}：{res['file_count']} 个文件（{res['total_entries']} 条）→ {res['out_dir']}",
                source="extract",
            )
        return {"ok": True, **res, "merge": merge_stats}

    @app.post("/api/extractions/{jid}/upload")
    def upload_extraction(jid: str, body: dict) -> dict:
        """把提取结果上传成平台**新文件**（`POST /files`）。

        支持两种布局：
        - `layout="single"`（默认）：打包成单个 `{key: original}` JSON；
        - `layout="mirror"`：按原游戏目录 1:1 镜像拆成 `<rel.parent>/<rel.name>.json`，
          以 ParaTranz 标准 5 字段 JSON 数组上传（保留 `context`，项目 15382 已实测验证）。
        """
        from pathlib import Path

        from ..extraction import (
            ExtractionError,
            export_paratranz_array,
            export_upload_json,
            group_entries_by_file,
            load_entries,
            normalize,
        )

        body = body or {}
        layout = str(body.get("layout") or "single").strip().lower()
        if layout not in ("single", "mirror"):
            raise HTTPException(400, "上传布局只能是 single 或 mirror")
        filename = str(body.get("filename") or "").strip() or "extract.json"
        if layout == "single" and not filename.lower().endswith(".json"):
            raise HTTPException(400, "上传文件名必须以 .json 结尾（平台按扩展名选解析器）")
        target_path = str(body.get("path") or "").strip()
        clean_prefix = target_path.replace("\\", "/").strip("/")
        if clean_prefix and (":" in clean_prefix or ".." in clean_prefix.split("/")):
            raise HTTPException(400, "目标目录前缀非法（不允许含 .. 或冒号）")

        if not body.get("dry_run"):
            ctx.guard()
            job = runner.submit(
                "extraction_upload",
                {
                    "extraction_id": jid,
                    "layout": layout,
                    "filename": filename,
                    "path": target_path,
                    "force": as_bool(body.get("force"), name="force"),
                },
            )
            label = "1:1 镜像批量上传" if layout == "mirror" else f"上传新文件 {filename}"
            ctx.logs.add(
                f"{label}（提取记录 {jid}，job {job.id}）",
                source="extract",
            )
            return {"ok": True, "job": job.as_dict(), "filename": filename, "layout": layout}

        try:
            entries = load_entries(ctx.state_dir, jid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        merged, merge_stats = normalize(entries)

        if layout == "mirror":
            buckets, ungrouped = group_entries_by_file(merged)
            base_prefix = target_path.replace("\\", "/").strip("/")
            files_preview: list[dict] = []
            total_bytes = 0
            first_preview: list[str] = []
            for rel, rows in buckets.items():
                if not rows:
                    continue
                p_obj = Path(rel)
                rel_dir = "" if p_obj.parent.as_posix() in ("", ".") else p_obj.parent.as_posix()
                tdir = "/".join(seg for seg in (base_prefix, rel_dir) if seg)
                fname = f"{p_obj.name}.json"
                full_name = f"{tdir}/{fname}" if tdir else fname
                blob = export_paratranz_array(rows)
                total_bytes += len(blob)
                if not first_preview:
                    first_preview = blob.decode("utf-8", errors="replace").splitlines()[:40]
                files_preview.append({
                    "source": rel,
                    "path": tdir,
                    "filename": fname,
                    "full_name": full_name,
                    "count": len(rows),
                    "bytes": len(blob),
                })
            return {
                "ok": True,
                "dry_run": True,
                "layout": "mirror",
                "path": target_path,
                "file_count": len(files_preview),
                "count": sum(x["count"] for x in files_preview),
                "bytes": total_bytes,
                "skipped_ungrouped": len(ungrouped),
                "files": files_preview[:100],
                "merge": merge_stats,
                "preview": first_preview,
                "note": (
                    "将按原游戏目录 1:1 镜像上传为标准 5 字段 ParaTranz JSON 数组（保留 context，"
                    "2026-12-10 已在真实测试项目 15382 实测通过）。已存在的同名文件会自动跳过。"
                ),
                "note_en": (
                    "Uploads 1:1 mirrored ParaTranz 5-field JSON arrays preserving context "
                    "(verified on real project 15382 on 2026-12-10). Existing files on the "
                    "platform with the same path are skipped automatically."
                ),
            }

        content = export_upload_json(merged)
        preview = content.decode("utf-8", errors="replace").splitlines()[:40]
        return {
            "ok": True,
            "dry_run": True,
            "layout": "single",
            "filename": filename,
            "path": target_path,
            "count": len(merged),
            "bytes": len(content),
            "merge": merge_stats,
            "preview": preview,
            "note": "上传前请先看一遍预览。实测把 {key: original} 的 JSON 传进 "
                    "twee 项目也能正确建出词条（2026-10-24，项目 15382），"
                    "但不同项目格式的解析行为没有逐一验证；上传会真的改平台数据，"
                    "确认内容无误再传。",
            "note_en": "Check the preview first. Uploading a {key: original} JSON into a "
                       "twee project did create the strings correctly (2026-10-24, project "
                       "15382), but parsing has not been verified for every project format; "
                       "an upload really changes platform data, so confirm the content first.",
        }

    @app.get("/api/extractions/{jid}/sync-hint")
    def sync_hint_api(jid: str) -> dict:
        """只读探测提取记录在平台上的推荐镜像目录前缀（子目录提取防误判旧文件移除）。"""
        from ...client import ParaTranzError
        from ..extraction import ExtractionError, detect_sync_prefix_hint

        try:
            ctx.guard()
            return detect_sync_prefix_hint(ctx.client, ctx.state_dir, jid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ParaTranzError as exc:
            raise HTTPException(exc.status or 502, str(exc)) from exc

    @app.post("/api/extractions/{jid}/sync")
    def sync_extraction_api(jid: str, body: dict) -> dict:
        """游戏版本更新同步（增/减量文件与词条对齐 + 跨 Key 译文迁移 + 可选更新项目版本号）。

        - `dry_run=True`：就地只读计算差异与迁移计划并直接返回；
        - `dry_run=False`：校验权限与风险确认后提交后台 `extraction_sync` 任务，
          不重复计算。
        """
        from ...client import ParaTranzError
        from ..extraction import ExtractionError, get_job, plan_version_sync, validate_sync_options

        body = body or {}
        mode = str(body.get("mode") or "incremental").strip().lower()
        layout = str(body.get("layout") or "mirror").strip().lower()
        target_path = str(body.get("path") or "").strip()
        scope_dir = str(body.get("scope_dir") or "").strip()
        include_subdirs = as_bool(body.get("include_subdirs", True), name="include_subdirs", default=True)
        only_files = body.get("only_files")
        raw_fid = body.get("file_id")
        file_id_int = as_int(raw_fid, name="file_id") if raw_fid not in (None, "", 0, "0") else None
        migrate = str(body.get("migrate_translations") or "cross_file").strip().lower()
        mig_stage = str(body.get("migrated_stage") or "preserve").strip().lower()
        orig_policy = str(body.get("original_change_policy") or "keep_disputed").strip().lower()
        del_removed = as_bool(body.get("delete_removed_files"), name="delete_removed_files")
        force = as_bool(body.get("force"), name="force")
        use_cache = as_bool(body.get("use_cache", True), name="use_cache", default=True)
        accept_risk = as_bool(body.get("accept_risk"), name="accept_risk")
        dry_run = as_bool(body.get("dry_run"), name="dry_run")
        gv = body.get("game_version")
        pv = body.get("project_version")

        # 无论预览还是提交，先做统一入参与记录存在性校验，避免非法请求回 200 才在后台失败
        try:
            opts = validate_sync_options(
                mode=mode,
                layout=layout,
                path=target_path,
                scope_dir=scope_dir,
                include_subdirs=include_subdirs,
                only_files=only_files,
                file_id=file_id_int,
                migrate_translations=migrate,
                migrated_stage=mig_stage,
                original_change_policy=orig_policy,
                game_version=gv,
                project_version=pv,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

        try:
            get_job(ctx.state_dir, jid)
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc

        if not dry_run:
            ctx.guard()
            effective_dry = ctx.settings.dry_run
            if not effective_dry and (opts["mode"] == "sync" or del_removed) and not accept_risk:
                raise HTTPException(
                    400,
                    "全量减量同步（mode=sync）或删除平台移除文件会不可逆删除平台词条/文件，"
                    "请先确认风险（accept_risk=true）",
                )
            job = runner.submit(
                "extraction_sync",
                {
                    "extraction_id": jid,
                    "mode": opts["mode"],
                    "layout": opts["layout"],
                    "path": opts["path_prefix"],
                    "scope_dir": opts["scope_dir"],
                    "include_subdirs": opts["include_subdirs"],
                    "only_files": opts["only_files"],
                    "file_id": opts["file_id"],
                    "migrate_translations": opts["migrate_translations"],
                    "migrated_stage": opts["migrated_stage"],
                    "original_change_policy": opts["original_change_policy"],
                    "delete_removed_files": del_removed,
                    "game_version": opts["game_version"],
                    "project_version": opts["project_version"],
                    "force": force,
                    "use_cache": use_cache,
                    "accept_risk": accept_risk,
                    "dry_run": None,
                },
            )
            ctx.logs.add(
                f"提交版本更新同步（{opts['mode']}/{opts['layout']}，提取记录 {jid}，job {job.id}）",
                level="warn" if (opts["mode"] == "sync" or del_removed) else "info",
                source="extract",
            )
            return {"ok": True, "job": job.as_dict(), "mode": opts["mode"], "layout": opts["layout"]}

        try:
            ctx.guard()
            plan = plan_version_sync(
                ctx.client,
                ctx.state_dir,
                jid,
                mode=mode,
                layout=layout,
                path=target_path,
                scope_dir=opts["scope_dir"],
                include_subdirs=opts["include_subdirs"],
                only_files=opts["only_files"],
                file_id=file_id_int,
                migrate_translations=migrate,
                migrated_stage=mig_stage,
                original_change_policy=orig_policy,
                delete_removed_files=del_removed,
                force=force,
                use_cache=use_cache,
            )
        except ExtractionError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ParaTranzError as exc:
            raise HTTPException(exc.status or 502, f"读取平台现状失败，无法给出准确同步预览：{exc}") from exc
        out = plan.as_preview()
        out["planned_version_update"] = {
            "game_version": str(gv).strip() if isinstance(gv, str) and gv.strip() else None,
            "project_version": str(pv).strip() if isinstance(pv, str) and pv.strip() else None,
        }
        return out

    @app.post("/api/extract/analyze")
    def analyze_dir(body: dict) -> dict:
        from ..extraction import ExtractionError, analyze_game_dir

        path = str((body or {}).get("game_dir") or "").strip()
        if not path:
            raise HTTPException(400, "填游戏目录")
        try:
            return analyze_game_dir(path)
        except ExtractionError as exc:
            raise HTTPException(400, str(exc)) from exc
