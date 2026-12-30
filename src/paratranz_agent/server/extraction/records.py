"""提取记录的读取与清理：列表、详情、词条分页、运行日志、单条与批量删除。

记录本身是磁盘上的一个目录（`state/extractions/<job_id>/`），没有数据库——
用户可以直接打开看，也可以在界面或 API 里安全删除并联动释放关联回写存储。
"""
import heapq
import json
import os
import shutil
from pathlib import Path
from typing import Any

from .errors import ExtractionError
from .jsonl import read_jsonl
from .paths import (
    JOB_DIR,
    _job_root,
    assert_no_reparse_inside,
    check_id,
    is_reparse_or_link,
    resolve_state_child,
)


def _dir_size_bytes(path: Path) -> int:
    """统计目录总字节数（不跟随符号链接与 Windows 目录联接，单个文件 stat 失败跳过）。"""
    total = 0
    try:
        if not path.exists() or is_reparse_or_link(path) or not path.is_dir():
            return 0
        for cur_dir, dirs, files in os.walk(path, followlinks=False):
            cur_path = Path(cur_dir)
            dirs[:] = [d for d in dirs if not is_reparse_or_link(cur_path / d)]
            for fname in files:
                fp = cur_path / fname
                try:
                    if is_reparse_or_link(fp) or not fp.is_file():
                        continue
                    total += int(fp.stat().st_size)
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _resolve_job_dir(state_dir: Path, job_id: str) -> Path:
    jid = check_id(job_id, "提取记录 id")
    return resolve_state_child(state_dir, JOB_DIR, jid, what="提取记录目录")


def list_jobs(state_dir: Path, limit: int = 50) -> list[dict]:
    """最近的提取记录（新→旧），附带本地磁盘占用 `storage_bytes`。

    原先 `sorted(root.iterdir())` 会把**所有** job 目录先排一遍再截断；
    目录名就是时间戳，取最大的 limit 个即可（多取一倍以容忍缺 meta.json 的目录）。
    """
    root = _job_root(state_dir)
    if not root.exists():
        return []
    candidates = heapq.nlargest(
        max(limit * 2, limit),
        (d for d in root.iterdir() if d.is_dir() and not is_reparse_or_link(d)),
    )
    rows: list[dict] = []
    for d in candidates:
        mf = d / "meta.json"
        if not mf.exists() or is_reparse_or_link(mf):
            continue
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if isinstance(meta, dict):
            meta["storage_bytes"] = _dir_size_bytes(d)
            rows.append(meta)
        if len(rows) >= limit:
            break
    return rows


def delete_job(
    state_dir: Path,
    job_id: str,
    *,
    with_writeback: bool = True,
) -> dict[str, Any]:
    """删除单条提取记录目录（可选联动清理对应回写报告与原地备份）。"""
    jid = check_id(job_id, "提取记录 id")
    target = _resolve_job_dir(state_dir, jid)
    if not target.exists() or not target.is_dir():
        raise ExtractionError(f"提取记录不存在：{jid}")
    assert_no_reparse_inside(target, what="提取记录目录")
    if with_writeback:
        from ..writeback_store import _safe, assert_writeback_entry_safe

        wb_target = resolve_state_child(state_dir, "writeback", _safe(jid), what="回写目录")
        try:
            assert_writeback_entry_safe(wb_target, "all")
        except ValueError as exc:
            raise ExtractionError(str(exc)) from exc

    ext_bytes = _dir_size_bytes(target)
    try:
        shutil.rmtree(target)
    except OSError as exc:
        raise ExtractionError(f"删除提取记录失败（可能文件正被占用）：{exc}") from exc

    wb_bytes = 0
    wb_deleted = False
    if with_writeback:
        from ..writeback_store import delete_writeback_storage

        wb_res = delete_writeback_storage(state_dir, jid, scope="all")
        wb_bytes = int(wb_res.get("freed_bytes") or 0)
        wb_deleted = bool(wb_res.get("existed"))

    return {
        "job_id": jid,
        "deleted": True,
        "extraction_bytes": ext_bytes,
        "writeback_bytes": wb_bytes,
        "writeback_deleted": wb_deleted,
        "freed_bytes": ext_bytes + wb_bytes,
    }


