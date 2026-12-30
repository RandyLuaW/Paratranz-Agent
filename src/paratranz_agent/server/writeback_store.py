"""回写报告的落盘与读取。

WebUI 里「最近一次回写结果」要能在刷新页面后还看得到，所以报告单独存一份，
不跟 job 日志混（job 只在内存里，进程重启就没了）。

位置：`<state_dir>/writeback/<提取记录 id>/last.json`
与备份目录同根，但**不在游戏目录里**——放进游戏目录会被下次提取的
`**/*.json` 通配再扫一遍，污染词条。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from .extraction.errors import ExtractionError
from .extraction.paths import assert_no_reparse_inside, is_reparse_or_link, resolve_state_child

# 纯点号是**目录穿越**的标准写法：`_safe("..")` 如果原样返回，`... / ".." / "last.json"`
# 就落到了 state 根目录。写侧目前进不来（`run_writeback` 会先过 `check_id`），
# 但读侧是对着 URL 的，早晚会有人拿它当入口——在函数里一次性堵死更省事。
_DOTS = {"", ".", ".."}
_REPORT_FILES = ("last.json", "issues.json", "analysis.json")
_SAFE_BACKUP_RE = re.compile(r"^backup-[A-Za-z0-9._-]{1,80}$")
VALID_WB_CLEAN_SCOPES = ("all", "reports", "backups")


def _safe(name: str) -> str:
    """把任意字符串压成一个安全的单段目录名。

    只保留字母数字与 `-_`；点号虽然对普通文件名无害，但 `.`/`..` 两段是
    路径语义，所以纯点号一律换成 `unknown`。
    """
    raw = str(name)
    if raw.strip() in _DOTS:
        return "unknown"
    out = "".join(c if c.isalnum() or c in "-_" else "_" for c in raw)
    return out[:80] or "unknown"


def _check_id(extraction_id: str) -> str:
    """与 `extraction.check_id` 同一套规则：拒空、拒 `..`、拒路径分隔符。"""
    from .extraction import check_id

    return check_id(str(extraction_id), "提取记录 id")


def _run_root(state_dir: Path, extraction_id: str) -> Path:
    """定位并创建回写目录；拒绝路径上的符号链接、目录联接与越界重定向。"""
    safe = _safe(extraction_id)
    try:
        p = resolve_state_child(state_dir, "writeback", safe, what="回写目录")
        p.mkdir(parents=True, exist_ok=True)
        p = resolve_state_child(state_dir, "writeback", safe, what="回写目录")
    except ExtractionError as exc:
        raise ValueError(str(exc)) from exc
    return p


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """同目录临时文件 + os.replace 原子落盘；拒绝覆盖链接类目标。"""
    if is_reparse_or_link(path):
        raise ValueError(f"拒绝写入符号链接或目录联接报告：{path.name}")
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            tmp_path = Path(stream.name)
            stream.write(json.dumps(payload, ensure_ascii=False, indent=1))
            stream.flush()
            os.fsync(stream.fileno())
        if is_reparse_or_link(path):
            raise ValueError(f"拒绝写入符号链接或目录联接报告：{path.name}")
        for attempt in range(6):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.01 * (attempt + 1))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _read_json_report(state_dir: Path, extraction_id: str, filename: str) -> Any | None:
    """只读加载报告文件；非法 id、链接逃逸、缺失或坏 JSON 统一返回 None。"""
    try:
        path = resolve_state_child(
            state_dir, "writeback", _safe(extraction_id), filename, what="回写报告"
        )
    except ExtractionError:
        return None
    for attempt in range(6):
        try:
            if not path.is_file():
                return None
            return json.loads(path.read_text(encoding="utf-8"))
        except PermissionError:
            if attempt == 5:
                return None
            time.sleep(0.005 * (attempt + 1))
        except (OSError, json.JSONDecodeError):
            return None
    return None


def save_last(
    state_dir: Path,
    extraction_id: str,
    report: dict[str, Any],
    *,
    issues: list[dict[str, Any]] | None = None,
    run_id: str | None = None,
    saved_at: float | None = None,
) -> Path:
    """保存最近一次回写报告（可选同快照内嵌 issues，单次原子落盘）。"""
    _check_id(extraction_id)
    payload: dict[str, Any] = {
        "saved_at": time.time() if saved_at is None else float(saved_at),
        "report": report,
    }
    if run_id:
        payload["run_id"] = str(run_id)
    if issues is not None:
        payload["issues"] = list(issues)
    path = _run_root(state_dir, extraction_id) / "last.json"
    _write_json_atomic(path, payload)
    return path


def _strip_last_wrap(data: dict[str, Any]) -> dict[str, Any]:
    wrap: dict[str, Any] = {"saved_at": data.get("saved_at"), "report": data["report"]}
    if data.get("run_id"):
        wrap["run_id"] = data["run_id"]
    return wrap


def load_last(state_dir: Path, extraction_id: str) -> dict[str, Any] | None:
    """读最近一次报告；没有或文件坏了都返回 None（界面按"还没回写过"处理）。

    非法 id 直接返回 None 而不是抛异常：这是只读查询，界面刷新时不该因为
    一个畸形 URL 就 500（但也不会去读任何 state 目录之外的文件）。
    """
    try:
        _check_id(extraction_id)
    except Exception:  # noqa: BLE001 - 非法 id 等价于"没有这条记录"
        return None
    data = _read_json_report(state_dir, extraction_id, "last.json")
    if not isinstance(data, dict) or "report" not in data:
        return None
    return _strip_last_wrap(data)


def save_issues(
    state_dir: Path,
    extraction_id: str,
    issues: list[dict[str, Any]],
    *,
    run_id: str | None = None,
    saved_at: float | None = None,
) -> Path:
    """保存最近一次回写的完整结构化未写入明细（含原文/译文/string_id），供诊断 Agent 查阅。"""
    _check_id(extraction_id)
    payload: dict[str, Any] = {
        "saved_at": time.time() if saved_at is None else float(saved_at),
        "total": len(issues),
        "issues": issues,
    }
    if run_id:
        payload["run_id"] = str(run_id)
    path = _run_root(state_dir, extraction_id) / "issues.json"
    _write_json_atomic(path, payload)
    return path


def save_run(
    state_dir: Path,
    extraction_id: str,
    report: dict[str, Any],
    issues: list[dict[str, Any]],
) -> Path:
    """将回写报告与完整问题清单合为单次原子快照写入 `last.json`。

    单次同目录临时文件 + `os.replace` 发布，彻底消除双文件并发交错、
    半写入错配与清理误删；读取端 `load_run` / `load_issues` 均优先从同一份
    `last.json` 快照读取。
    """
    return save_last(
        state_dir,
        extraction_id,
        report,
        issues=list(issues),
        run_id=uuid.uuid4().hex,
    )


def load_run(
    state_dir: Path, extraction_id: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """单次读取同一次回写快照的 `(last_wrap, issues)`，避免分析阶段跨轮次 TOCTOU。"""
    try:
        _check_id(extraction_id)
    except Exception:  # noqa: BLE001
        return None, []
    data = _read_json_report(state_dir, extraction_id, "last.json")
    if not isinstance(data, dict) or "report" not in data:
        return None, []
    wrap = _strip_last_wrap(data)
    if isinstance(data.get("issues"), list):
        return wrap, list(data["issues"])
    legacy = _read_json_report(state_dir, extraction_id, "issues.json")
    if not isinstance(legacy, dict) or not isinstance(legacy.get("issues"), list):
        return wrap, []
    last_rid = wrap.get("run_id")
    issues_rid = legacy.get("run_id")
    if last_rid or issues_rid:
        if not (
            isinstance(last_rid, str)
            and isinstance(issues_rid, str)
            and last_rid == issues_rid
        ):
            return wrap, []
    return wrap, list(legacy["issues"])


def load_issues(state_dir: Path, extraction_id: str) -> list[dict[str, Any]]:
    try:
        _check_id(extraction_id)
    except Exception:  # noqa: BLE001
        return []
    last_raw = _read_json_report(state_dir, extraction_id, "last.json")
    if isinstance(last_raw, dict) and "report" in last_raw:
        if isinstance(last_raw.get("issues"), list):
            return list(last_raw["issues"])
        last_rid = last_raw.get("run_id")
    else:
        last_rid = None
    data = _read_json_report(state_dir, extraction_id, "issues.json")
    if not isinstance(data, dict) or not isinstance(data.get("issues"), list):
        return []
    issues_rid = data.get("run_id")
    if issues_rid or last_rid:
        if not (
            isinstance(issues_rid, str)
            and isinstance(last_rid, str)
            and issues_rid == last_rid
        ):
            return []
    return list(data["issues"])


def save_analysis(
    state_dir: Path,
    extraction_id: str,
    analysis: dict[str, Any],
    *,
    run_id: str | None = None,
) -> Path:
    """持久化最近一次回写 Agent 分析报告（含建议动作），刷新页面不丢失。"""
    _check_id(extraction_id)
    payload: dict[str, Any] = {"saved_at": time.time(), "analysis": analysis}
    if run_id:
        payload["run_id"] = str(run_id)
    path = _run_root(state_dir, extraction_id) / "analysis.json"
    _write_json_atomic(path, payload)
    return path


def load_analysis(state_dir: Path, extraction_id: str) -> dict[str, Any] | None:
    try:
        _check_id(extraction_id)
    except Exception:  # noqa: BLE001
        return None
    data = _read_json_report(state_dir, extraction_id, "analysis.json")
    if not isinstance(data, dict) or not isinstance(data.get("analysis"), dict):
        return None
    analysis_rid = data.get("run_id")
    last = load_last(state_dir, extraction_id)
    last_rid = last.get("run_id") if isinstance(last, dict) else None
    if analysis_rid or last_rid:
        if not (
            isinstance(analysis_rid, str)
            and isinstance(last_rid, str)
            and analysis_rid == last_rid
        ):
            return None
    return data


def _dir_size_and_files(path: Path) -> tuple[int, int]:
    """统计目录总字节与文件数（不跟随符号链接与 Windows 目录联接）。"""
    total = 0
    files = 0
    try:
        if not path.exists() or is_reparse_or_link(path) or not path.is_dir():
            return 0, 0
        for cur_dir, dirs, filenames in os.walk(path, followlinks=False):
            cur_path = Path(cur_dir)
            dirs[:] = [d for d in dirs if not is_reparse_or_link(cur_path / d)]
            for fname in filenames:
                fp = cur_path / fname
                try:
                    if is_reparse_or_link(fp) or not fp.is_file():
                        continue
                    total += int(fp.stat().st_size)
                    files += 1
                except OSError:
                    continue
    except OSError:
        return total, files
    return total, files


def _check_backup_name(name: str) -> str:
    raw = str(name or "").strip()
    if not raw or ".." in raw or "/" in raw or "\\" in raw or not _SAFE_BACKUP_RE.match(raw):
        raise ValueError(f"非法的备份目录名：{name!r}")
    return raw


def _wb_root_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "writeback"


def _resolve_wb_entry_dir(state_dir: Path, extraction_id: str) -> Path:
    _check_id(extraction_id)
    try:
        return resolve_state_child(state_dir, "writeback", _safe(extraction_id), what="回写目录")
    except ExtractionError as exc:
        raise ValueError(str(exc)) from exc


def _cleanup_empty_dir(path: Path) -> None:
    try:
        if path.is_dir() and not is_reparse_or_link(path) and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass


def list_writeback_storage(state_dir: Path) -> dict[str, Any]:
    """扫描 `state_dir/writeback/` 下全部回写报告、问题明细、分析报告与原地备份，并识别孤儿记录。"""
    wb_root = _wb_root_dir(state_dir)
    ext_root = Path(state_dir) / "extractions"
    items: list[dict[str, Any]] = []
    grand_total = 0
    grand_backups_bytes = 0
    grand_reports_bytes = 0
    total_backups = 0
    orphan_count = 0

    if wb_root.is_dir() and not is_reparse_or_link(wb_root):
        for entry in sorted(wb_root.iterdir(), key=lambda p: p.name, reverse=True):
            if not entry.is_dir() or is_reparse_or_link(entry):
                continue
            eid = entry.name
            ext_exists = (
                not is_reparse_or_link(ext_root)
                and not is_reparse_or_link(ext_root / eid)
                and (ext_root / eid / "meta.json").is_file()
            )
            report_bytes = 0
            report_file_count = 0
            has_report = False
            has_issues = False
            has_analysis = False
            report_saved_at: float | None = None

            for fname in _REPORT_FILES:
                fp = entry / fname
                if fp.is_file() and not is_reparse_or_link(fp):
                    report_file_count += 1
                    try:
                        report_bytes += int(fp.stat().st_size)
                    except OSError:
                        pass
                    if fname == "last.json":
                        has_report = True
                        try:
                            d = json.loads(fp.read_text(encoding="utf-8"))
                            if isinstance(d, dict):
                                if isinstance(d.get("saved_at"), (int, float)):
                                    report_saved_at = float(d["saved_at"])
                                if isinstance(d.get("issues"), list):
                                    has_issues = True
                        except (OSError, json.JSONDecodeError):
                            pass
                    elif fname == "issues.json":
                        has_issues = True
                    elif fname == "analysis.json":
                        has_analysis = True

            backups: list[dict[str, Any]] = []
            backup_bytes = 0
            for sub in sorted(entry.iterdir(), key=lambda p: p.name, reverse=True):
                if not sub.is_dir() or is_reparse_or_link(sub) or not sub.name.startswith("backup-"):
                    continue
                sz, fcnt = _dir_size_and_files(sub)
                try:
                    mtime = float(sub.stat().st_mtime)
                except OSError:
                    mtime = 0.0
                backups.append({
                    "name": sub.name,
                    "size_bytes": sz,
                    "files": fcnt,
                    "mtime": mtime,
                })
                backup_bytes += sz

            total_sz = report_bytes + backup_bytes
            if total_sz == 0 and not has_report and not has_issues and not has_analysis and not backups:
                continue

            if not ext_exists:
                orphan_count += 1
            grand_total += total_sz
            grand_backups_bytes += backup_bytes
            grand_reports_bytes += report_bytes
            total_backups += len(backups)

            items.append({
                "extraction_id": eid,
                "extraction_exists": ext_exists,
                "has_report": has_report,
                "has_issues": has_issues,
                "has_analysis": has_analysis,
                "report_saved_at": report_saved_at,
                "report_bytes": report_bytes,
                "report_file_count": report_file_count,
                "backups": backups,
                "backup_count": len(backups),
                "backup_bytes": backup_bytes,
                "total_bytes": total_sz,
            })

    return {
        "items": items,
        "total_count": len(items),
        "orphan_count": orphan_count,
        "total_backups": total_backups,
        "total_bytes": grand_total,
        "backup_bytes": grand_backups_bytes,
        "report_bytes": grand_reports_bytes,
    }


def assert_writeback_entry_safe(target: Path, scope: str) -> None:
    """在预览与清理前检查回写目录及其目标子项不含符号链接或 Windows 目录联接。"""
    sc = (scope or "all").strip().lower()
    if sc not in VALID_WB_CLEAN_SCOPES:
        raise ValueError(f"非法的清理范围：{scope!r}（可选 all / reports / backups）")
    if is_reparse_or_link(target):
        raise ValueError(f"拒绝清理符号链接或目录联接回写目录：{target.name}")
    if not target.exists() or not target.is_dir():
        return
    if sc == "all":
        try:
            assert_no_reparse_inside(target, what="回写目录")
        except ExtractionError as exc:
            raise ValueError(str(exc)) from exc
    elif sc == "reports":
        for fname in _REPORT_FILES:
            fp = target / fname
            if is_reparse_or_link(fp):
                raise ValueError(f"拒绝删除符号链接报告文件：{fname}")
    elif sc == "backups":
        for sub in target.iterdir():
            if not sub.name.startswith("backup-"):
                continue
            if is_reparse_or_link(sub):
                raise ValueError(f"拒绝删除符号链接或目录联接备份：{sub.name}")
            if sub.is_dir():
                try:
                    assert_no_reparse_inside(sub, what="备份目录")
                except ExtractionError as exc:
                    raise ValueError(str(exc)) from exc


def delete_writeback_storage(
    state_dir: Path,
    extraction_id: str,
    *,
    scope: str = "all",
) -> dict[str, Any]:
    """清理指定提取记录的回写本地存储。

    `scope`：
    - `all`：清空整个 `writeback/<jid>/`（含报告、问题明细、分析报告与全部原地备份）；
    - `reports`：仅删 `last.json` / `issues.json` / `analysis.json`，保留原地备份；
    - `backups`：仅删全部 `backup-*` 原地备份目录，保留最近报告。
    """
    sc = (scope or "all").strip().lower()
    if sc not in VALID_WB_CLEAN_SCOPES:
        raise ValueError(f"非法的清理范围：{scope!r}（可选 all / reports / backups）")

    target = _resolve_wb_entry_dir(state_dir, extraction_id)
    if not target.exists() or not target.is_dir():
        return {
            "extraction_id": extraction_id,
            "scope": sc,
            "existed": False,
            "freed_bytes": 0,
            "removed_reports": 0,
            "removed_backups": 0,
        }

    assert_writeback_entry_safe(target, sc)

    freed = 0
    removed_reports = 0
    removed_backups = 0

    if sc == "all":
        freed, _ = _dir_size_and_files(target)
        for fname in _REPORT_FILES:
            if (target / fname).is_file():
                removed_reports += 1
        for sub in target.iterdir():
            if sub.is_dir() and sub.name.startswith("backup-"):
                removed_backups += 1
        shutil.rmtree(target)
    elif sc == "reports":
        for fname in _REPORT_FILES:
            fp = target / fname
            if fp.is_file():
                try:
                    freed += int(fp.stat().st_size)
                except OSError:
                    pass
                fp.unlink()
                removed_reports += 1
        _cleanup_empty_dir(target)
    elif sc == "backups":
        for sub in list(target.iterdir()):
            if not sub.name.startswith("backup-"):
                continue
            if sub.is_dir():
                sz, _ = _dir_size_and_files(sub)
                shutil.rmtree(sub)
                freed += sz
                removed_backups += 1
        _cleanup_empty_dir(target)

    return {
        "extraction_id": extraction_id,
        "scope": sc,
        "existed": True,
        "freed_bytes": freed,
        "removed_reports": removed_reports,
        "removed_backups": removed_backups,
    }


def delete_writeback_backup(
    state_dir: Path,
    extraction_id: str,
    backup_name: str,
) -> dict[str, Any]:
    """精准删除某条提取记录下的单份原地备份目录 `backup-...`。"""
    bname = _check_backup_name(backup_name)
    entry_dir = _resolve_wb_entry_dir(state_dir, extraction_id)
    try:
        target = resolve_state_child(state_dir, "writeback", _safe(extraction_id), bname, what="备份目录")
    except ExtractionError as exc:
        raise ValueError(str(exc)) from exc
    if not target.exists() or not target.is_dir():
        raise FileNotFoundError(f"备份目录不存在：{bname}")
    try:
        assert_no_reparse_inside(target, what="备份目录")
    except ExtractionError as exc:
        raise ValueError(str(exc)) from exc

    freed, files = _dir_size_and_files(target)
    shutil.rmtree(target)
    _cleanup_empty_dir(entry_dir)
    return {
        "extraction_id": extraction_id,
        "backup_name": bname,
        "freed_bytes": freed,
        "removed_files": files,
    }


def cleanup_writeback_storage(
    state_dir: Path,
    *,
    ids: list[str] | None = None,
    orphans_only: bool = False,
    scope: str = "all",
    skip_ids: set[str] | None = None,
) -> dict[str, Any]:
    """批量清理回写存储（支持按 IDs 或一键清理全部孤儿存储）。"""
    sc = (scope or "all").strip().lower()
    if sc not in VALID_WB_CLEAN_SCOPES:
        raise ValueError(f"非法的清理范围：{scope!r}（可选 all / reports / backups）")
    try:
        wb_root = resolve_state_child(state_dir, "writeback", what="回写根目录")
        ext_root = resolve_state_child(state_dir, "extractions", what="提取记录根目录") if orphans_only else None
    except ExtractionError as exc:
        raise ValueError(str(exc)) from exc
    if orphans_only and wb_root.is_dir():
        for entry in wb_root.iterdir():
            if is_reparse_or_link(entry):
                raise ValueError(f"拒绝清理含符号链接或目录联接的回写目录：{entry.name}")
            if ext_root is not None and is_reparse_or_link(ext_root / entry.name):
                raise ValueError(f"拒绝在提取目录为符号链接或目录联接时按孤儿清理回写目录：{entry.name}")

    busy = {str(x) for x in (skip_ids or set()) if x}
    targets: list[str] = []
    if orphans_only:
        snap = list_writeback_storage(state_dir)
        targets = [it["extraction_id"] for it in snap["items"] if not it["extraction_exists"]]
    else:
        for raw in ids or []:
            eid = _check_id(str(raw))
            if eid not in targets:
                targets.append(eid)

    cleaned: list[str] = []
    skipped_busy: list[str] = []
    freed_bytes = 0
    removed_reports = 0
    removed_backups = 0
    for eid in targets:
        if eid in busy:
            skipped_busy.append(eid)
            continue
        res = delete_writeback_storage(state_dir, eid, scope=sc)
        if res["existed"]:
            cleaned.append(eid)
            freed_bytes += int(res["freed_bytes"])
            removed_reports += int(res["removed_reports"])
            removed_backups += int(res["removed_backups"])

    return {
        "cleaned": cleaned,
        "cleaned_count": len(cleaned),
        "skipped_busy": skipped_busy,
        "scope": sc,
        "freed_bytes": freed_bytes,
        "removed_reports": removed_reports,
        "removed_backups": removed_backups,
    }
