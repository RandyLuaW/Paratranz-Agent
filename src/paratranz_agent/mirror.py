"""外部工程的五字段镜像。词条身份是 (镜像相对路径, 原 key)。"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from .models import FileItem, Stage, StringItem

FIELDS = ("key", "original", "translation", "context", "stage")


def checked_path(name: str) -> str:
    """在所有宿主上都要求可逆的 Windows 相对路径，禁止 ADS、设备名及路径别名。"""
    if not name or name.strip() != name:
        raise ValueError(f"不安全的镜像路径 {name!r}")
    for part in name.split("/"):
        if (not part or part in (".", "..") or part.rstrip(" .") != part
                or any(c in '<>:"\\|?*' or ord(c) < 32 for c in part)
                or re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]",
                                part.split(".")[0].rstrip(), re.I)):
            raise ValueError(f"不安全的镜像路径 {name!r}")
    return name


def unique_object(pairs):
    obj = {}
    for k, value in pairs:
        if k in obj:
            raise ValueError(f"重复字段 {k!r}")
        obj[k] = value
    return obj


def _validate(rows: list, name: str) -> None:
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{name} 需要非空五字段数组")
    seen = set()
    stages = set(Stage)
    for i, row in enumerate(rows, 1):
        where = f"{name} 第 {i} 条"
        if not isinstance(row, dict) or row.keys() != set(FIELDS):
            raise ValueError(f"{where} 必须包含且仅包含 {', '.join(FIELDS)}")
        if any(not isinstance(row[k], str) for k in FIELDS[:-1]):
            raise ValueError(f"{where} key、original、translation、context 必须为字符串")
        if not row["key"].strip() or not row["original"].strip():
            raise ValueError(f"{where} 缺少 key 或原文")
        if row["key"] in seen:
            raise ValueError(f"{where} 文件内重复 key {row['key']!r}")
        seen.add(row["key"])
        if type(row["stage"]) is not int or row["stage"] not in stages:
            raise ValueError(f"{where} stage 非法")
        for field in FIELDS[:-1]:
            row[field].encode("utf-8")


@dataclass
class LocalMirror:
    tables: dict[str, list[dict]]
    create_only: bool

    @classmethod
    def read(cls, root: Path, *, create_only: bool) -> LocalMirror:
        if not root.is_dir():
            raise ValueError(f"镜像目录不存在 {root}")
        resolved = root.resolve()
        tables = {}
        names = set()
        for folder, dirs, files in os.walk(root, onerror=_raise_walk_error):
            for part in dirs + files:
                path = Path(folder) / part
                if path.is_symlink() or path.resolve() != resolved / path.relative_to(root):
                    raise ValueError(f"镜像目录内禁止外部链接 {path}")
            for filename in sorted(files):
                if not filename.lower().endswith(".json"):
                    continue
                path = Path(folder) / filename
                name = checked_path(path.relative_to(root).as_posix())
                if name.casefold() in names:
                    raise ValueError(f"镜像路径大小写冲突 {name}")
                names.add(name.casefold())
                try:
                    rows = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=unique_object)
                    _validate(rows, name)
                except ValueError as exc:
                    raise ValueError(f"{name} 校验失败，{exc}") from exc
                tables[name] = rows
        if not tables:
            raise ValueError("镜像目录中没有 JSON 词条表")
        return cls(tables, create_only)

    def targets(self, prefix: str, files: list[FileItem]) -> tuple[dict, list[str]]:
        if prefix:
            checked_path(prefix)
        index = {}
        for f in files:
            normalized = f.name.replace("\\", "/").strip("/")
            index.setdefault(normalized.casefold(), []).append((normalized, f))
        targets, skipped = {}, []
        for name, entries in self.tables.items():
            full = f"{prefix}/{name}" if prefix else name
            matches = index.get(full.casefold(), [])
            if len(matches) > 1 or (matches and matches[0][0] != full):
                raise ValueError(f"平台路径不唯一或大小写不一致 {full}")
            existing = matches[0][1] if matches else None
            if existing and self.create_only:
                skipped.append(full)
                continue
            directory, _, filename = full.rpartition("/")
            targets[full] = dict(source_rel=name, target_dir=directory, filename=filename,
                                 entries=entries, platform_file=existing)
        return targets, skipped


def _raise_walk_error(exc: OSError):
    raise exc


def platform_rows(rows: list[StringItem], name: str, fid: int, total: int | None = None) -> list[dict]:
    if total is not None and len(rows) != total:
        raise ValueError(f"{name} 平台数量不一致，预期 {total} 条，实际读取 {len(rows)} 条")
    if len({s.id for s in rows}) != len(rows):
        raise ValueError(f"{name} 词条 ID 重复")
    if any(s.file_id not in (None, fid) for s in rows):
        raise ValueError(f"{name} 词条文件 ID 不匹配")
    result = [dict(key=s.key, original=s.original, translation=s.translation,
                   context=s.context or "", stage=s.stage) for s in rows]
    if result:
        _validate(result, name)
    return result


def export_local(client, out: Path, *, prefix: str, min_stage: int, dry_run: bool) -> dict:
    """按文件筛选，完整验证之后才把临时目录发布到空目标。"""
    if min_stage not in (1, 3, 5, 9):
        raise ValueError("--min-stage 可选 1、3、5、9")
    if prefix:
        prefix = checked_path(prefix) + "/"
    if (out.is_symlink() or (hasattr(out, "is_junction") and out.is_junction())
            or (out.exists() and (not out.is_dir() or any(out.iterdir())))):
        raise ValueError("请指定新的或空的下载目录，避免覆盖文件或混入旧译文")
    selected = {}
    for f in client.list_files():
        name = f.name.removeprefix("/")
        if not name.startswith(prefix) or not name.lower().endswith(".json"):
            continue
        rel = checked_path(name[len(prefix):])
        if rel.casefold() in selected:
            raise ValueError(f"平台镜像路径冲突 {rel}")
        selected[rel.casefold()] = (rel, f)
    if len({f.id for _, f in selected.values()}) != len(selected):
        raise ValueError("平台文件 ID 重复")
    if not selected:
        raise ValueError("指定路径下没有 JSON 镜像文件")
    from .server.extraction.sync import fetch_files_strings
    from .server.extraction.transform import export_paratranz_array
    from .writeback.pipeline import delivery_skip_reason

    snapshot, _ = fetch_files_strings(client, [f.id for _, f in selected.values()], use_cache=False)
    stats = Counter(scanned=0, exported=0, skipped_disputed=0, skipped_stage=0, skipped_empty=0)
    outputs = {}
    for rel, f in selected.values():
        rows = platform_rows(snapshot[f.id], rel, f.id, f.total)
        accepted = []
        for row in rows:
            reason = delivery_skip_reason(row["stage"], row["translation"], row["original"], min_stage)
            stats["scanned"] += 1
            if reason:
                stats[reason] += 1
            else:
                accepted.append(row)
                stats["exported"] += 1
        if accepted:
            outputs[rel] = export_paratranz_array(accepted)
    if not dry_run:
        out.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=out.parent) as tmp:
            staging = Path(tmp) / "download"
            staging.mkdir()
            for rel, data in outputs.items():
                path = staging / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            if out.exists():
                out.rmdir()  # 只允许删除空目录
            staging.rename(out)
    return dict(dry_run=dry_run, path=prefix.rstrip("/"), out_dir=str(out.resolve()),
                min_stage=min_stage, files_scanned=len(selected), files_exported=len(outputs),
                **stats)
