"""本地提取命令。复用提取器、记录和校验，不初始化平台或模型。"""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer
import yaml

from .cli_context import Ctx
from .risk import require_risk_ack
from .server import extraction, writeback_store
from .server.extraction import paths as extraction_paths
from .server.extraction import records as extraction_records


def _output(data: dict, as_json: bool, message: str) -> None:
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False), color=False)
    else:
        typer.echo(message, err=not data["ok"])


@contextmanager
def _local_ctx(config: str | None, as_json: bool):
    try:
        ctx = Ctx(config)
    except (ValueError, OSError, yaml.YAMLError) as exc:
        # YAML 与 Pydantic 的错误可能包含配置原文。
        msg = "配置不存在或格式错误，请检查 --config 和环境变量，首次使用可先运行 ptz init"
        _output({"ok": False, "error": msg}, as_json, msg)
        raise typer.Exit(2) from exc
    try:
        yield ctx
    except (extraction.ExtractionError, OSError, ValueError) as exc:
        msg = ctx.redact(str(exc))
        _output({"ok": False, "error": msg}, as_json, msg)
        raise typer.Exit(2) from exc
    finally:
        ctx.close()


@contextmanager
def _local(config: str | None, as_json: bool):
    with _local_ctx(config, as_json) as ctx:
        yield ctx.cfg.state_location.resolve()


