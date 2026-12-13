"""平台高质量译文 → 本地 TM 同步预热。

为什么需要它：
- 本地 `agent.db` 默认只记录本机机翻（origin='mt', quality=0.6），如果项目已有大量人工校对
  或早期审校译文在 ParaTranz 上，本地 TM 里查不到这些高质量参照；
- 模糊 TM（FTS5 + 质量加权）需要高质量参考池作为锚点，否则只喂早期机翻容易风格漂移；
- 按 stage 分层赋权（5 已审核 0.98 > 3 已检查 0.92 > 1 已翻译 0.70），且写入前过占位符安全校验，
  绝不把占位符损坏的脏译文污染进本地 TM。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Sequence

from ..filematch import matches_any
from ..models import Stage
from ..qa import check_blocked_review_safety, check_placeholders

if TYPE_CHECKING:  # pragma: no cover
    from ..client import ParaTranzClient
    from ..store import Store

DEFAULT_TM_SYNC_MAX_ITEMS = 50000

# 按平台 stage 映射本地 TM 的 (origin, quality)
STAGE_TM_TIER: dict[int, tuple[str, float, str]] = {
    int(Stage.REVIEWED): ("platform_reviewed", 0.98, "reviewed"),
    int(Stage.CHECKED): ("platform_checked", 0.92, "checked"),
    int(Stage.TRANSLATED): ("platform_translated", 0.70, "translated"),
}


@dataclass
class TMSyncStats:
    min_stage: int = int(Stage.CHECKED)
    fetched: int = 0
    stored: int = 0
    would_store: int = 0
    skipped_empty: int = 0
    skipped_placeholder: int = 0
    skipped_stage: int = 0
    files_matched: int = 0
    files_unmatched: int = 0
    stages: dict[str, int] = field(
        default_factory=lambda: {"reviewed": 0, "checked": 0, "translated": 0}
    )
    tm_total: int = 0
    tm_verified: int = 0
    truncated: bool = False
    max_items: int = 0
    dry_run: bool = False
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "min_stage": self.min_stage,
            "fetched": self.fetched,
            "stored": self.stored,
            "would_store": self.would_store,
            "skipped_empty": self.skipped_empty,
            "skipped_placeholder": self.skipped_placeholder,
            "skipped_stage": self.skipped_stage,
            "files_matched": self.files_matched,
            "files_unmatched": self.files_unmatched,
            "stages": dict(self.stages),
            "tm_total": self.tm_total,
            "tm_verified": self.tm_verified,
            "truncated": self.truncated,
            "max_items": self.max_items,
            "dry_run": self.dry_run,
            "warnings": list(self.warnings),
        }


def sync_tm_from_platform(
    client: "ParaTranzClient",
    store: "Store",
    *,
    min_stage: int = int(Stage.CHECKED),
    files: Sequence[str] | None = None,
    max_items: int = DEFAULT_TM_SYNC_MAX_ITEMS,
    dry_run: bool = False,
    placeholder_mode: str = "safe",
    log: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> TMSyncStats:
    """将 ParaTranz 平台上达到门槛的译文同步进本地 TM（唯一实现）。

    - `min_stage` 仅允许 1（已翻译）/ 3（已检查，默认）/ 5（已审核）；
    - 按高阶段优先（5 → 3 → 1）拉取，避免同条冲突时被低阶段覆盖；
    - 写入前按 `placeholder_mode`（`safe` / `strict` / `off`）过滤坏译文；
    - 同步走 `store.tm_add_many`，自动同步 FTS5 索引且保证低质不会拉低既有高质记录。
    """
    st_min = int(min_stage)
    if st_min not in (int(Stage.TRANSLATED), int(Stage.CHECKED), int(Stage.REVIEWED)):
        raise ValueError("min_stage 只能是 1（已翻译）、3（已检查）或 5（已审核）")

    ph_mode = str(placeholder_mode or "safe").strip().lower()
    if ph_mode not in ("safe", "strict", "off"):
        raise ValueError("placeholder_mode 只能是 safe / strict / off")

    cap = max(1, int(max_items or DEFAULT_TM_SYNC_MAX_ITEMS))
    stats = TMSyncStats(min_stage=st_min, max_items=cap, dry_run=bool(dry_run))

    def _emit(msg: str) -> None:
        if log is not None:
            log(msg)

    file_ids: list[int] | None = None
    wanted = [str(x).strip() for x in (files or ()) if str(x).strip()]
    if wanted:
        all_files = client.list_files()
        file_ids = [f.id for f in all_files if matches_any(f.name, wanted)]
        stats.files_matched = len(file_ids)
        if not file_ids:
            stats.files_unmatched = 1
            stats.warnings.append("files 白名单未匹配到任何平台文件，本次未同步 TM")
            tm_info = store.tm_stats(project=client.project_id)
            stats.tm_total = tm_info["total"]
            stats.tm_verified = tm_info["verified"]
            return stats

    target_stages = [
        st for st in (int(Stage.REVIEWED), int(Stage.CHECKED), int(Stage.TRANSLATED))
        if st >= st_min
    ]
    _emit(
        f"开始从平台同步高质量 TM（门槛 stage>={st_min}，"
        f"{'限定 ' + str(len(file_ids)) + ' 个文件' if file_ids else '全项目'}，"
        f"上限 {cap} 条{'，演练模式' if dry_run else ''}）…"
    )

    seen_ids: set[int] = set()
    buckets: dict[int, list[tuple[str, str]]] = {st: [] for st in target_stages}
    cancelled = False

    for st in target_stages:
        if cancel_check is not None and cancel_check():
            cancelled = True
            break
        remaining = cap - stats.fetched
        if remaining <= 0:
            stats.truncated = True
            break
        stage_got = 0
        for s in client.iter_strings(
            file=file_ids,
            stage=Stage(st),
            page_size=500,
            max_items=remaining + 1,
        ):
            if cancel_check is not None and cancel_check():
                cancelled = True
                break
            if s.id in seen_ids:
                continue
            if stats.fetched >= cap:
                stats.truncated = True
                break
            seen_ids.add(s.id)
            stats.fetched += 1

            actual_st = int(s.stage)
            if actual_st < st_min or actual_st not in STAGE_TM_TIER:
                stats.skipped_stage += 1
                continue
            orig = (s.original or "").strip()
            tr = (s.translation or "").strip()
            if not orig or not tr:
                stats.skipped_empty += 1
                continue

            if ph_mode == "strict":
                if check_placeholders(s.original, s.translation):
                    stats.skipped_placeholder += 1
                    continue
            elif ph_mode == "safe":
                if check_blocked_review_safety(s.original, s.translation):
                    stats.skipped_placeholder += 1
                    continue

            buckets.setdefault(actual_st, []).append((s.original, s.translation))
            _, _, bucket_key = STAGE_TM_TIER[actual_st]
            stats.stages[bucket_key] = stats.stages.get(bucket_key, 0) + 1
            stage_got += 1

        if stage_got:
            _emit(f"stage={st} 拉取并校验通过 {stage_got} 条")

    if cancelled:
        stats.warnings.append("任务已取消，已收集到的部分未继续拉取")

    total_ready = sum(len(rows) for rows in buckets.values())
    if dry_run:
        stats.would_store = total_ready
        if total_ready:
            stats.warnings.append("演练模式：would_store 为预估写入条数，stored 恒为 0")
    else:
        for st in (int(Stage.REVIEWED), int(Stage.CHECKED), int(Stage.TRANSLATED)):
            rows = buckets.get(st) or []
            if not rows:
                continue
            origin, quality, _ = STAGE_TM_TIER[st]
            stats.stored += store.tm_add_many(
                rows,
                project=client.project_id,
                origin=origin,
                quality=quality,
            )

    if stats.truncated:
        stats.warnings.append(f"达到单次同步上限 {cap} 条，已截断；可按目录分批或调大 max_items 同步")

    tm_info = store.tm_stats(project=client.project_id)
    stats.tm_total = tm_info["total"]
    stats.tm_verified = tm_info["verified"]
    _emit(
        f"TM 同步完成：拉取 {stats.fetched} 条，"
        f"{'预计入库 ' + str(stats.would_store) if dry_run else '入库 ' + str(stats.stored)} 条"
        f"（跳过空译文 {stats.skipped_empty} / 占位符异常 {stats.skipped_placeholder}）；"
        f"当前项目本地 TM 共 {stats.tm_total} 条（高质 {stats.tm_verified} 条）"
    )
    return stats