def scan_failed_job_dirs(state_dir: Path) -> tuple[list[str], list[dict[str, str]]]:
    """以实际目录名扫描失败提取记录，拒绝目录联接与元数据 job_id 不一致的目录。"""
    root = resolve_state_child(state_dir, JOB_DIR, what="提取记录根目录")
    if not root.exists():
        return [], []
    if not root.is_dir():
        raise ExtractionError("提取记录根目录不是有效目录")
    targets: list[str] = []
    errors: list[dict[str, str]] = []
    for d in sorted(root.iterdir(), reverse=True):
        if is_reparse_or_link(d):
            errors.append({"job_id": d.name, "error": f"拒绝清理符号链接或目录联接：{d.name}"})
            continue
        if not d.is_dir():
            continue
        mf = d / "meta.json"
        if not mf.is_file() or is_reparse_or_link(mf):
            continue
        try:
            meta = json.loads(mf.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if not isinstance(meta, dict) or meta.get("status") == "done":
            continue
        try:
            jid = check_id(d.name, "提取记录 id")
        except ExtractionError as exc:
            errors.append({"job_id": d.name, "error": str(exc)})
            continue
        meta_jid = meta.get("job_id")
        if meta_jid is not None and str(meta_jid) != jid:
            errors.append({
                "job_id": jid,
                "error": f"元数据 job_id（{meta_jid}）与目录名不一致，拒绝删除",
            })
            continue
        if jid not in targets:
            targets.append(jid)
    return targets, errors


def delete_jobs(
    state_dir: Path,
    job_ids: list[str] | None = None,
    *,
    failed_only: bool = False,
    with_writeback: bool = True,
    skip_ids: set[str] | None = None,
) -> dict[str, Any]:
    """批量删除提取记录（支持按 IDs 或一键清理全部失败记录，跳过运行中占用记录）。"""
    busy = {str(x) for x in (skip_ids or set()) if x}
    targets: list[str] = []
    errors: list[dict[str, str]] = []
    if failed_only:
        targets, scan_errors = scan_failed_job_dirs(state_dir)
        errors.extend(scan_errors)
    else:
        for raw in job_ids or []:
            jid = check_id(str(raw), "提取记录 id")
            if jid not in targets:
                targets.append(jid)

    deleted: list[str] = []
    skipped_busy: list[str] = []
    not_found: list[str] = []
    freed_bytes = 0
    wb_freed_bytes = 0

    for jid in targets:
        if jid in busy:
            skipped_busy.append(jid)
            continue
        try:
            res = delete_job(state_dir, jid, with_writeback=with_writeback)
            deleted.append(jid)
            freed_bytes += int(res["freed_bytes"])
            wb_freed_bytes += int(res["writeback_bytes"])
        except (ExtractionError, ValueError) as exc:
            if "不存在" in str(exc):
                not_found.append(jid)
            else:
                errors.append({"job_id": jid, "error": str(exc)})

    return {
        "deleted": deleted,
        "deleted_count": len(deleted),
        "skipped_busy": skipped_busy,
        "not_found": not_found,
        "errors": errors,
        "freed_bytes": freed_bytes,
        "writeback_freed_bytes": wb_freed_bytes,
    }


def get_job(state_dir: Path, job_id: str) -> dict:
    mf = _job_root(state_dir) / check_id(job_id, "提取记录 id") / "meta.json"
    if not mf.exists():
        raise ExtractionError(f"提取记录不存在：{job_id}")
    return json.loads(mf.read_text(encoding="utf-8"))


def load_entries(
    state_dir: Path,
    job_id: str,
    *,
    offset: int = 0,
    limit: int | None = None,
    strict: bool = False,
) -> list[dict]:
    """读某次提取的词条。分页时给 offset/limit，避免整份解析（见 `_read_jsonl`）。"""
    f = _job_root(state_dir) / check_id(job_id, "提取记录 id") / "entries.jsonl"
    if not f.exists():
        raise ExtractionError(f"该记录没有词条文件：{job_id}")
    entries, bad = read_jsonl(f, offset=offset, limit=limit)
    if strict and bad:
        raise ExtractionError(f"提取记录含 {bad} 行无效 JSONL，拒绝使用不完整数据")
    return entries


def load_completed(state_dir: Path, job_id: str) -> tuple[dict, list[dict]]:
    """校验、同步与回写共用，避免把失败或缺行的输出误判为词条删除。"""
    meta = get_job(state_dir, job_id)
    if meta.get("status", "done") != "done":
        raise ExtractionError("提取任务未成功完成")
    rows = load_entries(state_dir, job_id, strict=True)
    if "entries" in meta and meta["entries"] != len(rows):
        raise ExtractionError("提取记录与实际词条数不符，请重新提取")
    return meta, rows


def job_log(state_dir: Path, job_id: str, tail: int = 200) -> str:
    f = _job_root(state_dir) / check_id(job_id, "提取记录 id") / "run.log"
    if not f.exists():
        return ""
    lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-tail:])