def extractors(
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """列出当前项目可用的提取器及参数，不执行脚本。"""
    with _local(config, as_json) as state:
        items = [m.as_dict() for m in extraction.list_extractors(state)]
        _output({"ok": True, "extractors": items}, as_json,
                "\n".join(f"{m['id']}  {m['name']}  {m['path']}" for m in items))


def extractions(
    limit: int = typer.Option(50, "--limit", min=1, max=500, help="最多返回多少条最近记录"),
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """列出最近的提取记录（只读本地状态，不访问平台或模型）。"""
    with _local(config, as_json) as state:
        rows = extraction.list_jobs(state, limit=limit)
        message = "\n".join(
            f"{row.get('job_id', '')}  {row.get('extractor_id', '')}  "
            f"{row.get('status', '')}  {row.get('entries', 0)} 条  {row.get('storage_bytes', 0)} B"
            for row in rows
        ) or "（暂无提取记录）"
        _output({"ok": True, "extractions": rows}, as_json, message)


def _require_job(state: Path, extraction_id: str) -> dict:
    jid = extraction.check_id(extraction_id, "提取记录 id")
    job_dir = extraction_paths.resolve_state_child(state, extraction.JOB_DIR, jid, what="提取记录目录")
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file() or extraction_paths.is_reparse_or_link(meta_path):
        raise extraction.ExtractionError(f"提取记录不存在：{jid}")
    return extraction.get_job(state, jid)


def _report_summary(last: dict | None, redactor) -> dict | None:
    if not isinstance(last, dict):
        return None
    report = last.get("report")
    if not isinstance(report, dict):
        report = {}
    summary: dict = {}
    for key, value in report.items():
        if isinstance(value, str):
            summary[key] = redactor(value)
        elif isinstance(value, (int, float, bool)) or value is None:
            summary[key] = value
    if isinstance(report.get("errors"), list):
        summary["errors"] = [redactor(str(item)) for item in report["errors"][:10]]
        summary["errors_total"] = len(report["errors"])
    for key, out_key in (("details", "details_total"), ("issues_full", "issues_total")):
        if isinstance(report.get(key), list):
            summary.setdefault(out_key, len(report[key]))
    return {"saved_at": last.get("saved_at"), "report": summary}


def _writeback_storage_item(state: Path, extraction_id: str, snapshot: dict | None = None) -> dict | None:
    snap = snapshot if snapshot is not None else writeback_store.list_writeback_storage(state)
    target = writeback_store._safe(extraction_id)
    for item in snap.get("items", []):
        if item.get("extraction_id") == target:
            return item
    return None


def extraction_show(
    extraction_id: str = typer.Argument(..., help="提取记录 ID"),
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """只读查看提取记录元数据及关联回写存储、最近报告摘要。"""
    with _local_ctx(config, as_json) as ctx:
        state = ctx.cfg.state_location.resolve()
        jid = extraction.check_id(extraction_id, "提取记录 id")
        meta = _require_job(state, jid)
        storage = _writeback_storage_item(state, jid)
        last = _report_summary(writeback_store.load_last(state, jid), ctx.redact)
        data = {
            "ok": True,
            "extraction_id": jid,
            "meta": meta,
            "writeback_storage": storage,
            "last_report": last,
        }
        lines = [
            f"提取记录 {jid}",
            (
                f"提取器 {meta.get('extractor_id', '')}  状态 {meta.get('status', '')}  "
                f"词条 {meta.get('entries', 0)}"
            ),
            f"游戏目录 {meta.get('game_dir', '') or '—'}",
        ]
        if storage:
            lines.append(
                f"回写存储 {storage['total_bytes']} B（备份 {storage['backup_count']} 个，"
                f"报告 {storage['has_report']}）"
            )
        else:
            lines.append("回写存储 无")
        if last:
            rep = last["report"]
            lines.append(
                f"最近报告 saved_at={last.get('saved_at')} mode={rep.get('mode', '')} "
                f"written={rep.get('written', 0)} dry_run={rep.get('dry_run')}"
            )
        else:
            lines.append("最近报告 无")
        _output(data, as_json, "\n".join(lines))


def _normalize_clean_ids(raw_ids: list[str], what: str, max_count: int | None = None) -> list[str]:
    if max_count is not None and len(raw_ids) > max_count:
        raise ValueError(f"单次最多批量清理 {max_count} 条{what}")
    out: list[str] = []
    for raw in raw_ids:
        jid = extraction.check_id(str(raw), what)
        if jid not in out:
            out.append(jid)
    return out


def _preview_extraction_delete(
    state: Path,
    targets: list[str],
    with_writeback: bool,
    redactor,
) -> dict:
    extraction_paths.resolve_state_child(state, extraction.JOB_DIR, what="提取记录根目录")
    if with_writeback:
        extraction_paths.resolve_state_child(state, "writeback", what="回写根目录")
    to_delete: list[dict] = []
    not_found: list[str] = []
    errors: list[dict] = []
    freed_total = 0
    wb_total = 0
    for jid in targets:
        try:
            target = extraction_paths.resolve_state_child(state, extraction.JOB_DIR, jid, what="提取记录目录")
            if not target.exists():
                not_found.append(jid)
                continue
            if not target.is_dir():
                not_found.append(jid)
                continue
            extraction_paths.assert_no_reparse_inside(target, what="提取记录目录")
        except extraction.ExtractionError as exc:
            errors.append({"job_id": jid, "error": redactor(str(exc))})
            continue
        ext_bytes = extraction_records._dir_size_bytes(target)
        wb_bytes = 0
        if with_writeback:
            try:
                wb_dir = extraction_paths.resolve_state_child(
                    state, "writeback", writeback_store._safe(jid), what="回写目录"
                )
                if wb_dir.exists():
                    extraction_paths.assert_no_reparse_inside(wb_dir, what="回写目录")
            except extraction.ExtractionError as exc:
                errors.append({"job_id": jid, "error": redactor(str(exc))})
                continue
            wb_bytes = extraction_records._dir_size_bytes(wb_dir)
        freed = ext_bytes + wb_bytes
        to_delete.append({
            "job_id": jid,
            "extraction_bytes": ext_bytes,
            "writeback_bytes": wb_bytes,
            "freed_bytes": freed,
        })
        freed_total += freed
        wb_total += wb_bytes
    return {
        "to_delete": to_delete,
        "not_found": not_found,
        "errors": errors,
        "freed_bytes": freed_total,
        "writeback_freed_bytes": wb_total,
    }


def extractions_clean(
    ids: Annotated[list[str] | None, typer.Option("--id", help="提取记录 ID，可重复")] = None,
    failed_only: bool = typer.Option(False, "--failed-only", help="清理全部未成功完成的提取记录"),
    with_writeback: bool = typer.Option(
        True, "--with-writeback/--no-with-writeback", help="联动清理关联回写存储（默认联动）"
    ),
    dry_run: bool = typer.Option(True, "--dry-run/--yes", help="默认只预览，--yes 执行删除"),
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """清理本地提取记录（默认仅预览待删列表与预计释放空间）。"""
    with _local_ctx(config, as_json) as ctx:
        state = ctx.cfg.state_location.resolve()
        raw_ids = list(ids or [])
        if failed_only and raw_ids:
            raise ValueError("--failed-only 与 --id 不能同时使用")
        if not failed_only and not raw_ids:
            raise ValueError("请用 --id 指定提取记录，或使用 --failed-only")
        if raw_ids and len(raw_ids) > 200:
            raise ValueError("单次最多批量清理 200 条提取记录")
        job_ids = _normalize_clean_ids(raw_ids, "提取记录 id") if raw_ids else []
        if dry_run:
            extra_errors: list[dict] = []
            if failed_only:
                targets, scan_errors = extraction_records.scan_failed_job_dirs(state)
                extra_errors.extend(
                    {"job_id": str(e["job_id"]), "error": ctx.redact(str(e["error"]))}
                    for e in scan_errors
                )
            else:
                targets = job_ids
            preview = _preview_extraction_delete(state, targets, with_writeback, ctx.redact)
            errors = extra_errors + preview["errors"]
            data = {
                "ok": not errors,
                "dry_run": True,
                "failed_only": failed_only,
                "with_writeback": with_writeback,
                "to_delete": preview["to_delete"],
                "to_delete_count": len(preview["to_delete"]),
                "not_found": preview["not_found"],
                "errors": errors,
                "freed_bytes": preview["freed_bytes"],
                "writeback_freed_bytes": preview["writeback_freed_bytes"],
            }
            lines = [
                f"将删除 {data['to_delete_count']} 条提取记录，预计释放 {data['freed_bytes']} B"
                if data["to_delete_count"]
                else "没有匹配的提取记录"
            ]
            for row in data["to_delete"]:
                lines.append(
                    f"  {row['job_id']}  提取 {row['extraction_bytes']} B  "
                    f"回写 {row['writeback_bytes']} B"
                )
            if data["not_found"]:
                lines.append("不存在：" + ", ".join(data["not_found"]))
            for err in data["errors"]:
                lines.append(f"{err['job_id']}  {err['error']}")
            if data["ok"]:
                lines.append("预览模式：加 --yes 执行删除")
            _output(data, as_json, "\n".join(lines))
            if not data["ok"]:
                raise typer.Exit(1)
            return
        res = extraction.delete_jobs(
            state,
            job_ids=(None if failed_only else job_ids),
            failed_only=failed_only,
            with_writeback=with_writeback,
        )
        if res.get("errors"):
            res["errors"] = [
                {"job_id": str(err.get("job_id", "")), "error": ctx.redact(str(err.get("error", "")))}
                for err in res["errors"]
            ]
        data = {
            "ok": not res.get("errors"),
            "dry_run": False,
            "failed_only": failed_only,
            "with_writeback": with_writeback,
            **res,
        }
        lines = [f"已删除 {data['deleted_count']} 条提取记录，释放 {data['freed_bytes']} B"]
        if data["not_found"]:
            lines.append("不存在：" + ", ".join(data["not_found"]))
        for err in data["errors"]:
            lines.append(f"{err['job_id']}  {err['error']}")
        _output(data, as_json, "\n".join(lines))
        if not data["ok"]:
            raise typer.Exit(1)


def _check_wb_scope(scope: str) -> str:
    sc = (scope or "all").strip().lower()
    if sc not in writeback_store.VALID_WB_CLEAN_SCOPES:
        raise ValueError(f"非法的清理范围：{scope!r}（可选 all / reports / backups）")
    return sc


def _wb_clean_entry(extraction_id: str, item: dict, scope: str) -> dict:
    report_count = (
        int(item["report_file_count"])
        if "report_file_count" in item
        else sum(1 for key in ("has_report", "has_issues", "has_analysis") if item.get(key))
    )
    if scope == "reports":
        freed = int(item.get("report_bytes") or 0)
        removed_reports = report_count
        removed_backups = 0
    elif scope == "backups":
        freed = int(item.get("backup_bytes") or 0)
        removed_reports = 0
        removed_backups = int(item.get("backup_count") or 0)
    else:
        freed = int(item.get("total_bytes") or 0)
        removed_reports = report_count
        removed_backups = int(item.get("backup_count") or 0)
    return {
        "extraction_id": extraction_id,
        "extraction_exists": bool(item.get("extraction_exists")),
        "freed_bytes": freed,
        "removed_reports": removed_reports,
        "removed_backups": removed_backups,
    }


def _preview_writeback_clean(state: Path, ids: list[str], orphans: bool, scope: str) -> dict:
    wb_root = extraction_paths.resolve_state_child(state, "writeback", what="回写根目录")
    ext_root = (
        extraction_paths.resolve_state_child(state, extraction.JOB_DIR, what="提取记录根目录")
        if orphans
        else None
    )
    if orphans and wb_root.is_dir():
        for entry in wb_root.iterdir():
            if extraction_paths.is_reparse_or_link(entry):
                raise ValueError(f"拒绝清理含符号链接或目录联接的回写目录：{entry.name}")
            if ext_root is not None and extraction_paths.is_reparse_or_link(ext_root / entry.name):
                raise ValueError(f"拒绝在提取目录为符号链接或目录联接时按孤儿清理回写目录：{entry.name}")
    snapshot = writeback_store.list_writeback_storage(state)
    by_id = {item["extraction_id"]: item for item in snapshot.get("items", [])}
    targets: list[tuple[str, dict]] = []
    not_found: list[str] = []
    if orphans:
        for item in snapshot.get("items", []):
            if not item.get("extraction_exists"):
                eid = str(item["extraction_id"])
                entry_dir = extraction_paths.resolve_state_child(state, "writeback", eid, what="回写目录")
                writeback_store.assert_writeback_entry_safe(entry_dir, scope)
                targets.append((eid, item))
    else:
        for eid in ids:
            safe = writeback_store._safe(eid)
            entry_dir = extraction_paths.resolve_state_child(state, "writeback", safe, what="回写目录")
            if entry_dir.exists():
                writeback_store.assert_writeback_entry_safe(entry_dir, scope)
            item = by_id.get(safe)
            if item is None:
                if entry_dir.is_dir():
                    item = {
                        "extraction_exists": (state / extraction.JOB_DIR / eid / "meta.json").is_file(),
                        "total_bytes": 0,
                        "report_bytes": 0,
                        "backup_bytes": 0,
                        "has_report": False,
                        "has_issues": False,
                        "has_analysis": False,
                        "backup_count": 0,
                    }
                else:
                    not_found.append(eid)
                    continue
            targets.append((eid, item))
    to_clean: list[dict] = []
    freed_total = 0
    removed_reports_total = 0
    removed_backups_total = 0
    for eid, item in targets:
        row = _wb_clean_entry(eid, item, scope)
        to_clean.append(row)
        freed_total += row["freed_bytes"]
        removed_reports_total += row["removed_reports"]
        removed_backups_total += row["removed_backups"]
    return {
        "to_clean": to_clean,
        "not_found": not_found,
        "freed_bytes": freed_total,
        "removed_reports": removed_reports_total,
        "removed_backups": removed_backups_total,
    }


def writeback_clean(
    ids: Annotated[list[str] | None, typer.Option("--id", help="提取记录 ID，可重复")] = None,
    orphans: bool = typer.Option(False, "--orphans", help="清理提取记录已删除的孤儿回写存储"),
    scope: str = typer.Option("all", "--scope", help="清理范围：all / reports / backups"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes", help="默认只预览，--yes 执行清理"),
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """清理回写本地存储（报告 / 诊断 / 原地备份，默认仅预览）。"""
    with _local_ctx(config, as_json) as ctx:
        state = ctx.cfg.state_location.resolve()
        raw_ids = list(ids or [])
        if orphans and raw_ids:
            raise ValueError("--orphans 与 --id 不能同时使用")
        if not orphans and not raw_ids:
            raise ValueError("请用 --id 指定提取记录，或使用 --orphans")
        if raw_ids and len(raw_ids) > 200:
            raise ValueError("单次最多批量清理 200 项回写存储")
        clean_ids = _normalize_clean_ids(raw_ids, "提取记录 id") if raw_ids else []
        sc = _check_wb_scope(scope)
        if dry_run:
            preview = _preview_writeback_clean(state, clean_ids, orphans, sc)
            data = {
                "ok": True,
                "dry_run": True,
                "orphans": orphans,
                "scope": sc,
                "ids": clean_ids,
                "to_clean": preview["to_clean"],
                "to_clean_count": len(preview["to_clean"]),
                "not_found": preview["not_found"],
                "freed_bytes": preview["freed_bytes"],
                "removed_reports": preview["removed_reports"],
                "removed_backups": preview["removed_backups"],
            }
            lines = [
                f"将清理 {data['to_clean_count']} 项回写存储（范围={sc}），预计释放 {data['freed_bytes']} B"
                if data["to_clean_count"]
                else f"没有匹配的回写存储（范围={sc}）"
            ]
            for row in data["to_clean"]:
                lines.append(
                    f"  {row['extraction_id']}  释放 {row['freed_bytes']} B  "
                    f"报告 {row['removed_reports']} 个  备份 {row['removed_backups']} 个"
                )
            if data["not_found"]:
                lines.append("不存在：" + ", ".join(data["not_found"]))
            lines.append("预览模式：加 --yes 执行清理")
            _output(data, as_json, "\n".join(lines))
            return
        res = writeback_store.cleanup_writeback_storage(
            state,
            ids=(None if orphans else clean_ids),
            orphans_only=orphans,
            scope=sc,
        )
        data = {"ok": True, "dry_run": False, "orphans": orphans, **res}
        message = (
            f"已清理 {data['cleaned_count']} 项回写存储（范围={data['scope']}），"
            f"释放 {data['freed_bytes']} B，删除报告 {data['removed_reports']} 个、"
            f"备份 {data['removed_backups']} 个"
        )
        _output(data, as_json, message)


def _options(pairs: list[str]) -> dict[str, str]:
    result = {}
    for pair in pairs:
        key, _, value = pair.partition("=")
        key = key.strip()
        if not key or not value or key in result:
            raise ValueError("--opt 需要不重复的 名称=值，名称和值不能为空")
        if key == "rules":
            # 子进程的工作目录是提取器目录，规则路径按 CLI 调用目录解释。
            path = Path(value).expanduser().resolve(strict=True)
            if not path.is_file():
                raise ValueError("rules 必须指向规则文件")
            value = str(path)
        result[key] = value
    return result


def _validate(state: Path, jid: str) -> dict:
    _, entries = extraction.load_completed(state, jid)
    if not entries:
        raise ValueError("没有提取到任何词条")
    report = extraction.validate(entries)
    return {"extraction_id": jid, **report}


def _report(report: dict, as_json: bool) -> None:
    stats = report["stats"]
    msg = (f"提取记录 {report['extraction_id']}，共 {stats['total']} 条，"
           f"错误 {stats['error_count']}，警告 {stats['warning_count']}")
    for item in (report["errors"] + report["warnings"])[:10]:
        msg += f"\n{item['rule']}  {item['msg']}"
    _output(report, as_json, msg)
    if not report["ok"]:
        raise typer.Exit(1)


def validate_extraction(
    extraction_id: str = typer.Argument(..., help="提取记录 ID"),
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """重新检查本地原始记录，在归并前报告重复 key 等问题。"""
    with _local(config, as_json) as state:
        _report(_validate(state, extraction_id), as_json)


def extract(
    extractor_id: str,
    game_dir: Path,
    opt: Annotated[list[str] | None, typer.Option("--opt", help="名称=值，可重复")] = None,
    config: str | None = typer.Option(None, "--config", help="共享 settings.json 或旧版 YAML"),
    dry_run: bool = typer.Option(True, "--dry-run/--yes", help="默认只预览，--yes 执行本地提取"),
    accept_risk: bool = typer.Option(False, "--accept-risk", help="确认受信脚本会以当前用户权限运行"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """预览或运行提取器，校验新记录。不会上传平台。"""
    with _local(config, as_json) as state:
        root = extraction.check_game_dir(game_dir)
        if state.is_relative_to(root):
            raise ValueError("状态目录不能放在原始游戏目录内")
        options = _options(opt or [])
        meta = extraction.get_extractor(state, extractor_id)
        if dry_run:
            script = str(Path(meta.path) / meta.entry)
            _output({"ok": True, "dry_run": True, "extractor_id": meta.id, "script": script,
                     "game_dir": str(root), "state_dir": str(state), "option_names": list(options)},
                    as_json, f"预览 {script}\n游戏目录 {root}\n确认脚本可信后加 --yes --accept-risk")
            return
        try:
            require_risk_ack("extract", accept_risk)
        except PermissionError as exc:
            raise ValueError("提取器会在本机执行代码，确认可信后加 --accept-risk") from exc
        result = extraction.run_extractor(state, meta.id, root, options)
        if result.status != "done":
            # 不回显任意子进程打印的日志或参数。
            msg = f"提取失败，请在提取记录 {result.job_id} 下查看 run.log"
            _output({"ok": False, "extraction_id": result.job_id, "error": msg}, as_json, msg)
            raise typer.Exit(1)
        report = _validate(state, result.job_id)
        _report({**report, "dry_run": False, "extractor_id": meta.id}, as_json)
