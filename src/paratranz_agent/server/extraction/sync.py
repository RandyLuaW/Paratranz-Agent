"""游戏版本更新同步引擎：增/减量文件与词条对齐、跨 Key 无损译文迁移、版本号维护。

覆盖两类真实游戏更新场景：
1. **提取器未重构**：目录/文件/key 命名稳定，游戏更新带来新增文件、移除文件、
   新增词条、消失词条、原文微调与上下文变动；
2. **提取器已重构 / 游戏代码结构大改**：点号路径切 RFC 6901、行号漂移（`L42 → L48`）、
   数组下标移动或拆/合文件导致旧 key 消失、新 key 出现。

安全原则（不可妥协）：
- 删减任何已有译文的词条或文件前，**先全量写入本地 SQLite TM**（`origin="platform"`）；
- 译文迁移只做**确定性精确原文匹配**，遇到一原文多译文歧义直接标 `ambiguous` 绝不瞎猜；
- 默认**不删除**平台侧已移除文件，必须显式 `delete_removed_files=True` + 风险确认；
- 原文变更默认保留旧译文并标「有疑问」（`stage=2`），既不丢人工草稿也不静默误当未翻；
- 只有同步正式落盘且无文件级失败、未被取消时，才自动更新项目版本号（`extra.compatible` / `extra.version`）。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ...client import ParaTranzClient
from ...mirror import LocalMirror, platform_rows
from ...models import FileItem, ProjectInfo, Stage, StringItem
from ...store import Store
from .records import get_job, load_completed, load_entries
from .transform import export_paratranz_array, group_entries_by_file, normalize, validate

VALID_SYNC_MODES = ("incremental", "sync")
VALID_LAYOUTS = ("mirror", "single")
VALID_MIGRATE_MODES = ("off", "same_file", "cross_file")
VALID_MIGRATED_STAGES = ("preserve", "translated")
VALID_ORIGINAL_POLICIES = ("keep_disputed", "reset_untranslated", "keep_untranslated")

_VER_RE = re.compile(
    r"(?:^|[\s_\-\[(])(v?\d+\.\d+(?:\.\d+){0,2}(?:[-._][0-9A-Za-z]+)?)(?:$|[\s_\-\])])",
    re.IGNORECASE,
)
_RENPY_VER_RE = re.compile(r"""^\s*define\s+config\.version\s*=\s*["']([^"'\n]{1,64})["']""", re.M)


def _norm_platform_path(name: str) -> str:
    return (name or "").replace("\\", "/").strip("/")


def _norm_text(text: str | None) -> str:
    """与 `normalize()` 同口径的原文归一化（消除 Windows CRLF 与首尾空白导致的误判）。"""
    return (text or "").replace("\r\n", "\n").strip()


def _parse_only_files(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        items = [x.strip() for x in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(x or "").strip() for x in raw]
    else:
        raise ValueError("only_files 必须是逗号分隔字符串或字符串数组")
    out: list[str] = []
    for item in items:
        norm = _norm_platform_path(item)
        if not norm:
            continue
        if ":" in norm or ".." in norm.split("/"):
            raise ValueError(f"非法的同步文件筛选路径（不允许含 .. 或冒号）：{item!r}")
        if norm not in out:
            out.append(norm)
    return out


def validate_sync_options(
    *,
    mode: str = "incremental",
    layout: str = "mirror",
    path: str = "",
    scope_dir: str = "",
    include_subdirs: bool = True,
    only_files: Any = None,
    file_id: int | None = None,
    migrate_translations: str = "cross_file",
    migrated_stage: str = "preserve",
    original_change_policy: str = "keep_disputed",
    game_version: str | None = None,
    project_version: str | None = None,
) -> dict[str, Any]:
    """唯一参数校验与规范化入口：路由提交前与核心规划/执行共用，杜绝非法参数进后台队列。"""
    mode_c = (mode or "incremental").strip().lower()
    if mode_c not in VALID_SYNC_MODES:
        raise ValueError(f"不支持的同步模式：{mode_c}（可选 {' / '.join(VALID_SYNC_MODES)}）")
    layout_c = (layout or "mirror").strip().lower()
    if layout_c not in VALID_LAYOUTS:
        raise ValueError(f"不支持的布局：{layout_c}（可选 {' / '.join(VALID_LAYOUTS)}）")
    migrate_c = (migrate_translations or "cross_file").strip().lower()
    if migrate_c not in VALID_MIGRATE_MODES:
        raise ValueError(
            f"不支持的译文迁移策略：{migrate_c}（可选 {' / '.join(VALID_MIGRATE_MODES)}）"
        )
    mstage_c = (migrated_stage or "preserve").strip().lower()
    if mstage_c not in VALID_MIGRATED_STAGES:
        raise ValueError(
            f"不支持的迁移阶段策略：{mstage_c}（可选 {' / '.join(VALID_MIGRATED_STAGES)}）"
        )
    orig_c = (original_change_policy or "keep_disputed").strip().lower()
    if orig_c not in VALID_ORIGINAL_POLICIES:
        raise ValueError(
            f"不支持的原文变更处理策略：{orig_c}（可选 {' / '.join(VALID_ORIGINAL_POLICIES)}）"
        )
    base_prefix = _norm_platform_path(path)
    if base_prefix and (":" in base_prefix or ".." in base_prefix.split("/")):
        raise ValueError(f"非法的目标目录前缀（不允许含 .. 或冒号）：{path!r}")
    scope_c = _norm_platform_path(scope_dir)
    if scope_c and (":" in scope_c or ".." in scope_c.split("/")):
        raise ValueError(f"非法的同步范围目录（不允许含 .. 或冒号）：{scope_dir!r}")
    only_list = _parse_only_files(only_files)
    if layout_c == "single" and not file_id:
        raise ValueError("单文件同步模式必须指定目标 file_id")
    gv_c = game_version.strip() if isinstance(game_version, str) and game_version.strip() else None
    pv_c = project_version.strip() if isinstance(project_version, str) and project_version.strip() else None
    if gv_c is not None and len(gv_c) > 128:
        raise ValueError("游戏版本号过长（上限 128 字符）")
    if pv_c is not None and len(pv_c) > 128:
        raise ValueError("项目版本号过长（上限 128 字符）")
    return {
        "mode": mode_c,
        "layout": layout_c,
        "path_prefix": base_prefix,
        "scope_dir": scope_c,
        "include_subdirs": bool(include_subdirs),
        "only_files": only_list,
        "file_id": int(file_id) if file_id else None,
        "migrate_translations": migrate_c,
        "migrated_stage": mstage_c,
        "original_change_policy": orig_c,
        "game_version": gv_c,
        "project_version": pv_c,
    }


def _in_prefix(full_name: str, prefix: str) -> bool:
    if not prefix:
        return True
    return full_name == prefix or full_name.startswith(prefix + "/")


def _in_scope(rel_path: str, scope_dir: str, include_subdirs: bool) -> bool:
    """判断相对路径是否落在指定目录范围内。

    - `scope_dir=""` + `include_subdirs=True`：全部目录（含子目录）
    - `scope_dir=""` + `include_subdirs=False`：仅根目录文件（不含任何子目录）
    - `scope_dir="js"` + `include_subdirs=True`：`js/` 及其全部子目录
    - `scope_dir="js"` + `include_subdirs=False`：仅 `js/` 当前层直属文件（不含 `js/sub/...`）
    """
    rel = _norm_platform_path(rel_path)
    if not rel:
        return False
    sdir = _norm_platform_path(scope_dir)
    parent = rel.rsplit("/", 1)[0] if "/" in rel else ""
    if include_subdirs:
        if not sdir:
            return True
        return parent == sdir or parent.startswith(sdir + "/") or rel == sdir
    return parent == sdir


def _matches_only_files(
    source_rel: str,
    platform_rel: str,
    only_files: list[str],
    *,
    include_subdirs: bool,
    extra_paths: tuple[str, ...] = (),
) -> bool:
    if not only_files:
        return True
    cands = {_norm_platform_path(source_rel), _norm_platform_path(platform_rel)}
    for ep in extra_paths:
        np = _norm_platform_path(ep)
        if np:
            cands.add(np)
    for pat in only_files:
        for c in cands:
            if not c:
                continue
            if c == pat:
                return True
            if c.startswith(pat + "/"):
                rest = c[len(pat) + 1 :]
                if include_subdirs or "/" not in rest:
                    return True
    return False


def infer_platform_prefix(
    buckets: dict[str, list[dict[str, Any]]],
    platform_files: list[FileItem],
) -> dict[str, Any]:
    """当提取器仅扫描游戏子目录（产出不含前缀的相对路径）时，反推其在平台上的唯一共同目录前缀。

    安全条件：
    - 若提取文件在平台根目录已有任意同名命中（`root_matches > 0`），说明原本就对齐根目录，不猜测；
    - 仅当存在唯一最佳前缀命中 >=50% 的提取文件且无并列第一时返回推荐前缀。
    """
    rel_plats: list[str] = []
    for rel, rows in buckets.items():
        if not rows:
            continue
        p_obj = Path(rel)
        rel_dir = "" if p_obj.parent.as_posix() in ("", ".") else p_obj.parent.as_posix()
        fname = f"{p_obj.name}.json"
        rel_plats.append(f"{rel_dir}/{fname}" if rel_dir else fname)

    total = len(rel_plats)
    if total == 0 or not platform_files:
        return {"prefix": "", "matched": 0, "total": total, "root_matches": 0}

    pnorms = {_norm_platform_path(f.name) for f in platform_files if f.name}
    root_matches = sum(1 for rp in rel_plats if rp in pnorms)
    if root_matches > 0:
        return {"prefix": "", "matched": 0, "total": total, "root_matches": root_matches}

    prefix_hits: dict[str, set[str]] = {}
    for rp in rel_plats:
        suffix = "/" + rp
        for pn in pnorms:
            if pn.endswith(suffix):
                pref = pn[: -len(suffix)]
                if pref:
                    prefix_hits.setdefault(pref, set()).add(rp)

    if not prefix_hits:
        return {"prefix": "", "matched": 0, "total": total, "root_matches": 0}

    ranked = sorted(
        ((len(hit_set), pref) for pref, hit_set in prefix_hits.items()),
        key=lambda x: (-x[0], len(x[1]), x[1]),
    )
    best_n, best_pref = ranked[0]
    if best_n * 2 < total:
        return {"prefix": "", "matched": 0, "total": total, "root_matches": 0}
    if len(ranked) > 1 and ranked[1][0] == best_n:
        return {"prefix": "", "matched": 0, "total": total, "root_matches": 0}
    return {"prefix": best_pref, "matched": best_n, "total": total, "root_matches": 0}


def detect_sync_prefix_hint(
    client: ParaTranzClient,
    state_dir: Path,
    extraction_id: str,
) -> dict[str, Any]:
    """只读探测某次提取记录在当前平台最可能对应的镜像目录前缀（供版本同步弹窗预填提示）。"""
    get_job(state_dir, extraction_id)
    raw_entries = load_entries(state_dir, extraction_id)
    merged, _ = normalize(raw_entries)
    buckets, _ = group_entries_by_file(merged)
    platform_files = client.list_files()
    hint = infer_platform_prefix(buckets, platform_files)
    ext_dirs = sorted(
        {
            "" if Path(rel).parent.as_posix() in ("", ".") else Path(rel).parent.as_posix()
            for rel, rows in buckets.items()
            if rows
        }
    )
    return {
        "ok": True,
        "extraction_id": extraction_id,
        "suggested_prefix": hint["prefix"],
        "matched": hint["matched"],
        "total": hint["total"],
        "root_matches": hint["root_matches"],
        "extraction_dirs": [d for d in ext_dirs if d],
    }


# ---------------------------------------------------------- 客户端级短周期词条快照缓存
# 挂在 ParaTranzClient 实例生命周期上（WeakKeyDictionary，不跨测试污染、不泄漏内存），
# 每次命中前都与最新 `list_files()` 返回的 FileItem 指纹逐项核对，任一统计或 hash 变动即自动失效。
_SYNC_CACHE_TTL_SEC = 300.0
_SYNC_CACHE_MAX_FILES = 20_000


def _file_fingerprint(pf: FileItem) -> tuple[Any, ...]:
    return (
        pf.name,
        pf.hash or "",
        int(pf.total or 0),
        int(pf.translated or 0),
        int(pf.checked or 0),
        int(pf.reviewed or 0),
        int(pf.disputed or 0),
        int(pf.hidden or 0),
        int(pf.locked or 0),
        int(pf.words or 0),
    )


class _ClientStringsCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # file_id -> (ts, fingerprint, rows)
        self._entries: dict[int, tuple[float, tuple[Any, ...], list[StringItem]]] = {}

    def get(self, fid: int, fp: tuple[Any, ...], *, now: float) -> list[StringItem] | None:
        with self._lock:
            hit = self._entries.get(fid)
            if hit is None:
                return None
            ts, cached_fp, rows = hit
            if (now - ts) > _SYNC_CACHE_TTL_SEC or cached_fp != fp:
                self._entries.pop(fid, None)
                return None
            return list(rows)

    def put_many(self, items: list[tuple[int, tuple[Any, ...], list[StringItem]]], *, now: float) -> None:
        if not items:
            return
        with self._lock:
            for fid, fp, rows in items:
                self._entries[fid] = (now, fp, list(rows))
            if len(self._entries) > _SYNC_CACHE_MAX_FILES:
                # 清理最旧的一批，防止长期驻留进程缓存无限增长
                ordered = sorted(self._entries.items(), key=lambda kv: kv[1][0])
                for old_fid, _ in ordered[: len(self._entries) - _SYNC_CACHE_MAX_FILES]:
                    self._entries.pop(old_fid, None)

    def invalidate(self, file_ids: list[int] | None = None) -> None:
        with self._lock:
            if file_ids is None:
                self._entries.clear()
                return
            for fid in file_ids:
                self._entries.pop(int(fid), None)


_CLIENT_CACHES_LOCK = threading.Lock()
_CLIENT_CACHES: weakref.WeakKeyDictionary[Any, _ClientStringsCache] = weakref.WeakKeyDictionary()


def _cache_for_client(client: Any) -> _ClientStringsCache | None:
    try:
        with _CLIENT_CACHES_LOCK:
            cache = _CLIENT_CACHES.get(client)
            if cache is None:
                cache = _ClientStringsCache()
                _CLIENT_CACHES[client] = cache
            return cache
    except TypeError:
        return None


def invalidate_sync_cache(client: Any, file_ids: list[int] | None = None) -> None:
    """清空或定向失效指定客户端的版本同步词条快照缓存。"""
    try:
        with _CLIENT_CACHES_LOCK:
            cache = _CLIENT_CACHES.get(client)
    except TypeError:
        return
    if cache is not None:
        cache.invalidate(file_ids)


def _hash_matches_file(pf: FileItem, entries: list[dict[str, Any]]) -> bool:
    """若平台文件 `hash` 为 32 位 MD5 或 64 位 SHA-256，且总条数与字节哈希完全一致，可免拉词条直接判无变化。"""
    h = (pf.hash or "").strip().lower()
    if len(h) not in (32, 64) or int(pf.total or 0) != len(entries):
        return False
    if not all(c in "0123456789abcdef" for c in h):
        return False
    blob = export_paratranz_array(entries)
    digest = hashlib.md5(blob).hexdigest() if len(h) == 32 else hashlib.sha256(blob).hexdigest()  # noqa: S324
    return digest == h


def _upload_filename(platform_name: str) -> str:
    """`POST /files/{fid}` 上传 5 字段标准 JSON 时，文件名须以 `.json` 结尾。"""
    base = Path(platform_name).name or "extract.json"
    return base if base.lower().endswith(".json") else f"{base}.json"


def detect_game_version(game_dir: str | Path | None) -> dict[str, str]:
    """只读嗅探游戏目录中的版本号（仅作界面建议值，绝不抛错）。"""
    if not game_dir:
        return {"version": "", "source": ""}
    try:
        root = Path(game_dir).expanduser()
        if not root.is_dir():
            return {"version": "", "source": ""}
    except OSError:
        return {"version": "", "source": ""}

    # 1. package.json（NW.js / Electron / RPGM / Web 游戏）
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8-sig", errors="replace"))
            ver = str(data.get("version") or "").strip() if isinstance(data, dict) else ""
            if ver and len(ver) <= 64:
                return {"version": ver, "source": "package.json"}
        except (OSError, ValueError):
            pass

    # 2. Ren'Py options.rpy
    for rel in ("game/options.rpy", "options.rpy"):
        p = root / rel
        if p.is_file():
            try:
                text = p.read_text(encoding="utf-8-sig", errors="replace")[:32768]
                m = _RENPY_VER_RE.search(text)
                if m and m.group(1).strip():
                    return {"version": m.group(1).strip(), "source": rel}
            except OSError:
                pass

    # 3. RPG Maker MV/MZ System.json（仅从 gameTitle 抽版本号，不拿随机 versionId）
    for rel in ("www/data/System.json", "data/System.json"):
        p = root / rel
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig", errors="replace"))
                title = str(data.get("gameTitle") or "") if isinstance(data, dict) else ""
                m = _VER_RE.search(title)
                if m:
                    return {"version": m.group(1).strip(), "source": f"{rel} (gameTitle)"}
            except (OSError, ValueError):
                pass

    # 4. 独立版本文件
    for rel in ("version.txt", "VERSION", "VERSION.txt"):
        p = root / rel
        if p.is_file():
            try:
                if p.stat().st_size <= 512:
                    for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                        v = line.strip()
                        if v and len(v) <= 64:
                            return {"version": v, "source": rel}
            except OSError:
                pass

    # 5. 目录名兜底（如 MyGame-v1.4.2）
    m = _VER_RE.search(root.name)
    if m:
        return {"version": m.group(1).strip(), "source": "目录名"}
    return {"version": "", "source": ""}


def _eligible_donor(s: StringItem) -> bool:
    """可作为迁移来源或 TM 备份的旧词条：译文非空、已翻译且非打回（stage=2）。"""
    return bool((s.translation or "").strip()) and int(s.stage) >= 1 and int(s.stage) != int(Stage.DISPUTED)


def _target_migrated_stage(donor_stage: int, policy: str) -> int:
    if policy == "translated":
        return int(Stage.TRANSLATED)
    # preserve：保留 1/3/5；若原为 9（锁定）降为 5（已审核），避免新建即锁死不可编辑
    st = int(donor_stage)
    if st >= int(Stage.REVIEWED):
        return int(Stage.REVIEWED)
    if st >= int(Stage.CHECKED):
        return int(Stage.CHECKED)
    return int(Stage.TRANSLATED)


class _DonorIndex:
    """按原文精确聚合旧译文，唯一无歧义才放行，多译文记为歧义。"""

    def __init__(self) -> None:
        # original -> {translation: best_stage}
        self._map: dict[str, dict[str, int]] = {}

    def add(self, original: str, translation: str, stage: int) -> None:
        orig = _norm_text(original)
        tr = (translation or "").strip()
        if not orig or not tr:
            return
        slot = self._map.setdefault(orig, {})
        prev = slot.get(tr, -1)
        if stage > prev:
            slot[tr] = stage

    def lookup(self, original: str) -> tuple[str, tuple[str, int] | None]:
        """返回 `(状态, (translation, stage) | None)`，状态为 `hit` / `ambiguous` / `miss`。"""
        slot = self._map.get(_norm_text(original))
        if not slot:
            return "miss", None
        if len(slot) > 1:
            return "ambiguous", None
        tr, st = next(iter(slot.items()))
        return "hit", (tr, st)


@dataclass
class FileSyncPlan:
    action: str  # create | update | unchanged | remove
    full_name: str
    source_rel: str = ""
    target_dir: str = ""
    filename: str = ""
    file_id: int | None = None
    entries: list[dict[str, Any]] = field(default_factory=list)
    added_keys: list[str] = field(default_factory=list)
    removed_keys: list[str] = field(default_factory=list)
    removed_ids: list[int] = field(default_factory=list)
    removed_translated: int = 0
    changed_originals: list[dict[str, Any]] = field(default_factory=list)
    changed_contexts: int = 0
    unchanged_keys: int = 0
    migrated: dict[str, dict[str, Any]] = field(default_factory=dict)
    ambiguous: list[dict[str, Any]] = field(default_factory=list)
    existing_count: int = 0

    def summary_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "full_name": self.full_name,
            "source": self.source_rel,
            "file_id": self.file_id,
            "existing": self.existing_count,
            "new_total": len(self.entries),
            "added": len(self.added_keys),
            "removed": len(self.removed_keys),
            "removed_translated": self.removed_translated,
            "changed_original": len(self.changed_originals),
            "changed_context": self.changed_contexts,
            "unchanged": self.unchanged_keys,
            "migrated": len(self.migrated),
            "ambiguous": len(self.ambiguous),
        }


@dataclass
class SyncPlan:
    extraction_id: str
    mode: str
    layout: str
    path_prefix: str
    file_id: int | None
    migrate_translations: str
    migrated_stage: str
    original_change_policy: str
    delete_removed_files: bool
    project: ProjectInfo
    detected_version: dict[str, str]
    validation: dict[str, Any]
    scope_dir: str = ""
    include_subdirs: bool = True
    only_files: list[str] = field(default_factory=list)
    skipped_out_of_scope_files: int = 0
    perf: dict[str, Any] = field(default_factory=dict)
    file_plans: list[FileSyncPlan] = field(default_factory=list)
    skipped_ungrouped: int = 0
    tm_backup_rows: list[tuple[str, str, float]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    suggested_prefix: dict[str, Any] = field(default_factory=dict)

    def totals(self) -> dict[str, int]:
        t = {
            "files_create": 0,
            "files_update": 0,
            "files_unchanged": 0,
            "files_removed": 0,
            "strings_added": 0,
            "strings_removed": 0,
            "strings_removed_translated": 0,
            "strings_in_removed_files": 0,
            "strings_in_removed_files_translated": 0,
            "strings_changed_original": 0,
            "strings_changed_context": 0,
            "strings_unchanged": 0,
            "strings_migrated": 0,
            "strings_ambiguous": 0,
            "tm_backup_candidates": len(self.tm_backup_rows),
        }
        for fp in self.file_plans:
            if fp.action == "create":
                t["files_create"] += 1
            elif fp.action == "update":
                t["files_update"] += 1
            elif fp.action == "unchanged":
                t["files_unchanged"] += 1
            elif fp.action == "remove":
                t["files_removed"] += 1
            t["strings_added"] += len(fp.added_keys)
            if fp.action == "remove":
                t["strings_in_removed_files"] += fp.existing_count
                t["strings_in_removed_files_translated"] += fp.removed_translated
            else:
                t["strings_removed"] += len(fp.removed_keys)
                t["strings_removed_translated"] += fp.removed_translated
            t["strings_changed_original"] += len(fp.changed_originals)
            t["strings_changed_context"] += fp.changed_contexts
            t["strings_unchanged"] += fp.unchanged_keys
            t["strings_migrated"] += len(fp.migrated)
            t["strings_ambiguous"] += len(fp.ambiguous)
        return t

    def as_preview(self) -> dict[str, Any]:
        totals = self.totals()
        changed_samples: list[dict[str, Any]] = []
        migrated_samples: list[dict[str, Any]] = []
        ambiguous_samples: list[dict[str, Any]] = []
        removed_samples: list[dict[str, Any]] = []
        for fp in self.file_plans:
            for item in fp.changed_originals:
                if len(changed_samples) < 25:
                    changed_samples.append({
                        "file": fp.full_name,
                        "key": item["key"],
                        "old_original": item["old_original"],
                        "new_original": item["new_original"],
                        "old_translation": item["old_translation"],
                        "old_stage": item["old_stage"],
                    })
            for k, m in fp.migrated.items():
                if len(migrated_samples) < 25:
                    migrated_samples.append({
                        "file": fp.full_name,
                        "key": k,
                        "original": m["original"],
                        "translation": m["translation"],
                        "stage": m["stage"],
                        "source": m["source"],
                    })
            for a in fp.ambiguous:
                if len(ambiguous_samples) < 25:
                    ambiguous_samples.append({"file": fp.full_name, **a})
            if fp.action in ("update", "remove") and fp.removed_keys:
                will_del = (fp.action == "update" and self.mode == "sync") or (
                    fp.action == "remove" and self.delete_removed_files
                )
                for rk in fp.removed_keys:
                    if len(removed_samples) < 25:
                        removed_samples.append({
                            "file": fp.full_name,
                            "key": rk,
                            "will_delete": will_del,
                        })

        # 按重要性排序：需要操作的文件靠前，unchanged 靠后
        order = {"create": 0, "update": 1, "remove": 2, "unchanged": 3}
        files_out = sorted(
            (fp.summary_dict() for fp in self.file_plans),
            key=lambda x: (order.get(x["action"], 9), x["full_name"]),
        )
        destructive = (
            (self.mode == "sync" and totals["strings_removed"] > 0)
            or (self.delete_removed_files and totals["files_removed"] > 0)
        )
        return {
            "ok": True,
            "dry_run": True,
            "extraction_id": self.extraction_id,
            "mode": self.mode,
            "layout": self.layout,
            "path": self.path_prefix,
            "scope_dir": self.scope_dir,
            "include_subdirs": self.include_subdirs,
            "only_files": list(self.only_files),
            "skipped_out_of_scope_files": self.skipped_out_of_scope_files,
            "file_id": self.file_id,
            "migrate_translations": self.migrate_translations,
            "migrated_stage": self.migrated_stage,
            "original_change_policy": self.original_change_policy,
            "delete_removed_files": self.delete_removed_files,
            "destructive": destructive,
            "perf": dict(self.perf),
            "current_version": {
                "game_version": self.project.game_version,
                "project_version": self.project.project_version,
            },
            "detected_version": self.detected_version,
            "totals": totals,
            "skipped_ungrouped": self.skipped_ungrouped,
            "files": files_out[:120],
            "files_total": len(files_out),
            "samples": {
                "changed_originals": changed_samples,
                "migrated": migrated_samples,
                "ambiguous": ambiguous_samples,
                "removed": removed_samples,
            },
            "warnings": list(self.warnings),
            "suggested_prefix": dict(self.suggested_prefix),
            "validation": self.validation["stats"],
        }


def _fetch_bulk_project_strings(
    client: ParaTranzClient,
    need_count: int,
    *,
    cancel_check: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[int, list[StringItem]] | None:
    """尝试通过 `GET /projects/{id}/strings` 并发分页一次性拉全项目词条并按 `file_id` 分桶。

    大项目（数千小文件）下比逐文件 `get_file_strings` 少 8~80 倍请求数。
    若探测页缺少 `pageCount` / `file_id`、实际总页数不比逐文件少、或翻页返回重复 ID，
    返回 `None` 让上层无损回退到逐文件拉取。
    """
    if cancel_check and cancel_check():
        raise RuntimeError("版本同步在读取平台现状阶段已取消")
    first_rows, meta = client.page_strings(page=1, page_size=500)
    page_count_raw = meta.get("pageCount")
    if page_count_raw is None:
        return None
    page_count = int(page_count_raw)
    if first_rows and any(s.file_id is None for s in first_rows):
        return None
    if page_count <= 0:
        return {}
    # 已经花了 1 次请求，如果剩余页数并不比逐文件少，直接回退逐文件拉取
    if (page_count - 1) >= need_count:
        return None

    by_fid: dict[int, list[StringItem]] = {}
    seen_ids: set[int] = set()
    for s in first_rows:
        if s.id in seen_ids:
            continue
        seen_ids.add(s.id)
        if s.file_id is not None:
            by_fid.setdefault(int(s.file_id), []).append(s)

    if page_count == 1:
        return by_fid

    if log:
        log(f"启用全量并发分页拉取平台词条（共 {page_count} 页，相比逐文件拉取 {need_count} 次大幅提速）…")

    pages = list(range(2, page_count + 1))
    workers = max(1, min(8, len(pages)))
    done_pages = 1
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(client.page_strings, page=p, page_size=500): p for p in pages}
        for fut in as_completed(futs):
            if cancel_check and cancel_check():
                for pending in futs:
                    pending.cancel()
                raise RuntimeError("版本同步在读取平台现状阶段已取消")
            rows, _ = fut.result()
            if rows:
                fresh = [s for s in rows if s.id not in seen_ids]
                if not fresh:
                    # 平台翻页异常（反复回同一页），安全中止并回退逐文件拉取
                    for pending in futs:
                        pending.cancel()
                    return None
                for s in fresh:
                    if s.file_id is None:
                        for pending in futs:
                            pending.cancel()
                        return None
                    seen_ids.add(s.id)
                    by_fid.setdefault(int(s.file_id), []).append(s)
            done_pages += 1
            if log and (done_pages == page_count or done_pages % 25 == 0):
                log(f"已批量读取平台词条 {done_pages}/{page_count} 页…")
    return by_fid


def fetch_files_strings(
    client: ParaTranzClient,
    file_ids: list[int],
    *,
    platform_files: list[FileItem] | None = None,
    use_cache: bool = True,
    cancel_check: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> tuple[dict[int, list[StringItem]], dict[str, Any]]:
    """智能拉取一批平台文件的全量词条（快照缓存 + 自适应批量分页 / 并发逐文件）。

    单文件拉取失败必须上抛，绝不能当成「0 条词条」继续对比（那会把整个文件误判为全新）。
    """
    uniq = list(dict.fromkeys(int(fid) for fid in file_ids))
    perf: dict[str, Any] = {
        "requested_files": len(uniq),
        "cache_hits": 0,
        "fetched_files": 0,
        "fetch_strategy": "none",
    }
    if not uniq:
        return {}, perf

    pf_by_id: dict[int, FileItem] = {int(f.id): f for f in (platform_files or [])}
    cache = _cache_for_client(client) if use_cache else None
    now = time.monotonic()

    out: dict[int, list[StringItem]] = {}
    missing: list[int] = []
    for fid in uniq:
        pf = pf_by_id.get(fid)
        if cache is not None and pf is not None:
            hit = cache.get(fid, _file_fingerprint(pf), now=now)
            if hit is not None:
                out[fid] = hit
                perf["cache_hits"] += 1
                continue
        missing.append(fid)

    if not missing:
        perf["fetch_strategy"] = "cache"
        if log:
            log(f"命中平台快照缓存（{perf['cache_hits']} 个文件状态未变，免重复拉取）")
        return out, perf

    # 判断是否探测全量并发分页：仅花 1 次请求探测真实 pageCount，若总页数明显少于逐文件数即启用，否则无损回退
    total_proj_strings = sum(max(0, int(f.total or 0)) for f in (platform_files or []))
    est_500_pages = max(1, (total_proj_strings + 499) // 500) if total_proj_strings > 0 else 0
    if len(missing) >= 12 and total_proj_strings > 0 and len(missing) > est_500_pages + 2:
        bulk = _fetch_bulk_project_strings(
            client,
            len(missing),
            cancel_check=cancel_check,
            log=log,
        )
        if bulk is not None:
            perf["fetch_strategy"] = "bulk_pages"
            perf["fetched_files"] = len(missing)
            for fid in missing:
                out[fid] = bulk.get(fid, [])
            if cache is not None and platform_files:
                cache_now = time.monotonic()
                cache.put_many(
                    [(int(pf.id), _file_fingerprint(pf), bulk.get(int(pf.id), [])) for pf in platform_files],
                    now=cache_now,
                )
            return out, perf

    perf["fetch_strategy"] = "per_file"
    perf["fetched_files"] = len(missing)
    workers = max(1, min(8, len(missing)))
    fetched_pairs: list[tuple[int, tuple[Any, ...], list[StringItem]]] = []

    if workers == 1:
        for fid in missing:
            if cancel_check and cancel_check():
                raise RuntimeError("版本同步在读取平台现状阶段已取消")
            rows = client.get_file_strings(fid)
            out[fid] = rows
            pf = pf_by_id.get(fid)
            if cache is not None and pf is not None:
                fetched_pairs.append((fid, _file_fingerprint(pf), rows))
    else:
        done = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {pool.submit(client.get_file_strings, fid): fid for fid in missing}
            for fut in as_completed(futs):
                if cancel_check and cancel_check():
                    for pending in futs:
                        pending.cancel()
                    raise RuntimeError("版本同步在读取平台现状阶段已取消")
                fid = futs[fut]
                rows = fut.result()
                out[fid] = rows
                pf = pf_by_id.get(fid)
                if cache is not None and pf is not None:
                    fetched_pairs.append((fid, _file_fingerprint(pf), rows))
                done += 1
                if log and (done == len(missing) or done % 25 == 0):
                    log(f"已读取平台文件词条 {done}/{len(missing)}…")

    if cache is not None and fetched_pairs:
        cache.put_many(fetched_pairs, now=time.monotonic())
    return out, perf


def plan_version_sync(
    client: ParaTranzClient,
    state_dir: Path,
    extraction_id: str,
    *,
    mirror: LocalMirror | None = None,
    mode: str = "incremental",
    layout: str = "mirror",
    path: str = "",
    scope_dir: str = "",
    include_subdirs: bool = True,
    only_files: Any = None,
    file_id: int | None = None,
    migrate_translations: str = "cross_file",
    migrated_stage: str = "preserve",
    original_change_policy: str = "keep_disputed",
    delete_removed_files: bool = False,
    force: bool = False,
    use_cache: bool = True,
    cancel_check: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> SyncPlan:
    """分析新版提取结果与 ParaTranz 平台现状的精确差异与译文迁移计划（纯只读）。"""
    t0 = time.monotonic()
    opts = validate_sync_options(
        mode=mode,
        layout=layout,
        path=path,
        scope_dir=scope_dir,
        include_subdirs=include_subdirs,
        only_files=only_files,
        file_id=file_id,
        migrate_translations=migrate_translations,
        migrated_stage=migrated_stage,
        original_change_policy=original_change_policy,
    )
    mode = opts["mode"]
    layout = opts["layout"]
    base_prefix = opts["path_prefix"]
    scope_dir = opts["scope_dir"]
    include_subdirs = opts["include_subdirs"]
    only_list: list[str] = opts["only_files"]
    file_id = opts["file_id"]
    migrate_translations = opts["migrate_translations"]
    migrated_stage = opts["migrated_stage"]
    original_change_policy = opts["original_change_policy"]

    if mirror is not None:
        if (layout != "mirror" or mode != "incremental" or delete_removed_files
                or migrate_translations != "off" or scope_dir or only_list or file_id):
            raise ValueError("五字段镜像只支持按文件增量同步，禁止删除或猜测迁移")
        report = {"stats": {"files": len(mirror.tables),
                            "entries": sum(map(len, mirror.tables.values())), "error_count": 0}}
        detected_ver = {}
    else:
        meta, raw_entries = load_completed(state_dir, extraction_id)
        report = validate(raw_entries)
        if report["errors"] and not force:
            raise ValueError(
                f"提取结果校验有 {report['stats']['error_count']} 个错误，先修复或勾选强制同步"
            )
        merged, _ = normalize(raw_entries)
        if not merged:
            raise ValueError("提取结果归并后为空，无法同步")

        detected_ver = detect_game_version(meta.get("game_dir"))
    project = client.get_project()
    platform_files = client.list_files()
    by_name: dict[str, FileItem] = {_norm_platform_path(f.name): f for f in platform_files}

    # 目标文件映射：full_name -> {source_rel, target_dir, filename, entries, platform_file}
    targets: dict[str, dict[str, Any]] = {}
    removed_platform_files: list[FileItem] = []
    skipped_ungrouped = 0
    skipped_out_of_scope_files = 0
    warnings: list[str] = []
    suggested_prefix: dict[str, Any] = {}

    if mirror is not None:
        targets, skipped = mirror.targets(base_prefix, platform_files)
        skipped_out_of_scope_files = len(skipped)
        if skipped:
            warnings.append(f"仅新建，跳过已有文件 {len(skipped)} 个，例如 {skipped[:5]}")
    elif layout == "single":
        if not file_id:
            raise ValueError("单文件同步模式必须指定目标 file_id")
        target_f = next((f for f in platform_files if f.id == int(file_id)), None)
        if target_f is None:
            raise ValueError(f"平台不存在目标文件 file_id={file_id}")
        norm_name = _norm_platform_path(target_f.name)
        targets[norm_name] = {
            "source_rel": norm_name,
            "target_dir": "",
            "filename": _upload_filename(norm_name),
            "entries": merged,
            "platform_file": target_f,
        }
    else:
        buckets, ungrouped = group_entries_by_file(merged)
        skipped_ungrouped = len(ungrouped)
        if not buckets:
            raise ValueError("没有任何带合法相对路径（<rel>::<locator>）的词条可供 1:1 镜像同步")

        def _collect_mirror_targets(
            eff_prefix: str, eff_scope: str
        ) -> tuple[dict[str, dict[str, Any]], int]:
            tmap: dict[str, dict[str, Any]] = {}
            skipped = 0
            local_filter = bool(eff_scope or not include_subdirs or only_list)
            for rel, rows in buckets.items():
                if not rows:
                    continue
                p_obj = Path(rel)
                rel_dir = "" if p_obj.parent.as_posix() in ("", ".") else p_obj.parent.as_posix()
                fname = f"{p_obj.name}.json"
                rel_platform = f"{rel_dir}/{fname}" if rel_dir else fname
                target_dir = "/".join(seg for seg in (eff_prefix, rel_dir) if seg)
                full_name = f"{target_dir}/{fname}" if target_dir else fname
                source_full = f"{eff_prefix}/{rel}" if eff_prefix else rel
                if local_filter:
                    if not _in_scope(rel, eff_scope, include_subdirs) or not _matches_only_files(
                        rel,
                        rel_platform,
                        only_list,
                        include_subdirs=include_subdirs,
                        extra_paths=(source_full, full_name),
                    ):
                        skipped += 1
                        continue
                tmap[full_name] = {
                    "source_rel": rel,
                    "target_dir": target_dir,
                    "filename": fname,
                    "entries": rows,
                    "platform_file": by_name.get(full_name),
                }
            return tmap, skipped

        eff_prefix = base_prefix
        eff_scope = scope_dir
        targets, skipped_out_of_scope_files = _collect_mirror_targets(eff_prefix, eff_scope)

        # 场景 A：同时填写了 path 与 scope_dir，且 scope_dir 是以平台完整坐标给出的（如 path=js/core, scope_dir=js/core）
        # 当提取相对路径不含该前缀导致 0 命中时，把 scope_dir 归约为前缀内相对目录，避免两者互相抵消。
        if not targets and eff_prefix and eff_scope and (
            eff_scope == eff_prefix or eff_scope.startswith(eff_prefix + "/")
        ):
            rel_scope = eff_scope[len(eff_prefix) :].lstrip("/")
            cand_targets, cand_skipped = _collect_mirror_targets(eff_prefix, rel_scope)
            if cand_targets:
                eff_scope = rel_scope
                targets, skipped_out_of_scope_files = cand_targets, cand_skipped

        # 场景 B：提取器针对游戏子目录运行（产出裸相对路径如 ui.json），用户将平台目录（如 js/core）
        # 填进 scope_dir 而将 path 留空，导致提取文件 0 命中且把平台旧文件全部误判为「已移除」。
        # 仅当拼上 scope_dir 前缀后确实命中平台既有同名文件时，自动对齐平台前缀并显式留痕提示。
        if not targets and not eff_prefix and eff_scope:
            cand_targets, cand_skipped = _collect_mirror_targets(eff_scope, "")
            matched_existing = sum(
                1 for spec in cand_targets.values() if spec["platform_file"] is not None
            )
            if matched_existing > 0:
                eff_prefix = eff_scope
                eff_scope = ""
                targets, skipped_out_of_scope_files = cand_targets, cand_skipped
                msg = (
                    f"提取结果不含「{eff_prefix}/」目录前缀，已自动将平台目标目录前缀对齐为「{eff_prefix}」"
                    f"（匹配平台 {matched_existing}/{len(targets)} 个既有文件）"
                )
                warnings.append(msg)
                if log:
                    log(msg)

        base_prefix = eff_prefix
        has_scope_filter = bool(eff_scope or not include_subdirs or only_list)

        for pf in platform_files:
            pnorm = _norm_platform_path(pf.name)
            if not _in_prefix(pnorm, eff_prefix) or pnorm in targets:
                continue
            p_rel = (
                pnorm[len(eff_prefix) + 1 :]
                if (eff_prefix and pnorm.startswith(eff_prefix + "/"))
                else pnorm
            )
            if has_scope_filter:
                src_guess = p_rel[:-5] if p_rel.lower().endswith(".json") else p_rel
                src_full_guess = pnorm[:-5] if pnorm.lower().endswith(".json") else pnorm
                if not _in_scope(p_rel, eff_scope, include_subdirs) or not _matches_only_files(
                    src_guess,
                    p_rel,
                    only_list,
                    include_subdirs=include_subdirs,
                    extra_paths=(src_full_guess, pnorm),
                ):
                    continue
            removed_platform_files.append(pf)

        if has_scope_filter and not targets and not removed_platform_files:
            scope_desc = scope_dir or "(根目录)"
            raise ValueError(
                f"当前同步范围（目录={scope_desc}，包含子目录={'是' if include_subdirs else '否'}）"
                "内没有匹配到任何提取文件或平台文件，请检查范围设置"
            )

        # 高危防呆告警：0 个提取文件命中范围，却将多个平台旧文件判为已移除
        if not targets and removed_platform_files and skipped_out_of_scope_files > 0:
            warn_msg = (
                f"警告：当前范围内有 0 个提取文件命中（{skipped_out_of_scope_files} 个提取文件被跳过），"
                f"但有 {len(removed_platform_files)} 个平台旧文件被标为已移除；"
                "请检查提取结果路径与「平台目标目录前缀」是否一致"
            )
            warnings.append(warn_msg)
            if log:
                log(warn_msg)

        # 前缀失配提示：path 为空且全部提取文件在平台根均未命中，但平台存在唯一同名目录前缀
        if not eff_prefix and targets and all(spec["platform_file"] is None for spec in targets.values()):
            hint = infer_platform_prefix(buckets, platform_files)
            if hint.get("prefix"):
                suggested_prefix = hint
                warn_msg = (
                    f"提示：本次提取的 {hint['matched']}/{hint['total']} 个文件在平台根目录未找到，"
                    f"但与平台目录「{hint['prefix']}」下的既有文件同名；建议将「平台目标目录前缀」"
                    f"设为「{hint['prefix']}」以增量更新而非新建/丢弃旧文件"
                )
                warnings.append(warn_msg)
                if log:
                    log(warn_msg)

    # 先按平台文件字节哈希快筛完全未变的文件（零网络拉取）
    hash_skipped_names: set[str] = set()
    need_fetch_ids: list[int] = []
    for full_name, spec in targets.items():
        pf = spec["platform_file"]
        if pf is None:
            continue
        if mirror is None and _hash_matches_file(pf, spec["entries"]):
            hash_skipped_names.add(full_name)
        else:
            need_fetch_ids.append(pf.id)

    if removed_platform_files and (migrate_translations == "cross_file" or delete_removed_files):
        need_fetch_ids.extend(pf.id for pf in removed_platform_files)

    if log and (need_fetch_ids or hash_skipped_names):
        parts = []
        if hash_skipped_names:
            parts.append(f"哈希快筛跳过 {len(hash_skipped_names)} 个未变文件")
        if need_fetch_ids:
            parts.append(f"需核对 {len(need_fetch_ids)} 个平台文件")
        if skipped_out_of_scope_files:
            parts.append(f"范围外跳过 {skipped_out_of_scope_files} 个提取文件")
        log("差异分析准备：" + "，".join(parts) + "…")

    existing_by_fid, fetch_perf = fetch_files_strings(
        client,
        need_fetch_ids,
        platform_files=platform_files,
        use_cache=use_cache,
        cancel_check=cancel_check,
        log=log,
    )

    # 第一遍：按文件拆出新增/消失/原文变化/上下文变化，同时构建迁移池与 TM 备份池
    cross_removed_donors = _DonorIndex()
    per_file_removed_donors: dict[str, _DonorIndex] = {}
    per_file_surviving_donors: dict[str, _DonorIndex] = {}
    tm_backup_seen: set[tuple[str, str]] = set()
    tm_backup_rows: list[tuple[str, str, float]] = []

    def _queue_tm_backup(s: StringItem) -> None:
        if not _eligible_donor(s):
            return
        pair = (s.original.strip(), s.translation.strip())
        if pair in tm_backup_seen:
            return
        tm_backup_seen.add(pair)
        q = 0.95 if int(s.stage) >= 5 else (0.85 if int(s.stage) >= 3 else 0.7)
        tm_backup_rows.append((s.original, s.translation, q))

    file_plans: list[FileSyncPlan] = []
    # 记录每个新建/更新文件里待迁移的新增词条列表
    pending_migration_targets: list[tuple[FileSyncPlan, list[dict[str, Any]]]] = []

    for full_name, spec in sorted(targets.items()):
        pf: FileItem | None = spec["platform_file"]
        entries: list[dict[str, Any]] = spec["entries"]
        if pf is None:
            fp = FileSyncPlan(
                action="create",
                full_name=full_name,
                source_rel=spec["source_rel"],
                target_dir=spec["target_dir"],
                filename=spec["filename"],
                entries=entries,
                added_keys=[e["key"] for e in entries],
            )
            file_plans.append(fp)
            pending_migration_targets.append((fp, entries))
            continue

        if full_name in hash_skipped_names:
            file_plans.append(
                FileSyncPlan(
                    action="unchanged",
                    full_name=full_name,
                    source_rel=spec["source_rel"],
                    target_dir=spec["target_dir"],
                    filename=_upload_filename(pf.name),
                    file_id=pf.id,
                    entries=entries,
                    unchanged_keys=len(entries),
                    existing_count=len(entries),
                )
            )
            continue

        old_rows = existing_by_fid.get(pf.id, [])
        if mirror is not None:
            platform_rows(old_rows, full_name, pf.id, pf.total)
        old_by_key: dict[str, StringItem] = {s.key: s for s in old_rows}
        new_by_key: dict[str, dict[str, Any]] = {e["key"]: e for e in entries}

        added_entries: list[dict[str, Any]] = []
        changed_originals: list[dict[str, Any]] = []
        changed_contexts = 0
        unchanged_keys = 0
        surv_idx = _DonorIndex()
        rem_idx = _DonorIndex()

        for e in entries:
            k = e["key"]
            old = old_by_key.get(k)
            if old is None:
                added_entries.append(e)
                continue
            if _eligible_donor(old):
                surv_idx.add(old.original, old.translation, int(old.stage))
            if mirror is not None:
                # 只给新增 key 传入本地译文。旧 key 的人工校对结果始终由平台管理。
                e = {**e, "translation": "", "stage": 0}
                new_by_key[k] = e
            changed = (old.original != e["original"] if mirror is not None
                       else _norm_text(old.original) != _norm_text(e["original"]))
            if changed:
                changed_originals.append({
                    "id": old.id,
                    "key": k,
                    "old_original": old.original or "",
                    "new_original": e["original"],
                    "old_translation": old.translation or "",
                    "old_stage": int(old.stage),
                    "had_translation": bool((old.translation or "").strip()) or int(old.stage) >= 1,
                })
                _queue_tm_backup(old)
            else:
                old_ctx, new_ctx = old.context or "", e.get("context") or ""
                if mirror is None:
                    old_ctx, new_ctx = old_ctx.strip(), new_ctx.strip()
                if new_ctx and new_ctx != old_ctx:
                    changed_contexts += 1
                else:
                    unchanged_keys += 1

        removed_keys: list[str] = []
        removed_ids: list[int] = []
        removed_translated = 0
        for old in old_rows:
            if old.key not in new_by_key:
                removed_keys.append(old.key)
                removed_ids.append(old.id)
                if (old.translation or "").strip():
                    removed_translated += 1
                if _eligible_donor(old):
                    rem_idx.add(old.original, old.translation, int(old.stage))
                    cross_removed_donors.add(old.original, old.translation, int(old.stage))
                if mode == "sync":
                    _queue_tm_backup(old)

        per_file_removed_donors[full_name] = rem_idx
        per_file_surviving_donors[full_name] = surv_idx

        has_changes = bool(
            added_entries
            or changed_originals
            or changed_contexts
            or (mode == "sync" and removed_keys)
        )
        if mirror is not None:
            entries = list(new_by_key.values())
        fp = FileSyncPlan(
            action="update" if has_changes else "unchanged",
            full_name=full_name,
            source_rel=spec["source_rel"],
            target_dir=spec["target_dir"],
            filename=_upload_filename(pf.name),
            file_id=pf.id,
            entries=entries,
            added_keys=[e["key"] for e in added_entries],
            removed_keys=removed_keys,
            removed_ids=removed_ids,
            removed_translated=removed_translated,
            changed_originals=changed_originals,
            changed_contexts=changed_contexts,
            unchanged_keys=unchanged_keys,
            existing_count=len(old_rows),
        )
        file_plans.append(fp)
        if added_entries:
            pending_migration_targets.append((fp, added_entries))

    # 已移除的平台文件：收集跨文件迁移来源与 TM 备份
    for pf in sorted(removed_platform_files, key=lambda x: _norm_platform_path(x.name)):
        pnorm = _norm_platform_path(pf.name)
        old_rows = existing_by_fid.get(pf.id, [])
        rem_tr = 0
        for old in old_rows:
            if (old.translation or "").strip():
                rem_tr += 1
            if _eligible_donor(old):
                cross_removed_donors.add(old.original, old.translation, int(old.stage))
            if delete_removed_files:
                _queue_tm_backup(old)
        file_plans.append(
            FileSyncPlan(
                action="remove",
                full_name=pnorm,
                file_id=pf.id,
                removed_keys=[s.key for s in old_rows],
                removed_ids=[s.id for s in old_rows],
                removed_translated=rem_tr,
                existing_count=len(old_rows) if old_rows else pf.total,
            )
        )

    # 第二遍：对所有新增词条执行确定性无损译文迁移（绝不猜测多译文歧义）
    if mirror is not None:
        # 更新文件接口可能只插入原文。复用回读和空译文保护回填已有草稿。
        for fp, new_entries in pending_migration_targets:
            if fp.action == "update":
                fp.migrated = {e["key"]: {**e, "source": "local"}
                               for e in new_entries if e["translation"] or e["stage"]}
    elif migrate_translations != "off":
        for fp, new_entries in pending_migration_targets:
            same_rem = per_file_removed_donors.get(fp.full_name)
            same_surv = per_file_surviving_donors.get(fp.full_name)
            for e in new_entries:
                orig = e["original"]
                tiers: list[tuple[str, _DonorIndex | None]] = [("same_file_removed", same_rem)]
                if migrate_translations == "cross_file":
                    tiers.append(("cross_file_removed", cross_removed_donors))
                tiers.append(("same_file_existing", same_surv))

                for source_label, idx in tiers:
                    if idx is None:
                        continue
                    status, hit = idx.lookup(orig)
                    if status == "ambiguous":
                        fp.ambiguous.append({
                            "key": e["key"],
                            "original": orig,
                            "source": source_label,
                        })
                        break
                    if status == "hit" and hit is not None:
                        tr, donor_stage = hit
                        fp.migrated[e["key"]] = {
                            "original": orig,
                            "translation": tr,
                            "stage": _target_migrated_stage(donor_stage, migrated_stage),
                            "source": source_label,
                        }
                        break

    plan_elapsed = round(time.monotonic() - t0, 2)
    perf_summary = {
        **fetch_perf,
        "hash_skipped": len(hash_skipped_names),
        "elapsed_seconds": plan_elapsed,
    }
    return SyncPlan(
        extraction_id=extraction_id,
        mode=mode,
        layout=layout,
        path_prefix=base_prefix,
        scope_dir=scope_dir,
        include_subdirs=include_subdirs,
        only_files=only_list,
        skipped_out_of_scope_files=skipped_out_of_scope_files,
        perf=perf_summary,
        file_id=int(file_id) if file_id else None,
        migrate_translations=migrate_translations,
        migrated_stage=migrated_stage,
        original_change_policy=original_change_policy,
        delete_removed_files=delete_removed_files,
        project=project,
        detected_version=detected_ver,
        validation=report,
        file_plans=file_plans,
        skipped_ungrouped=skipped_ungrouped,
        tm_backup_rows=tm_backup_rows,
        warnings=warnings,
        suggested_prefix=suggested_prefix,
    )


def execute_version_sync(
    client: ParaTranzClient,
    state_dir: Path,
    extraction_id: str,
    *,
    mirror: LocalMirror | None = None,
    store: Store | None = None,
    mode: str = "incremental",
    layout: str = "mirror",
    path: str = "",
    scope_dir: str = "",
    include_subdirs: bool = True,
    only_files: Any = None,
    file_id: int | None = None,
    migrate_translations: str = "cross_file",
    migrated_stage: str = "preserve",
    original_change_policy: str = "keep_disputed",
    delete_removed_files: bool = False,
    game_version: str | None = None,
    project_version: str | None = None,
    force: bool = False,
    use_cache: bool = True,
    dry_run: bool = True,
    cancel_check: Callable[[], bool] | None = None,
    log: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """执行（或预览）游戏版本更新的增/减量同步与版本号更新。"""
    def _log(msg: str, level: str = "info") -> None:
        if log:
            log(msg, level)

    t0 = time.monotonic()
    opts = validate_sync_options(
        mode=mode,
        layout=layout,
        path=path,
        scope_dir=scope_dir,
        include_subdirs=include_subdirs,
        only_files=only_files,
        file_id=file_id,
        migrate_translations=migrate_translations,
        migrated_stage=migrated_stage,
        original_change_policy=original_change_policy,
        game_version=game_version,
        project_version=project_version,
    )
    plan = plan_version_sync(
        client,
        state_dir,
        extraction_id,
        mirror=mirror,
        mode=opts["mode"],
        layout=opts["layout"],
        path=opts["path_prefix"],
        scope_dir=opts["scope_dir"],
        include_subdirs=opts["include_subdirs"],
        only_files=opts["only_files"],
        file_id=opts["file_id"],
        migrate_translations=opts["migrate_translations"],
        migrated_stage=opts["migrated_stage"],
        original_change_policy=opts["original_change_policy"],
        delete_removed_files=delete_removed_files,
        force=force,
        use_cache=use_cache,
        cancel_check=cancel_check,
        log=lambda m: _log(m, "info"),
    )
    totals = plan.totals()
    gv_clean = opts["game_version"]
    pv_clean = opts["project_version"]

    _log(
        f"版本同步计划（{plan.mode}/{plan.layout}）：新建文件 {totals['files_create']}，"
        f"更新文件 {totals['files_update']}，无变化 {totals['files_unchanged']}，"
        f"已移除文件 {totals['files_removed']}；词条新增 {totals['strings_added']}，"
        f"原文变更 {totals['strings_changed_original']}，消失 {totals['strings_removed']}，"
        f"可无损迁移译文 {totals['strings_migrated']}"
        + (f"，歧义跳过 {totals['strings_ambiguous']}" if totals["strings_ambiguous"] else "")
    )

    if dry_run:
        _log("演练模式：仅完成差异与迁移预演，未改动平台数据", "warn")
        prev = plan.as_preview()
        prev["planned_version_update"] = {
            "game_version": gv_clean,
            "project_version": pv_clean,
        }
        return prev

    # 1. 删减/变更前，强制把旧译文沉淀进本地 TM（绝不裸删）
    tm_backed_up = 0
    if store is not None and plan.tm_backup_rows:
        by_quality: dict[float, list[tuple[str, str]]] = {}
        for orig, tr, q in plan.tm_backup_rows:
            by_quality.setdefault(q, []).append((orig, tr))
        for q, pairs in by_quality.items():
            tm_backed_up += store.tm_add_many(
                pairs,
                project=client.project_id,
                origin="platform",
                quality=q,
            )
        _log(f"已将 {tm_backed_up} 条变更/删减词条的既有译文备份至本地 TM")

    created_files: list[dict[str, Any]] = []
    updated_files: list[dict[str, Any]] = []
    deleted_files: list[dict[str, Any]] = []
    failed_files: list[dict[str, str]] = []
    mutated_fids: list[int] = []
    migrated_written = 0
    original_policy_applied = 0
    strings_removed_actual = 0
    cancelled = False
    cancel_ev = threading.Event()
    res_lock = threading.Lock()

    def _is_cancelled() -> bool:
        if cancel_ev.is_set():
            return True
        if cancel_check and cancel_check():
            cancel_ev.set()
            return True
        return False

    # 2. 并发新建文件（5 字段数组直接带上无损迁移的译文与 stage，真实平台实测原生保留）
    to_create = [fp for fp in plan.file_plans if fp.action == "create"]
    if to_create:
        def _create_one(fp: FileSyncPlan) -> tuple[FileSyncPlan, FileItem | None, Exception | None, bool]:
            if _is_cancelled():
                return fp, None, None, True
            rows_payload = []
            for e in fp.entries:
                mig = fp.migrated.get(e["key"])
                if mig:
                    rows_payload.append({
                        **e,
                        "translation": mig["translation"],
                        "stage": mig["stage"],
                    })
                else:
                    rows_payload.append(e)
            blob = export_paratranz_array(rows_payload)
            try:
                fobj = client.create_file(fp.filename, blob, path=fp.target_dir)
                if mirror is not None:
                    if _norm_platform_path(fobj.name) != fp.full_name:
                        raise ValueError(f"新建文件路径不符 {fobj.name}")
                    rows = platform_rows(client.get_file_strings(fobj.id), fp.full_name,
                                         fobj.id, len(fp.entries))
                    if {r["key"]: r for r in rows} != {e["key"]: e for e in fp.entries}:
                        raise ValueError("新建文件五字段回读不一致，请核对平台")
                return fp, fobj, None, False
            except Exception as exc:  # noqa: BLE001 - 单文件失败记入报告，不阻断其余文件
                return fp, None, exc, False

        c_workers = max(1, min(6, len(to_create)))
        done_c = 0
        with ThreadPoolExecutor(max_workers=c_workers) as pool:
            futs = [pool.submit(_create_one, fp) for fp in to_create]
            for fut in as_completed(futs):
                fp, fobj, exc, was_cancelled = fut.result()
                if was_cancelled:
                    cancelled = True
                    continue
                done_c += 1
                if exc is not None:
                    failed_files.append({"file": fp.full_name, "action": "create", "error": str(exc)})
                    _log(f"新建文件失败 {fp.full_name}：{exc}", "error")
                elif fobj is not None:
                    mutated_fids.append(int(fobj.id))
                    created_files.append({
                        "id": fobj.id,
                        "name": fobj.name,
                        "entries": len(fp.entries),
                        "migrated": len(fp.migrated),
                    })
                    migrated_written += len(fp.migrated)
                    if done_c == 1 or done_c % 10 == 0 or done_c == len(to_create):
                        _log(
                            f"新建文件 {done_c}/{len(to_create)}：{fobj.name}"
                            f"（{len(fp.entries)} 条，迁移 {len(fp.migrated)} 条）"
                        )
        if cancelled:
            _log("收到取消信号，已停止后续新建文件", "warn")

    # 3. 并发更新共有文件（增/改/按模式减量 + 迁移回填 + 原文变更策略落地）
    to_update = [fp for fp in plan.file_plans if fp.action == "update"]
    inc_flag = plan.mode == "incremental"
    if to_update and not cancelled and not _is_cancelled():
        def _update_one(fp: FileSyncPlan) -> dict[str, Any]:
            if _is_cancelled():
                return {"cancelled": True, "fp": fp}
            assert fp.file_id is not None
            blob = export_paratranz_array(fp.entries)
            try:
                res = client.update_file_raw(
                    fp.file_id,
                    fp.filename,
                    blob,
                    incremental=inc_flag,
                    # 只要本文件存在计划内变更，强制 skip_hash=True，防止先 incremental 后 sync 被哈希短路
                    skip_hash=True,
                )
                rev = res.get("revision") or {}
                file_migrated = 0
                file_policy_edits = 0
                file_extra_deleted = 0

                # 需要回填迁移译文、应用原文变更策略、或在 sync 模式下核对删减时，回读该文件词条
                need_post = bool(
                    mirror is not None or fp.migrated
                    or (fp.changed_originals and plan.original_change_policy != "keep_untranslated")
                    or (plan.mode == "sync" and fp.removed_keys)
                )
                if need_post:
                    after_rows = client.get_file_strings(fp.file_id)
                    after_by_key = {s.key: s for s in after_rows}
                    if mirror is not None:
                        platform_rows(after_rows, fp.full_name, fp.file_id)
                        for e in fp.entries:
                            actual = after_by_key.get(e["key"])
                            if (not actual or actual.original != e["original"]
                                    or (e["context"] and actual.context != e["context"])):
                                raise ValueError(f"更新后原文或上下文不符 {e['key']!r}")
                    edits: list[dict[str, Any]] = []
                    ledger_entries: list[tuple[int, str, str]] = []

                    # 3a. 回填无损迁移的译文（仅写空译文/stage=0，绝不覆盖并发人工译文）
                    for k, mig in fp.migrated.items():
                        cur = after_by_key.get(k)
                        if cur is None:
                            continue
                        occupied = cur.translation if mirror is not None else (cur.translation or "").strip()
                        if occupied or int(cur.stage) != 0:
                            if mirror is not None and (cur.translation != mig["translation"]
                                                       or cur.stage != mig["stage"]):
                                raise ValueError(f"新增词条译文或阶段冲突，停止覆盖 {k!r}")
                            continue
                        edits.append({
                            "id": cur.id,
                            "translation": mig["translation"],
                            "stage": mig["stage"],
                        })
                        ledger_entries.append((cur.id, "migrated", f"{mig['source']}:{k}"))
                        file_migrated += 1

                    # 3b. 原文变更后的阶段/译文策略
                    if plan.original_change_policy != "keep_untranslated":
                        for ch in fp.changed_originals:
                            if not ch["had_translation"]:
                                continue
                            cur = after_by_key.get(ch["key"])
                            if cur is None:
                                continue
                            if mirror is not None and (cur.stage != 0 or cur.translation != ch["old_translation"]):
                                raise ValueError(f"平台译文已变化，停止覆盖 {cur.key!r}")
                            if plan.original_change_policy == "keep_disputed":
                                edits.append({
                                    "id": cur.id,
                                    "translation": ch["old_translation"],
                                    "stage": int(Stage.DISPUTED),
                                })
                                ledger_entries.append((cur.id, "orig_changed_disputed", ch["key"]))
                                file_policy_edits += 1
                            elif plan.original_change_policy == "reset_untranslated":
                                edits.append({
                                    "id": cur.id,
                                    "translation": "",
                                    "stage": int(Stage.UNTRANSLATED),
                                })
                                ledger_entries.append((cur.id, "orig_changed_reset", ch["key"]))
                                file_policy_edits += 1

                    if edits:
                        client.batch_edit_strings(edits)
                        if mirror is not None:
                            verified = {s.id: s for s in client.get_file_strings(fp.file_id)}
                            for edit in edits:
                                current = verified.get(edit["id"])
                                if (not current or current.translation != edit["translation"]
                                        or current.stage != edit["stage"]):
                                    raise ValueError(f"更新后译文或阶段不符 id={edit['id']}")
                        if store is not None:
                            for sid, act, det in ledger_entries:
                                store.ledger_mark(
                                    "version_sync",
                                    str(sid),
                                    act,
                                    det,
                                    replace=True,
                                    project=client.project_id,
                                    file_id=fp.file_id,
                                )

                    # 3c. sync 模式兜底：若平台 update_file 后仍有计划删除的旧 key 残留，显式批量删除
                    # 删减计数以回读实证为准（平台 revision.remove 在 incremental=true 时也可能报非零，不可轻信）
                    file_removed_actual = 0
                    if plan.mode == "sync" and fp.removed_keys:
                        removed_set = set(fp.removed_keys)
                        leftover_ids = [s.id for s in after_rows if s.key in removed_set]
                        if leftover_ids:
                            file_extra_deleted = client.batch_delete_strings(leftover_ids)
                        file_removed_actual = max(0, len(fp.removed_keys) - len(leftover_ids)) + file_extra_deleted
                else:
                    file_removed_actual = 0

                return {
                    "ok": True,
                    "fp": fp,
                    "record": {
                        "id": fp.file_id,
                        "name": fp.full_name,
                        "status": res.get("status"),
                        "added": len(fp.added_keys),
                        "changed_original": len(fp.changed_originals),
                        "removed": file_removed_actual,
                        "migrated": file_migrated,
                        "policy_edits": file_policy_edits,
                        "revision": rev,
                    },
                    "file_migrated": file_migrated,
                    "file_policy_edits": file_policy_edits,
                    "file_removed_actual": file_removed_actual,
                }
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "fp": fp, "error": str(exc)}

        u_workers = max(1, min(4, len(to_update)))
        done_u = 0
        with ThreadPoolExecutor(max_workers=u_workers) as pool:
            futs = [pool.submit(_update_one, fp) for fp in to_update]
            for fut in as_completed(futs):
                item = fut.result()
                fp = item["fp"]
                if item.get("cancelled"):
                    cancelled = True
                    continue
                done_u += 1
                if item.get("ok"):
                    with res_lock:
                        if fp.file_id is not None:
                            mutated_fids.append(int(fp.file_id))
                        updated_files.append(item["record"])
                        migrated_written += int(item["file_migrated"])
                        original_policy_applied += int(item["file_policy_edits"])
                        strings_removed_actual += int(item["file_removed_actual"])
                    if done_u == 1 or done_u % 10 == 0 or done_u == len(to_update):
                        _log(
                            f"更新文件 {done_u}/{len(to_update)}：{fp.full_name}"
                            f"（+{len(fp.added_keys)} / 改{len(fp.changed_originals)}"
                            + (f" / 删{len(fp.removed_keys)}" if plan.mode == "sync" and fp.removed_keys else "")
                            + (f" / 迁移{item['file_migrated']}" if item["file_migrated"] else "")
                            + "）"
                        )
                else:
                    with res_lock:
                        failed_files.append({"file": fp.full_name, "action": "update", "error": item["error"]})
                    _log(f"更新文件失败 {fp.full_name}：{item['error']}", "error")
        if cancelled:
            _log("收到取消信号，已停止后续更新文件", "warn")

    # 4. 并发删除已移除的平台文件（仅当用户显式开启 delete_removed_files）
    to_remove = [fp for fp in plan.file_plans if fp.action == "remove"]
    if plan.delete_removed_files and to_remove and not cancelled and not _is_cancelled():
        def _delete_one(fp: FileSyncPlan) -> tuple[FileSyncPlan, Exception | None, bool]:
            if _is_cancelled():
                return fp, None, True
            assert fp.file_id is not None
            try:
                client.delete_file(fp.file_id)
                return fp, None, False
            except Exception as exc:  # noqa: BLE001
                return fp, exc, False

        d_workers = max(1, min(4, len(to_remove)))
        done_d = 0
        with ThreadPoolExecutor(max_workers=d_workers) as pool:
            futs = [pool.submit(_delete_one, fp) for fp in to_remove]
            for fut in as_completed(futs):
                fp, exc, was_cancelled = fut.result()
                if was_cancelled:
                    cancelled = True
                    continue
                done_d += 1
                if exc is not None:
                    failed_files.append({"file": fp.full_name, "action": "delete", "error": str(exc)})
                    _log(f"删除文件失败 {fp.full_name}：{exc}", "error")
                else:
                    assert fp.file_id is not None
                    mutated_fids.append(int(fp.file_id))
                    deleted_files.append({
                        "id": fp.file_id,
                        "name": fp.full_name,
                        "strings": fp.existing_count,
                    })
                    strings_removed_actual += fp.existing_count
                    _log(f"已删除移除文件 {done_d}/{len(to_remove)}：{fp.full_name}（{fp.existing_count} 条）", "warn")
        if cancelled:
            _log("收到取消信号，已停止后续文件删除", "warn")

    # 写操作后立即失效受影响文件的快照缓存，避免紧接下一次预览读到旧状态
    if mutated_fids:
        invalidate_sync_cache(client, mutated_fids)

    if mirror is not None:
        refresh = [f["id"] for f in updated_files if f["migrated"] or f["policy_edits"]]
        if refresh:
            try:
                progress = client.sync_file_progress(refresh)
                if progress["synced"] != len(refresh):
                    plan.warnings.append(f"部分文件统计未刷新，请核对平台进度 {progress['failed']}")
            except Exception as exc:  # 已回读确认译文，统计刷新失败需单独提示
                plan.warnings.append(f"平台进度刷新失败 {exc}")

    # 5. 同步版本号：仅在全部文件无失败且未取消时才写入平台项目设置
    version_update: dict[str, Any] = {
        "updated": False,
        "before": {
            "game_version": plan.project.game_version,
            "project_version": plan.project.project_version,
        },
        "after": {
            "game_version": plan.project.game_version,
            "project_version": plan.project.project_version,
        },
        "skipped_reason": "",
    }
    if gv_clean is not None or pv_clean is not None:
        if failed_files or cancelled:
            reason = "同步过程存在失败文件或已被取消，为避免版本错标，已跳过版本号更新"
            version_update["skipped_reason"] = reason
            _log(reason, "warn")
        else:
            try:
                after_proj = client.update_project_version(
                    game_version=gv_clean,
                    project_version=pv_clean,
                )
                version_update["updated"] = True
                version_update["after"] = {
                    "game_version": after_proj.game_version,
                    "project_version": after_proj.project_version,
                }
                _log(
                    f"已更新平台项目版本：游戏版本={after_proj.game_version or '（空）'}，"
                    f"项目版本={after_proj.project_version or '（空）'}"
                )
            except Exception as exc:  # noqa: BLE001
                version_update["skipped_reason"] = f"版本号更新失败：{exc}"
                failed_files.append({"file": "(project_version)", "action": "version", "error": str(exc)})
                _log(f"更新项目版本号失败：{exc}", "error")

    elapsed = round(time.monotonic() - t0, 1)
    _log(
        f"版本同步完成（耗时 {elapsed}s）：新建 {len(created_files)}，更新 {len(updated_files)}，"
        f"删除文件 {len(deleted_files)}，无损迁移 {migrated_written} 条，"
        f"原文变更策略处理 {original_policy_applied} 条，失败 {len(failed_files)}",
        "info" if not failed_files else "warn",
    )

    return {
        "ok": not failed_files and not cancelled,
        "dry_run": False,
        "cancelled": cancelled,
        "extraction_id": extraction_id,
        "mode": plan.mode,
        "layout": plan.layout,
        "path": plan.path_prefix,
        "scope_dir": plan.scope_dir,
        "include_subdirs": plan.include_subdirs,
        "only_files": list(plan.only_files),
        "skipped_out_of_scope_files": plan.skipped_out_of_scope_files,
        "perf": dict(plan.perf),
        "file_id": plan.file_id,
        "migrate_translations": plan.migrate_translations,
        "migrated_stage": plan.migrated_stage,
        "original_change_policy": plan.original_change_policy,
        "delete_removed_files": plan.delete_removed_files,
        "totals": totals,
        "applied": {
            "files_created": len(created_files),
            "files_updated": len(updated_files),
            "files_deleted": len(deleted_files),
            "strings_migrated": migrated_written,
            "strings_original_policy": original_policy_applied,
            "strings_removed": strings_removed_actual,
            "tm_backed_up": tm_backed_up,
        },
        "version_update": version_update,
        "created_files": created_files[:100],
        "updated_files": updated_files[:100],
        "deleted_files": deleted_files[:100],
        "failed_files": failed_files[:50],
        "failed_count": len(failed_files),
        "warnings": list(plan.warnings),
        "suggested_prefix": dict(plan.suggested_prefix),
        "elapsed_seconds": elapsed,
    }
