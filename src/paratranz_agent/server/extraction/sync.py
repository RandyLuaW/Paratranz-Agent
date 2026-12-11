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

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ...client import ParaTranzClient
from ...models import FileItem, ProjectInfo, Stage, StringItem
from ...store import Store
from .records import get_job, load_entries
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


def validate_sync_options(
    *,
    mode: str = "incremental",
    layout: str = "mirror",
    path: str = "",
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
    file_plans: list[FileSyncPlan] = field(default_factory=list)
    skipped_ungrouped: int = 0
    tm_backup_rows: list[tuple[str, str, float]] = field(default_factory=list)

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
            "file_id": self.file_id,
            "migrate_translations": self.migrate_translations,
            "migrated_stage": self.migrated_stage,
            "original_change_policy": self.original_change_policy,
            "delete_removed_files": self.delete_removed_files,
            "destructive": destructive,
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
            "validation": self.validation["stats"],
        }


def _fetch_files_strings(
    client: ParaTranzClient,
    file_ids: list[int],
    *,
    cancel_check: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[int, list[StringItem]]:
    """并发拉取一批平台文件的全量词条（受全局令牌桶限流保护）。

    单文件拉取失败必须上抛，绝不能当成「0 条词条」继续对比（那会把整个文件误判为全新）。
    """
    uniq = list(dict.fromkeys(int(fid) for fid in file_ids))
    if not uniq:
        return {}
    out: dict[int, list[StringItem]] = {}
    workers = max(1, min(6, len(uniq)))
    if workers == 1:
        for fid in uniq:
            if cancel_check and cancel_check():
                raise RuntimeError("版本同步在读取平台现状阶段已取消")
            out[fid] = client.get_file_strings(fid)
        return out

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(client.get_file_strings, fid): fid for fid in uniq}
        for fut in as_completed(futs):
            if cancel_check and cancel_check():
                for pending in futs:
                    pending.cancel()
                raise RuntimeError("版本同步在读取平台现状阶段已取消")
            fid = futs[fut]
            out[fid] = fut.result()
            done += 1
            if log and (done == len(uniq) or done % 25 == 0):
                log(f"已读取平台文件词条 {done}/{len(uniq)}…")
    return out


