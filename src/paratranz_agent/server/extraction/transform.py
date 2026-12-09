"""纯函数层：归并去重 → 校验 → 导出成平台 items / 1:1 目录镜像文件。

**顺序不能反**：`normalize` 的职责就是去重，先归并再校验，`dup_key` 规则就永远
触发不了（这个 bug 历史上真出过）。所以对外暴露的是三个独立函数，调用方自己
决定顺序：`validate(原始) → normalize → export`。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Iterable, Sequence

# 校验阈值
MAX_ORIGINAL_LEN = 5000
MAX_ENTRIES_WARN = 200_000


PLACEHOLDER_RE = re.compile(r"\\[A-Za-z]+\[[^\]]*\]|\{[^}]*\}|%[sd]|<\w+>|\$\[[^\]]*\]")

_DENY_SYSTEM_DIRS = frozenset({
    "windows", "program files", "program files (x86)", "programdata",
    "system volume information", "$recycle.bin", "recovery",
})


def normalize(entries: Iterable[dict]) -> tuple[list[dict], dict]:
    """归并去重 + 规范化。返回 (结果, 统计)。"""
    entries = list(entries)  # 迭代器只能遍历一次，先固化
    seen: dict[str, dict] = {}
    dup_keys = 0
    dup_text = 0
    trimmed = 0
    by_original: dict[str, str] = {}

    for e in entries:
        key = str(e.get("key") or "").strip()
        original = e.get("original")
        if not isinstance(original, str):
            continue
        o2 = original.replace("\r\n", "\n").strip()
        if o2 != original:
            trimmed += 1
        if not o2:
            continue
        if key in seen:
            dup_keys += 1
            # 同 key 后到的覆盖（保留 context 更长的）
            if len(str(e.get("context") or "")) <= len(seen[key].get("context") or ""):
                continue
        # 同原文不同 key：保留第一个，其余记录（平台侧仍可各自存在）
        if o2 in by_original and by_original[o2] != key:
            dup_text += 1
        else:
            by_original[o2] = key
        seen[key] = {
            "key": key,
            "original": o2,
            "context": str(e.get("context") or "").strip(),
        }

    out = list(seen.values())
    stats = {
        "input": len(entries),
        "output": len(out),
        "dup_keys": dup_keys,
        "dup_text": dup_text,
        "trimmed": trimmed,
    }
    return out, stats


def validate(entries: Sequence[dict]) -> dict:
    """校验提取结果。返回 {ok, errors[], warnings[], stats}。"""
    errors: list[dict] = []
    warnings: list[dict] = []
    seen: dict[str, int] = {}
    empty = 0
    too_long = 0
    no_context = 0
    placeholder_only = 0
    key_bad = 0

    for i, e in enumerate(entries):
        key = str(e.get("key") or "")
        original = e.get("original")
        if not key:
            errors.append({"row": i, "rule": "empty_key", "msg": "key 为空"})
            continue
        if not isinstance(original, str):
            errors.append({"row": i, "rule": "not_string", "msg": "original 不是字符串", "key": key})
            continue
        if not original.strip():
            empty += 1
            errors.append({"row": i, "rule": "empty_original", "msg": "原文为空", "key": key})
            continue
        if len(original) > MAX_ORIGINAL_LEN:
            too_long += 1
            warnings.append(
                {"row": i, "rule": "too_long", "msg": f"原文超过 {MAX_ORIGINAL_LEN} 字符", "key": key}
            )
        if key in seen:
            errors.append(
                {"row": i, "rule": "dup_key", "msg": f"key 重复（首见第 {seen[key]} 行）", "key": key}
            )
        else:
            seen[key] = i
        if not e.get("context"):
            no_context += 1
        # 纯占位符/纯符号：没有可翻译内容
        stripped = PLACEHOLDER_RE.sub("", original).strip()
        if not stripped:
            placeholder_only += 1
            warnings.append(
                {"row": i, "rule": "placeholder_only", "msg": "去掉占位符后没有可译内容", "key": key}
            )
        if "::" not in key and "/" not in key:
            key_bad += 1

    if key_bad:
        warnings.append(
            {
                "row": -1,
                "rule": "key_format",
                "msg": f"{key_bad} 个 key 既不含 '::' 也不含 '/'，建议用 `文件::路径` 形式便于回溯",
            }
        )
    if no_context:
        warnings.append(
            {"row": -1, "rule": "no_context", "msg": f"{no_context} 条没有 context，平台里不好定位"}
        )
    if len(entries) > MAX_ENTRIES_WARN:
        warnings.append(
            {"row": -1, "rule": "too_many", "msg": f"词条数 {len(entries)} 超过 {MAX_ENTRIES_WARN}，建议分文件"}
        )

    return {
        "ok": not errors,
        "errors": errors[:200],
        "warnings": warnings[:200],
        "stats": {
            "total": len(entries),
            "unique_keys": len(seen),
            "empty_original": empty,
            "too_long": too_long,
            "no_context": no_context,
            "placeholder_only": placeholder_only,
            "error_count": len(errors),
            "warning_count": len(warnings),
        },
    }


def export_paratranz(entries: Sequence[dict], *, translation: str = "") -> list[dict]:
    """转成 ParaTranz 的 items 格式（update_file_translation 直接吃）。"""
    return [
        {
            "key": e["key"],
            "original": e["original"],
            "translation": translation,
            "context": e.get("context", ""),
        }
        for e in entries
    ]


def export_upload_json(entries: Sequence[dict]) -> bytes:
    """把词条打成一个 JSON 对象文件，供 `POST /files` 上传建**新文件**。

    为什么是「key → 原文」的扁平对象：平台按**项目格式**解析上传内容，
    `json` 格式项目的映射就是 key→value；而我们的 key 本身就是定位符
    （`data/Actors.json::[12].name`），原样做键，回写时能直接对上。
    字段顺序按 key 排序，同样的输入每次产出同样的字节（便于比对与去重）。

    局限要讲清楚：项目格式不是 `json`（例如 twee、gettext）时，平台拿这份
    JSON 解析不出词条。所以上传前一定要先看预览，别盲传。
    """
    payload = {e["key"]: e["original"] for e in entries if e.get("key")}
    text = json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True)
    return text.encode("utf-8")


def export_paratranz_array(
    entries: Sequence[dict],
    *,
    translation: str = "",
    stage: int = 0,
) -> bytes:
    """导出为 ParaTranz 标准 5 字段 JSON 数组（保留 `context` 与 `stage`）。

    已于 2026-12-10 在真实测试项目 15382 上实测确认：通过 `POST /projects/{id}/files`
    上传此形态 JSON 时，平台会自动解析建出词条并完整保留 `key`、`original`、`context`。
    """
    rows = [
        {
            "key": e["key"],
            "original": e["original"],
            "translation": str(e.get("translation") if e.get("translation") is not None else translation),
            "context": str(e.get("context") or ""),
            "stage": int(e.get("stage", stage) or 0),
        }
        for e in entries
        if e.get("key")
    ]
    return json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8")


def _safe_rel_path(rel: str) -> bool:
    """与 writeback._safe_rel 同口径：拒绝空路径、绝对路径、`..` 段、盘符与 NTFS ADS。"""
    if not rel or ":" in rel:
        return False
    if rel[0] in ("/", "\\"):
        return False
    return all(part not in ("", "..") for part in rel.replace("\\", "/").split("/"))


def mirrored_target_rel(rel: str) -> str:
    """把原游戏相对路径严格映射为 1:1 镜像词条路径：`<rel.parent>/<rel.name>.json`。

    绝不用 `with_suffix(".json")` 替换原扩展名（否则 `ch1/intro.js` 与 `ch1/intro.json`
    撞名且回写无法无损剥除后缀还原）。
    """
    clean = rel.replace("\\", "/").strip("/")
    if not _safe_rel_path(clean):
        raise ValueError(f"非法的原游戏相对路径：{rel!r}")
    return f"{clean}.json"


def group_entries_by_file(entries: Sequence[dict]) -> tuple[dict[str, list[dict]], list[dict]]:
    """按 key 前缀 `<rel>::<locator>` 分桶为「一文件一表」，绝不跨文件合并或拍平目录。

    返回 `(有序映射 {rel: [entry, ...]}, 无法归属到合法相对路径的词条列表)`。
    """
    buckets: dict[str, list[dict]] = {}
    ungrouped: list[dict] = []
    for e in entries:
        key = str(e.get("key") or "")
        if "::" not in key:
            ungrouped.append(e)
            continue
        rel = key.split("::", 1)[0].strip().replace("\\", "/").strip("/")
        if not _safe_rel_path(rel):
            ungrouped.append(e)
            continue
        buckets.setdefault(rel, []).append(e)
    return dict(sorted(buckets.items())), ungrouped


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(data)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _check_mirror_out_dir(out_dir: Path, game_dir: Path | None) -> None:
    o = out_dir.resolve()
    if o.exists() and not o.is_dir():
        raise ValueError(f"导出路径已存在且不是目录：{o}")
    if o.parent == o:
        raise ValueError(f"导出目录不能是盘符根目录：{o}")
    lowered = {p.name.lower() for p in list(o.parents)[:3]}
    if lowered & _DENY_SYSTEM_DIRS:
        raise ValueError(f"导出目录不能位于系统目录内：{o}")
    if game_dir is not None:
        g = game_dir.resolve()
        if o == g or g in o.parents or o in g.parents:
            raise ValueError(f"导出目录 ({o}) 与原游戏目录 ({g}) 重合或互为包含，已拒绝写入")


def export_mirrored_dir(
    entries: Sequence[dict],
    out_dir: str | Path,
    *,
    game_dir: str | Path | None = None,
    clean: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """按原游戏目录结构 1:1 镜像导出为 ParaTranz 5 字段 JSON 文件树。

    规则：
    - 原游戏 `src/ch1/intro.js` → `<out_dir>/src/ch1/intro.js.json`（保留原目录与完整扩展名）
    - 0 词条文件自动不生成；
    - 拒绝导出目录与原游戏目录重合/包含，拒绝路径穿越，全部原子写入。
    """
    out_root = Path(out_dir).expanduser().resolve()
    g_path = Path(game_dir).expanduser().resolve() if game_dir else None
    _check_mirror_out_dir(out_root, g_path)

    buckets, ungrouped = group_entries_by_file(entries)
    if clean and not dry_run and out_root.is_dir():
        for stale in list(out_root.rglob("*.json")):
            if stale.is_file():
                stale.unlink()
        for d in sorted((p for p in out_root.rglob("*") if p.is_dir()), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass

    files_report: list[dict[str, Any]] = []
    total_entries = 0
    total_bytes = 0
    for rel, rows in buckets.items():
        if not rows:
            continue
        target_rel = mirrored_target_rel(rel)
        target_path = (out_root / target_rel).resolve()
        if target_path != out_root and out_root not in target_path.parents:
            raise ValueError(f"镜像导出路径越界：{target_path}")
        blob = export_paratranz_array(rows)
        if not dry_run:
            _atomic_write_bytes(target_path, blob)
        files_report.append({
            "source": rel,
            "target": target_rel,
            "entries": len(rows),
            "bytes": len(blob),
        })
        total_entries += len(rows)
        total_bytes += len(blob)

    return {
        "out_dir": str(out_root),
        "dry_run": dry_run,
        "file_count": len(files_report),
        "total_entries": total_entries,
        "total_bytes": total_bytes,
        "skipped_ungrouped": len(ungrouped),
        "files": files_report,
    }