def plan_version_sync(
    client: ParaTranzClient,
    state_dir: Path,
    extraction_id: str,
    *,
    mode: str = "incremental",
    layout: str = "mirror",
    path: str = "",
    file_id: int | None = None,
    migrate_translations: str = "cross_file",
    migrated_stage: str = "preserve",
    original_change_policy: str = "keep_disputed",
    delete_removed_files: bool = False,
    force: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    log: Callable[[str], None] | None = None,
) -> SyncPlan:
    """分析新版提取结果与 ParaTranz 平台现状的精确差异与译文迁移计划（纯只读）。"""
    opts = validate_sync_options(
        mode=mode,
        layout=layout,
        path=path,
        file_id=file_id,
        migrate_translations=migrate_translations,
        migrated_stage=migrated_stage,
        original_change_policy=original_change_policy,
    )
    mode = opts["mode"]
    layout = opts["layout"]
    base_prefix = opts["path_prefix"]
    file_id = opts["file_id"]
    migrate_translations = opts["migrate_translations"]
    migrated_stage = opts["migrated_stage"]
    original_change_policy = opts["original_change_policy"]

    meta = get_job(state_dir, extraction_id)
    raw_entries = load_entries(state_dir, extraction_id)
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

    if layout == "single":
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
        for rel, rows in buckets.items():
            if not rows:
                continue
            p_obj = Path(rel)
            rel_dir = "" if p_obj.parent.as_posix() in ("", ".") else p_obj.parent.as_posix()
            target_dir = "/".join(seg for seg in (base_prefix, rel_dir) if seg)
            fname = f"{p_obj.name}.json"
            full_name = f"{target_dir}/{fname}" if target_dir else fname
            targets[full_name] = {
                "source_rel": rel,
                "target_dir": target_dir,
                "filename": fname,
                "entries": rows,
                "platform_file": by_name.get(full_name),
            }
        for pf in platform_files:
            pnorm = _norm_platform_path(pf.name)
            if _in_prefix(pnorm, base_prefix) and pnorm not in targets:
                removed_platform_files.append(pf)

    # 拉取需要比对或迁移/备份的平台文件词条
    need_fetch_ids: list[int] = [
        t["platform_file"].id for t in targets.values() if t["platform_file"] is not None
    ]
    if removed_platform_files and (migrate_translations == "cross_file" or delete_removed_files):
        need_fetch_ids.extend(pf.id for pf in removed_platform_files)

    if log and need_fetch_ids:
        log(f"正在读取 {len(need_fetch_ids)} 个平台文件的现有词条以计算差异…")
    existing_by_fid = _fetch_files_strings(
        client, need_fetch_ids, cancel_check=cancel_check, log=log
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

        old_rows = existing_by_fid.get(pf.id, [])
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
            if _norm_text(old.original) != _norm_text(e["original"]):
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
                old_ctx = (old.context or "").strip()
                new_ctx = (e.get("context") or "").strip()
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
    if migrate_translations != "off":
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

    return SyncPlan(
        extraction_id=extraction_id,
        mode=mode,
        layout=layout,
        path_prefix=base_prefix,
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
    )


def execute_version_sync(
    client: ParaTranzClient,
    state_dir: Path,
    extraction_id: str,
    *,
    store: Store | None = None,
    mode: str = "incremental",
    layout: str = "mirror",
    path: str = "",
    file_id: int | None = None,
    migrate_translations: str = "cross_file",
    migrated_stage: str = "preserve",
    original_change_policy: str = "keep_disputed",
    delete_removed_files: bool = False,
    game_version: str | None = None,
    project_version: str | None = None,
    force: bool = False,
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
        mode=opts["mode"],
        layout=opts["layout"],
        path=opts["path_prefix"],
        file_id=opts["file_id"],
        migrate_translations=opts["migrate_translations"],
        migrated_stage=opts["migrated_stage"],
        original_change_policy=opts["original_change_policy"],
        delete_removed_files=delete_removed_files,
        force=force,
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
    migrated_written = 0
    original_policy_applied = 0
    strings_removed_actual = 0
    cancelled = False

    # 2. 新建文件（5 字段数组直接带上无损迁移的译文与 stage，真实平台实测原生保留）
    to_create = [fp for fp in plan.file_plans if fp.action == "create"]
    for i, fp in enumerate(to_create, 1):
        if cancel_check and cancel_check():
            cancelled = True
            _log("收到取消信号，停止后续新建文件", "warn")
            break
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
            created_files.append({
                "id": fobj.id,
                "name": fobj.name,
                "entries": len(fp.entries),
                "migrated": len(fp.migrated),
            })
            migrated_written += len(fp.migrated)
            if i == 1 or i % 10 == 0 or i == len(to_create):
                _log(f"新建文件 {i}/{len(to_create)}：{fobj.name}（{len(fp.entries)} 条，迁移 {len(fp.migrated)} 条）")
        except Exception as exc:  # noqa: BLE001 - 单文件失败记入报告，不阻断其余文件
            failed_files.append({"file": fp.full_name, "action": "create", "error": str(exc)})
            _log(f"新建文件失败 {fp.full_name}：{exc}", "error")

    # 3. 更新共有文件（增/改/按模式减量 + 迁移回填 + 原文变更策略落地）
    to_update = [fp for fp in plan.file_plans if fp.action == "update"]
    inc_flag = plan.mode == "incremental"
    for i, fp in enumerate(to_update, 1):
        if cancel_check and cancel_check():
            cancelled = True
            _log("收到取消信号，停止后续更新文件", "warn")
            break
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
                fp.migrated
                or (fp.changed_originals and plan.original_change_policy != "keep_untranslated")
                or (plan.mode == "sync" and fp.removed_keys)
            )
            if need_post:
                after_rows = client.get_file_strings(fp.file_id)
                after_by_key = {s.key: s for s in after_rows}
                edits: list[dict[str, Any]] = []
                ledger_entries: list[tuple[int, str, str]] = []

                # 3a. 回填无损迁移的译文（仅写空译文/stage=0，绝不覆盖并发人工译文）
                for k, mig in fp.migrated.items():
                    cur = after_by_key.get(k)
                    if cur is None:
                        continue
                    if (cur.translation or "").strip() or int(cur.stage) != 0:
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
                    migrated_written += file_migrated
                    original_policy_applied += file_policy_edits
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
                    strings_removed_actual += file_removed_actual
            else:
                file_removed_actual = 0

            updated_files.append({
                "id": fp.file_id,
                "name": fp.full_name,
                "status": res.get("status"),
                "added": len(fp.added_keys),
                "changed_original": len(fp.changed_originals),
                "removed": file_removed_actual,
                "migrated": file_migrated,
                "policy_edits": file_policy_edits,
                "revision": rev,
            })
            if i == 1 or i % 10 == 0 or i == len(to_update):
                _log(
                    f"更新文件 {i}/{len(to_update)}：{fp.full_name}"
                    f"（+{len(fp.added_keys)} / 改{len(fp.changed_originals)}"
                    + (f" / 删{len(fp.removed_keys)}" if plan.mode == "sync" and fp.removed_keys else "")
                    + (f" / 迁移{file_migrated}" if file_migrated else "")
                    + "）"
                )
        except Exception as exc:  # noqa: BLE001
            failed_files.append({"file": fp.full_name, "action": "update", "error": str(exc)})
            _log(f"更新文件失败 {fp.full_name}：{exc}", "error")

    # 4. 删除已移除的平台文件（仅当用户显式开启 delete_removed_files）
    to_remove = [fp for fp in plan.file_plans if fp.action == "remove"]
    if plan.delete_removed_files and to_remove and not cancelled:
        for i, fp in enumerate(to_remove, 1):
            if cancel_check and cancel_check():
                cancelled = True
                _log("收到取消信号，停止后续文件删除", "warn")
                break
            assert fp.file_id is not None
            try:
                client.delete_file(fp.file_id)
                deleted_files.append({
                    "id": fp.file_id,
                    "name": fp.full_name,
                    "strings": fp.existing_count,
                })
                strings_removed_actual += fp.existing_count
                _log(f"已删除移除文件 {i}/{len(to_remove)}：{fp.full_name}（{fp.existing_count} 条）", "warn")
            except Exception as exc:  # noqa: BLE001
                failed_files.append({"file": fp.full_name, "action": "delete", "error": str(exc)})
                _log(f"删除文件失败 {fp.full_name}：{exc}", "error")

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
        "elapsed_seconds": elapsed,
    }
