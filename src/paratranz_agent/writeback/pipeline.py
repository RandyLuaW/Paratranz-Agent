"""回写流水线：平台确认译文 → 按 key 定位 → 校验原文 → 写回游戏文件。

**译文的来源**：平台项目里**经过 translate → review 流程确认过**的词条
（默认门槛 `min_stage=3`，即「已检查」；也可要求 5「已审核」），
用项目的 API Token 拉回本地，绝不使用未确认的机翻。

链路：

    extraction job（.ptz-state 里的 entries.jsonl + game_dir + 提取器参数）
            │  取 key / original / options
            ▼
    平台 GET /strings（按 stage 门槛过滤）──▶ {key: translation}
            │
            ▼
    按 `<rel>::<locator>` 分组 → 逐文件用对应写回器「手术式」替换
            │
            ▼
    输出目录（默认 <game_dir>_cn，只放被改动的文件）  或  原地写 + 自动备份

三条安全线（同一个理由：**宁可少写，不可错写**）：
1. **原文校验**：文件里当前那段文本必须等于平台记录的原文，否则跳过并报 mismatched
   —— 游戏本体更新过之后，key 的行号/路径可能整体错位，硬写会毁数据；
2. **默认不原地改**：只把被改动的文件按相对路径输出到 `<game_dir>_cn`；
3. **原地改要显式授权 + 自动备份**：备份落在 **state 目录**（不能放进游戏目录，
   否则下次提取的 `**/*.json` 会把备份再扫一遍），并写 manifest 供还原。
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..client import _check_query_page, _check_query_total
from ..filematch import matches_any
from ..qa import (
    check_blocked_review_safety as qa_check_safe_placeholders,
    check_placeholders as qa_check_placeholders,
)
from .apply import apply_items, family_of_key
from .base import WriteItem, split_key

MIN_STAGE_ZH = {1: "已翻译", 2: "有疑问", 3: "已检查", 5: "已审核", 9: "已锁定"}

# 回写产出的两种形态
#   mirror：目标目录是**一份完整可跑的游戏**——不影响的文件原样复制过去，
#           被影响的文件直接写改写后的版本（不先复制再覆盖，省一遍 IO）
#   patch ：只放被影响的那几个文件（体积最小，适合先比对再合入）
WB_MODES = {"mirror": "整包镜像（完整可跑）", "patch": "仅改动文件"}

# 问题明细在报告摘要里最多留 50 条，避免把 SSE / last.json 撑爆；
# 完整结构化问题清单（含原文/译文/string_id）单独落盘到 writeback/<jid>/issues.json 供诊断 Agent 使用
MAX_DETAILS = 50
MAX_FULL_ISSUES = 2000
VALID_PLACEHOLDER_MODES = ("strict", "safe", "off")
# 默认与待复核安全硬护栏（qa.check_blocked_review_safety）对齐：
# 允许中文自然省略重复纯双花括号数据插值（如 {{girl.pronouns.subject}}），
# 仍严格拦截大小写错、多余占位符、控制流/格式标签丢失与空译文。
DEFAULT_PLACEHOLDER_MODE = "safe"


def normalize_placeholder_mode(raw: Any) -> str:
    """将 `check_placeholders` 入参归一为 `safe` / `strict` / `off`（向后兼容 bool）。"""
    if raw is None or raw is True:
        return DEFAULT_PLACEHOLDER_MODE
    if raw is False:
        return "off"
    if isinstance(raw, str):
        v = raw.strip().lower()
        if v in ("", "1", "true", "yes", "on", "safe", "semantic", "relaxed"):
            return "safe"
        if v == "strict":
            return "strict"
        if v in ("0", "false", "no", "off"):
            return "off"
    raise ValueError(f"非法的占位符校验模式：{raw!r}（可选 safe / strict / off）")

# 每复制多少个文件报一次进度（整包镜像可能是几万个文件）
COPY_LOG_EVERY = 500

# 每个 job 只保留最近几份备份。一次原地回写就是一份完整还原点，只增不减会把
# state 目录一路涨到几个 G（用户根本不会去清那个目录）。
BACKUP_KEEP = 5

# key 里的文件路径越界时的原因文案
BAD_REL_REASON = "key 里的文件路径不合法（绝对路径或含 ..）"


class WritebackError(RuntimeError):
    """回写前置条件不满足（此时不写任何文件）。"""


@dataclass
class WritebackReport:
    """一次回写的结果。所有数字都来自实际动作，没有推算。"""

    job_id: str = ""
    extractor_id: str = ""
    game_dir: str = ""
    out_dir: str = ""
    mode: str = "mirror"
    in_place: bool = False
    dry_run: bool = True
    min_stage: int = 3
    entries: int = 0                 # 提取记录里的词条总数
    pulled: int = 0                  # 平台上达到门槛且有译文的条数
    skipped_stage: int = 0           # 平台上有但没到门槛
    skipped_disputed: int = 0        # stage=2「有疑问」：校对打回的条目，绝不进成品
    skipped_empty: int = 0           # 到了门槛但译文为空
    skipped_no_original: int = 0     # 平台没记原文，无法校验位置（一律不写）
    skipped_untracked: int = 0       # 提取记录有、平台上没这个 key
    skipped_placeholder: int = 0     # 译文与原文占位符/控制符不一致，落盘前拦截
    files_unmatched: int = 0         # entries 里有、但被 only_files 全部挡掉的相对路径数（去重）
    files: int = 0                   # 实际产生改动的文件数
    copied: int = 0                  # 镜像模式下原样复制过去的文件数
    special_copied: int = 0          # 静态特例目录（special_dir）叠加复制的文件数
    written: int = 0
    mismatched: int = 0
    missing: int = 0
    unsupported: int = 0
    failed_files: int = 0
    backup_dir: str = ""
    placeholder_mode: str = "strict"
    details: list[dict] = field(default_factory=list)
    issues_full: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # 取译文时撞到上限（只扫了一部分）：这不是错误，但必须让人看见，
    # 否则"成品少了"会被误认为"平台上就这些译文"。
    pulled_truncated: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "extractor_id": self.extractor_id,
            "game_dir": self.game_dir,
            "out_dir": self.out_dir,
            "mode": self.mode,
            "in_place": self.in_place,
            "dry_run": self.dry_run,
            "min_stage": self.min_stage,
            "placeholder_mode": self.placeholder_mode,
            "entries": self.entries,
            "pulled": self.pulled,
            "pulled_truncated": self.pulled_truncated,
            "skipped_stage": self.skipped_stage,
            "skipped_disputed": self.skipped_disputed,
            "skipped_empty": self.skipped_empty,
            "skipped_no_original": self.skipped_no_original,
            "skipped_untracked": self.skipped_untracked,
            "skipped_placeholder": self.skipped_placeholder,
            "files_unmatched": self.files_unmatched,
            "files": self.files,
            "copied": self.copied,
            "special_copied": self.special_copied,
            "written": self.written,
            "mismatched": self.mismatched,
            "missing": self.missing,
            "unsupported": self.unsupported,
            "failed_files": self.failed_files,
            "backup_dir": self.backup_dir,
            "details": self.details,
            "issues_total": len(self.issues_full) or len(self.details),
            "errors": self.errors,
        }

    def add_detail(
        self,
        kind: str,
        key: str,
        reason: str,
        *,
        rel: str = "",
        item: WriteItem | None = None,
    ) -> None:
        if len(self.details) < MAX_DETAILS:
            self.details.append({"kind": kind, "key": key, "reason": reason})
        if len(self.issues_full) < MAX_FULL_ISSUES:
            row: dict[str, Any] = {
                "kind": kind,
                "key": key,
                "rel": rel or split_key(key)[0],
                "reason": reason,
            }
            if item is not None:
                row["string_id"] = int(item.string_id or 0)
                row["file_id"] = int(item.file_id or 0)
                row["stage"] = int(item.stage or 0)
                row["original"] = item.original or ""
                row["translation"] = item.translation or ""
            self.issues_full.append(row)

    def add_error(self, msg: str) -> None:
        # 错误列表也要设上限：几万条跨行命中时，无上限的列表会把报告和日志撑爆
        if len(self.errors) < MAX_DETAILS:
            self.errors.append(msg)
        elif len(self.errors) == MAX_DETAILS:
            self.errors.append(f"…错误过多，仅保留前 {MAX_DETAILS} 条")


# --------------------------------------------------------------------- 拉译文
_PULL_DEFAULT_WORKERS = 8
_PULL_TARGETED_MAX_FILES = 120
_PULL_HARD_MAX_PAGES = 2000


def _norm_file_path(path: str) -> str:
    return (path or "").replace("\\", "/").strip("/")


def _match_platform_files_for_rels(
    platform_files: Sequence[Any],
    target_rels: Sequence[str],
) -> tuple[list[int], int, int]:
    """将提取记录的相对路径集匹配到平台文件 ID 列表（宁全勿漏）。

    仅当 **每一个** `rel` 都能在平台上找到精确或带目录前缀的后缀匹配
    （兼容原名 `<rel>` 与 1:1 镜像 `<rel>.json`）时，才返回非空 `matched_fids`；
    只要有任意 1 个 `rel` 匹配不到（例如单文件合并导入 `all.json`），返回空列表，
    由调用方无损回退到全项目并发分页。

    返回 `(matched_fids, matched_strings_total, project_strings_total)`。
    """
    uniq_rels = list(dict.fromkeys(_norm_file_path(r) for r in target_rels if _norm_file_path(r)))
    if not uniq_rels or not platform_files:
        return [], 0, 0

    suffix_exact: dict[str, list[Any]] = {}
    suffix_ci: dict[str, list[Any]] = {}
    total_proj_strings = 0

    def _register(path_str: str, pf_obj: Any) -> None:
        if not path_str:
            return
        parts = path_str.split("/")
        for k in range(len(parts)):
            suf = "/".join(parts[k:])
            suffix_exact.setdefault(suf, []).append(pf_obj)
            suffix_ci.setdefault(suf.casefold(), []).append(pf_obj)

    for pf in platform_files:
        pf_id = getattr(pf, "id", None)
        pf_name = _norm_file_path(str(getattr(pf, "name", "") or ""))
        if not pf_id or not pf_name:
            continue
        total_proj_strings += max(0, int(getattr(pf, "total", 0) or 0))
        _register(pf_name, pf)
        if pf_name.lower().endswith(".json") and len(pf_name) > 5:
            _register(pf_name[:-5], pf)

    matched_fids: list[int] = []
    seen_fids: set[int] = set()
    matched_strings = 0

    for rel in uniq_rels:
        cands = suffix_exact.get(rel) or suffix_ci.get(rel.casefold())
        if not cands:
            return [], 0, total_proj_strings
        for pf in cands:
            fid = int(getattr(pf, "id", 0) or 0)
            if fid and fid not in seen_fids:
                seen_fids.add(fid)
                matched_fids.append(fid)
                matched_strings += max(0, int(getattr(pf, "total", 0) or 0))

    return matched_fids, matched_strings, total_proj_strings


def delivery_skip_reason(stage: int, translation: str, original: str, min_stage: int) -> str:
    """交付与回写共享同一门槛，有疑问的译文永不交付。"""
    if stage == 2:
        return "skipped_disputed"
    if stage < min_stage and stage != 9:
        return "skipped_stage"
    if not (translation or "").strip():
        return "skipped_empty"
    if not (original or "").strip():
        return "skipped_no_original"
    return ""


def pull_translations(
    client: Any,
    *,
    min_stage: int = 3,
    file_id: int | None = None,
    max_items: int = 200_000,
    target_rels: Sequence[str] | None = None,
    log: Callable[[str], None] | None = None,
    workers: int = _PULL_DEFAULT_WORKERS,
) -> tuple[dict[str, WriteItem], dict[str, Any]]:
    """从平台拉「确认过的译文」，返回 `({key: WriteItem}, 统计)`。

    三级无损提速策略（始终实时读平台，不做陈旧缓存）：
    1. 指定 `file_id`：支持 `get_file_strings` 时 1 次请求直拉整文件，免分页；
    2. 未指定 `file_id` 但给出 `target_rels`：先调 1 次 `list_files()` 做精确/后缀匹配，
       仅当**全部**涉及文件均确切命中且文件数明显少于全项目分页时，启用多并发
       `get_file_strings` 定向直拉；任意 1 个文件未命中即无损回退全项目拉取；
    3. 全项目 / 大批量：支持 `page_strings` 时先探测第 1 页真实 `pageCount`，
       再用线程池并发拉取其余页（保留去重、重复页防死循环、截断标记与实时进度）。

    锁定态（stage=9）视为已确认——它比任何门槛都更终局。

    **原文为空的一律不取**：整条回写的安全模型建立在「文件里当前这段必须等于
    平台记录的原文」上；原文缺失就没法校验，写进去等于盲写位置。宁可少写。
    """
    t0 = time.monotonic()
    say = log or (lambda _m: None)
    eff_workers = max(1, int(workers or 1))
    out: dict[str, WriteItem] = {}
    stats: dict[str, Any] = {
        "scanned": 0, "skipped_stage": 0, "skipped_disputed": 0,
        "skipped_empty": 0, "skipped_no_original": 0,
        # 达到 max_items 就停：以前这里悄悄停下，报表看不出"只扫了一部分"，
        # 于是「成品少了一半」被当成"平台上没有更多译文"。
        "truncated": False, "max_items": int(max_items),
        "strategy": "iter_strings", "elapsed_ms": 0, "requests": 0,
    }
    seen_ids: set[int] = set()

    def _consume(s: Any, *, fallback_file_id: int = 0) -> bool:
        """消费一条平台词条，返回是否因达到 `max_items` 而应立即停止。"""
        sid = int(getattr(s, "id", 0) or 0)
        if sid:
            if sid in seen_ids:
                return False
            seen_ids.add(sid)
        stats["scanned"] += 1
        stage = int(s.stage)
        translation = (s.translation or "").strip()
        reason = delivery_skip_reason(stage, translation, s.original, min_stage)
        if reason:
            stats[reason] += 1
        else:
            out[s.key] = WriteItem(
                key=s.key,
                translation=translation,
                original=s.original or "",
                stage=stage,
                string_id=sid,
                file_id=int(getattr(s, "file_id", 0) or fallback_file_id or 0),
            )
        if max_items and stats["scanned"] >= max_items:
            stats["truncated"] = True
            return True
        return False

    def _finish(strategy: str) -> tuple[dict[str, WriteItem], dict[str, Any]]:
        stats["strategy"] = strategy
        stats["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
        return out, stats

    has_get_file = callable(getattr(client, "get_file_strings", None))
    has_list_files = callable(getattr(client, "list_files", None))
    has_page_strings = callable(getattr(client, "page_strings", None))

    # 策略 1：指定了单个平台文件 → 1 次请求直拉整文件，无需翻页
    if file_id and has_get_file:
        stats["requests"] += 1
        for s in client.get_file_strings(int(file_id)):
            if _consume(s, fallback_file_id=int(file_id)):
                break
        return _finish("single_file")

    # 策略 2：按提取记录涉及文件精准定向并发直拉（宁全勿漏）
    if not file_id and target_rels and has_list_files and has_get_file:
        stats["requests"] += 1
        platform_files = client.list_files()
        matched_fids, matched_strings, total_proj_strings = _match_platform_files_for_rels(
            platform_files, target_rels
        )
        est_500_pages = max(1, (total_proj_strings + 499) // 500) if total_proj_strings > 0 else 0
        worth_targeted = (
            0 < len(matched_fids) <= _PULL_TARGETED_MAX_FILES
            and (
                (total_proj_strings <= 0 and len(matched_fids) <= 32)
                or (est_500_pages > 0 and len(matched_fids) <= est_500_pages)
                or (total_proj_strings > 0 and matched_strings * 2 < total_proj_strings and len(matched_fids) <= 64)
            )
        )
        if worth_targeted:
            pool_n = min(eff_workers, len(matched_fids))
            say(f"命中定向拉取：{len(matched_fids)} 个平台文件（{pool_n} 并发直拉，跳过无关文件）…")
            if pool_n == 1:
                for fid in matched_fids:
                    stats["requests"] += 1
                    for s in client.get_file_strings(fid):
                        if _consume(s, fallback_file_id=fid):
                            return _finish("targeted_files")
            else:
                done_files = 0
                with ThreadPoolExecutor(max_workers=pool_n) as pool:
                    futs = {pool.submit(client.get_file_strings, fid): fid for fid in matched_fids}
                    for fut in as_completed(futs):
                        fid = futs[fut]
                        rows = fut.result()
                        stats["requests"] += 1
                        done_files += 1
                        stopped = False
                        for s in rows:
                            if _consume(s, fallback_file_id=fid):
                                stopped = True
                                break
                        if stopped:
                            for pending in futs:
                                pending.cancel()
                            return _finish("targeted_files")
                        if len(matched_fids) >= 20 and (done_files == len(matched_fids) or done_files % 20 == 0):
                            say(f"已定向拉取 {done_files}/{len(matched_fids)} 个文件（累计 {stats['scanned']} 条）…")
            return _finish("targeted_files")

    # 策略 3：全项目 / 大批量并发分页拉取
    files = [file_id] if file_id else None
    if has_page_strings:
        stats["requests"] += 1
        first_rows, meta = client.page_strings(page=1, page_size=500, file=files)
        page_count_raw = meta.get("pageCount") if isinstance(meta, dict) else None
        if page_count_raw is not None:
            _check_query_page(first_rows, meta, 1, seen_ids)
            page_count = max(0, int(page_count_raw))
            for s in first_rows:
                if _consume(s):
                    return _finish("concurrent_pages")
            if page_count <= 1 or not first_rows:
                _check_query_total(meta, stats["scanned"])
                return _finish("concurrent_pages")

            target_pages = min(page_count, _PULL_HARD_MAX_PAGES)
            if target_pages < page_count:
                stats["truncated"] = True

            pages = list(range(2, target_pages + 1))
            pool_n = min(eff_workers, len(pages))
            say(f"启用并发分页拉取平台词条（共 {target_pages} 页，{pool_n} 并发）…")
            done_pages = 1
            with ThreadPoolExecutor(max_workers=pool_n) as pool:
                futs = {
                    pool.submit(client.page_strings, page=p, page_size=500, file=files): p
                    for p in pages
                }
                for fut in as_completed(futs):
                    rows, page_meta = fut.result()
                    stats["requests"] += 1
                    done_pages += 1
                    if not rows:
                        raise ValueError("平台分页提前结束，结果不完整")
                    _check_query_page(rows, page_meta, futs[fut], seen_ids)
                    for s in rows:
                        if _consume(s):
                            for pending in futs:
                                pending.cancel()
                            return _finish("concurrent_pages")
                    if done_pages == target_pages or done_pages % 25 == 0:
                        say(f"已并发拉取平台词条 {done_pages}/{target_pages} 页（累计 {stats['scanned']} 条）…")
            if not stats["truncated"]:
                _check_query_total(meta, stats["scanned"])
            return _finish("concurrent_pages")

    # 兜底：不支持 page_strings 或裸数组响应时回退原串行 iter_strings
    for s in client.iter_strings(file=files, max_items=max_items):
        if _consume(s):
            break
    if max_items and stats["scanned"] >= max_items:
        stats["truncated"] = True
    return _finish("iter_strings")


# --------------------------------------------------------------------- 主流程
def run_writeback(
    *,
    client: Any,
    state_dir: Path,
    job_id: str,
    min_stage: int = 3,
    out_dir: str | Path = "",
    mode: str = "mirror",
    in_place: bool = False,
    dry_run: bool = True,
    platform_file: int | None = None,
    only_files: Sequence[str] | None = None,
    special_dir: str | Path = "",
    check_placeholders: bool | str = DEFAULT_PLACEHOLDER_MODE,
    syntax_check: bool = True,
    log: Callable[[str], None] | None = None,
) -> WritebackReport:
    """执行一次回写。前置条件不满足就抛 `WritebackError`，此时一个文件都没碰。

    `mode`：`mirror`=目标目录是完整可跑的游戏（未改动文件直接复制）；
    `patch`=只放被改动的文件。
    `special_dir`：可选静态特例目录（如中文字体、汉化贴图），校验无路径穿越后在回写末叠加复制。
    `check_placeholders`：默认 `safe`（与待复核安全护栏 `qa.check_blocked_review_safety` 口径对齐，
    放行零多余/大小写正确的纯双花括号重复代词省略，仍严拦控制流/格式标签丢失与大小写错；
    `safe` 与 `strict` 均共享 `qa.GENERIC_TOKENS` 的 `<<link [[显示文本|目标]]>>` 骨架归一）；
    可显式设为 `strict` 或 `off`。
    `syntax_check`：默认开启，对 JSON/Python/JS/Lua 在落盘前做无副作用语法校验（带原文件基线比对）。
    """
    from ..server import extraction

    say = log or (lambda _m: None)
    try:
        meta, entries = extraction.load_completed(state_dir, job_id)
    except extraction.ExtractionError as exc:
        raise WritebackError(str(exc)) from exc
    if not entries:
        raise WritebackError("该提取记录没有词条（entries.jsonl 为空）")

    gdir = Path(meta.get("game_dir") or "")
    if not gdir.is_dir():
        raise WritebackError(f"提取记录里的游戏目录已不存在：{gdir}")

    rep = WritebackReport(
        job_id=job_id,
        extractor_id=str(meta.get("extractor_id") or ""),
        game_dir=str(gdir),
        dry_run=dry_run,
        in_place=in_place,
        min_stage=min_stage,
        entries=len(entries),
    )
    mode = (mode or "mirror").strip().lower()
    if mode not in WB_MODES:
        raise WritebackError(f"未知的回写形式：{mode}（可选 {' / '.join(WB_MODES)}）")
    rep.mode = mode
    try:
        ph_mode = normalize_placeholder_mode(check_placeholders)
    except ValueError as exc:
        raise WritebackError(str(exc)) from exc
    rep.placeholder_mode = ph_mode
    opts: Mapping[str, str] = {k: str(v) for k, v in (meta.get("options") or {}).items()}
    # 提取器支持的 encoding（如 generic-regex 的 `--opt encoding=gbk`）回写必须沿用：
    # 硬写 utf-8 会把非 UTF-8 文件写成「原行还是 GBK、新译文是 UTF-8」的混合编码，
    # 游戏读它就是乱码或直接崩（Ren'Py 遇到非法序列会抛异常）。
    file_encoding = (opts.get("encoding") or "utf-8").strip() or "utf-8"
    say(f"提取记录 {job_id}：{len(entries)} 条词条，提取器 {rep.extractor_id or '?'}"
        f"（文件编码 {file_encoding}）")

    # 白名单先归一化：反斜杠统一成斜杠、去掉首尾斜杠，否则 `--only data\` 与
    # `--only data/` 会判成两回事，而用户在 Windows 上两种都会写
    wanted: list[str] = []
    for raw in only_files or []:
        a = raw.replace("\\", "/").strip().strip("/")
        if a and a not in wanted:
            wanted.append(a)

    # 预先收集涉及的合法相对路径，供 pull_translations 判断能否定向并发直拉
    target_rels: list[str] = []
    seen_target_rels: set[str] = set()
    for e in entries:
        k = str(e.get("key") or "")
        if not k:
            continue
        r, _loc = split_key(k)
        if not r or not _safe_rel(r):
            continue
        if wanted and not matches_any(r, wanted):
            continue
        if r not in seen_target_rels:
            seen_target_rels.add(r)
            target_rels.append(r)

    say(f"从平台拉取达到「{MIN_STAGE_ZH.get(min_stage, min_stage)}」的译文…")
    pulled, pstats = pull_translations(
        client,
        min_stage=min_stage,
        file_id=platform_file,
        target_rels=target_rels,
        log=say,
    )
    rep.pulled = len(pulled)
    rep.skipped_stage = pstats["skipped_stage"]
    rep.skipped_disputed = pstats.get("skipped_disputed", 0)
    rep.skipped_empty = pstats["skipped_empty"]
    rep.skipped_no_original = pstats.get("skipped_no_original", 0)
    rep.pulled_truncated = bool(pstats.get("truncated"))
    if rep.pulled_truncated:
        rep.errors.append(
            f"取译文时达到上限 {pstats.get('max_items')} 条，只扫描了平台的一部分词条；"
            "成品可能缺少后面的译文，需要更大上限请分开多次回写（按文件）"
        )
        say(
            f"⚠ 取译文达到上限 {pstats.get('max_items')} 条：只扫了一部分平台词条，"
            "成品可能不完整"
        )
    _strat_zh = {
        "single_file": "单文件直拉",
        "targeted_files": "定向文件并发",
        "concurrent_pages": "并发分页",
        "iter_strings": "串行分页",
    }.get(str(pstats.get("strategy") or ""), "拉取")
    _elapsed_s = float(pstats.get("elapsed_ms") or 0) / 1000.0
    say(
        f"平台扫描 {pstats['scanned']} 条（{_strat_zh}，{_elapsed_s:.1f}s）：可用译文 {len(pulled)}、"
        f"未达门槛 {pstats['skipped_stage']}、有疑问 {pstats.get('skipped_disputed', 0)}、"
        f"译文为空 {pstats['skipped_empty']}、"
        f"平台缺原文 {rep.skipped_no_original}"
    )

    by_file: dict[str, list[WriteItem]] = {}
    blocked: set[str] = set()
    for e in entries:
        key = str(e.get("key") or "")
        if not key:
            continue
        rel, _locator = split_key(key)
        if not rel:
            rep.unsupported += 1
            rep.add_detail("unsupported", key, "key 里没有文件相对路径")
            continue
        if not _safe_rel(rel):
            # 畸形 key（`../outside.json::k`、`C:/x.json::k`）绝不能拿去拼路径：
            # patch 模式下 `target_root / rel` 会直接写到输出目录之外
            rep.unsupported += 1
            rep.add_detail("unsupported", key, BAD_REL_REASON)
            continue
        if wanted and not matches_any(rel, wanted):
            blocked.add(rel)
            continue
        item = pulled.get(key)
        if item is None:
            rep.skipped_untracked += 1
            continue
        if ph_mode == "strict":
            ph_issues = qa_check_placeholders(item.original, item.translation)
            if ph_issues:
                rep.skipped_placeholder += 1
                rep.add_detail(
                    "placeholder",
                    key,
                    "；".join(i.message for i in ph_issues),
                    rel=rel,
                    item=item,
                )
                continue
        elif ph_mode == "safe":
            unsafe_reasons = qa_check_safe_placeholders(item.original, item.translation)
            if unsafe_reasons:
                rep.skipped_placeholder += 1
                rep.add_detail(
                    "placeholder",
                    key,
                    "；".join(unsafe_reasons),
                    rel=rel,
                    item=item,
                )
                continue
        by_file.setdefault(rel, []).append(item)
    rep.files_unmatched = len(blocked)

    sp_dir: Path | None = None
    if str(special_dir or "").strip():
        sp_dir = Path(special_dir).expanduser().resolve()
        if not sp_dir.is_dir():
            raise WritebackError(f"静态特例目录不存在：{sp_dir}")

    if not by_file and sp_dir is None:
        if wanted:
            # 白名单配了却一条都没写：必须说清楚是哪一步挡的，否则「筛错了文件」
            # 和「平台没译文」在日志里长得一模一样，用户会以为回写已经生效
            say(
                f"only_files 没有匹配任何文件（筛选条件 {wanted} 挡掉了 "
                f"{rep.files_unmatched} 个相对路径）"
                if rep.files_unmatched
                else f"only_files 命中的文件都没有可回写的译文（筛选条件 {wanted}）"
            )
        elif rep.skipped_placeholder:
            say(f"所有可回写词条均因占位符不一致被拦截（{rep.skipped_placeholder} 条）")
        say("没有可回写的词条：平台上找不到这些 key 的确认译文")
        return rep

    target_root = _resolve_out(gdir, out_dir, in_place)
    rep.out_dir = str(target_root)
    if sp_dir is not None:
        _check_special_dir(sp_dir, target_root, gdir=gdir)
    backup_dir: Path | None = None
    if in_place:
        # 一次运行只算一次备份目录：按文件调用会散落到不同时间戳目录，
        # manifest 就找不到自己那批备份了（曾在这里踩过）
        if dry_run:
            # 预览不落盘，也就不会创建备份目录 —— 这时把 `backup_dir` 填上
            # 会让报告/CLI 声称"已备份到某处"，而那个目录根本不存在。
            # 报告里的数字与路径必须是事实，所以预览时留空并说明。
            say("⚠ 原地写入（预览）：不会落盘，也不会创建备份目录")
        else:
            backup_dir = _backup_root(state_dir, job_id)
            rep.backup_dir = str(backup_dir)
            say(f"⚠ 原地写入：改动前会备份到 {backup_dir}")
    else:
        _check_out_dir(gdir, target_root)
        if mode == "mirror":
            say(f"输出目录：{target_root}（整包镜像：未改动的文件直接复制，改动文件写改写版）")
        else:
            say(f"输出目录：{target_root}（只放被改动的文件）")

    manifest: dict[str, dict[str, str]] = {}
    # **真正被改写的文件**（不是「有待写词条的文件」）：镜像模式靠它决定跳过谁。
    # 用 by_file 当跳过集会漏掉「该文件的词条全部失败」的情况——那个文件既不复制
    # 也不写出，输出目录里凭空少一个 data json，而报告一片绿。
    changed: set[str] = set()
    ext_tool_cache: dict[str, str | None] = {}
    say(f"待处理文件 {len(by_file)} 个")

    for rel, items in sorted(by_file.items()):
        src = gdir / rel
        if not src.is_file():
            rep.failed_files += 1
            msg = f"源文件不存在：{src}"
            rep.add_error(msg)
            for it in items:
                rep.add_detail("error", it.key, msg)
            continue
        try:
            original_text = src.read_text(encoding=file_encoding, errors="surrogateescape")
        except OSError as exc:
            rep.failed_files += 1
            rep.add_error(f"读不了 {rel}：{exc}")
            continue

        content = original_text
        item_by_key = {it.key: it for it in items}
        res = apply_items(content, items, opts=opts)
        content = res.content
        for key, why in res.mismatched:
            rep.mismatched += 1
            rep.add_detail("mismatched", key, why, rel=rel, item=item_by_key.get(key))
        for key in res.missing:
            rep.missing += 1
            rep.add_detail("missing", key, "定位符在文件里找不到", rel=rel, item=item_by_key.get(key))
        for key, why in res.errors:
            rep.add_detail("error", key, why, rel=rel, item=item_by_key.get(key))
            rep.add_error(f"{rel}: {key}: {why}")
        for key in res.unsupported:
            rep.unsupported += 1
            rep.add_detail("unsupported", key, "没有写回器认这个定位符", rel=rel, item=item_by_key.get(key))

        if not res.written:
            continue

        # 内存级语法预检（JSON / Python）：在预览和落盘前就拦截语法破坏，
        # 原文件基线本就不合法（如带注释的 JSONC）仅告警不误拦。
        if syntax_check:
            syn_err = _check_syntax_text(rel, content, original_text, say)
            if syn_err:
                rep.failed_files += 1
                rep.add_error(syn_err)
                for key in res.written:
                    rep.add_detail("error", key, syn_err)
                continue

        if dry_run:
            # 预览：只报「会写多少」，不碰文件
            rep.written += len(res.written)
            rep.files += 1
            changed.add(rel)
            continue

        # **先编码，再碰文件**。`write_text` 是「打开即截断、边写边编码」：
        # 译文里出现目标编码表示不了的字符（GBK 遇上 emoji/●）会抛
        # UnicodeEncodeError（ValueError 子类，不是 OSError），此时源文件已经
        # 被截成 0 字节 —— 一次编码异常就能毁掉游戏原文件。
        try:
            payload = content.encode(file_encoding, "surrogateescape")
        except UnicodeError as exc:
            rep.failed_files += 1
            msg = f"{rel} 的译文无法用 {file_encoding} 编码（{exc}），该文件未写入"
            rep.add_error(msg)
            for key in res.written:
                rep.add_detail("error", key, msg)
            continue

        dst = src if in_place else target_root / rel
        # 保留原始扩展名（如 .js/.mjs/.lua），否则 node --check / luac -p 无法按后缀判定模块形态；
        # 加随机后缀防止并发写入时互踩临时文件。
        tmp = dst.with_name(f".{dst.stem}.{uuid.uuid4().hex[:6]}.ptz-tmp{dst.suffix}")
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(payload)
            if syntax_check:
                ext_err = _check_syntax_external(tmp, src, rel, say, tool_cache=ext_tool_cache)
                if ext_err:
                    tmp.unlink(missing_ok=True)
                    rep.failed_files += 1
                    rep.add_error(ext_err)
                    for key in res.written:
                        rep.add_detail("error", key, ext_err)
                    continue
        except OSError as exc:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            rep.failed_files += 1
            rep.add_error(f"写不进 {rel}：{exc}")
            continue

        if in_place:
            digest = hashlib.sha256(
                original_text.encode(file_encoding, "surrogateescape")
            ).hexdigest()
            assert backup_dir is not None
            try:
                bak = _write_backup(backup_dir, rel, original_text, file_encoding)
            except OSError as exc:
                # 第 3 条安全线：备份不成立就不许原地写
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                rep.failed_files += 1
                msg = f"{rel} 备份失败，已跳过原地写入：{exc}"
                rep.add_error(msg)
                for key in res.written:
                    rep.add_detail("error", key, msg)
                continue
            manifest[rel] = {"backup": str(bak), "sha256": digest}

        try:
            # 临时文件 + 原子替换：写到一半被杀（web.bat 崩了自动重启很常见）
            # 也不会留下半截文件
            os.replace(tmp, dst)
        except OSError as exc:
            # 单个文件写不进去（只读、被占用、路径过长）不能中断整轮：
            # 否则后面所有文件都不写，而 manifest 与报告会一起丢
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            rep.failed_files += 1
            rep.add_error(f"写不进 {rel}：{exc}")
            continue
        # 计数与 changed 只在**写成功之后**加：以前加在写之前，写失败时报告
        # 仍然宣称「写入 N 条 / M 个文件」，而镜像模式还会把源文件原样复制过去，
        # 于是输出目录里是未汉化文件 + 全绿报告。
        rep.written += len(res.written)
        rep.files += 1
        changed.add(rel)

    # 镜像模式：把没被改动的文件原样复制过去，让目标目录成为一份完整可跑的游戏。
    # 放在改写之后执行，这样"被改动的文件"直接是改写版，不用先复制再覆盖。
    if not in_place and mode == "mirror" and not dry_run:
        rep.copied = _mirror_rest(gdir, target_root, changed, say)
        say(f"镜像完成：复制未改动文件 {rep.copied} 个 → {target_root}")

    # 静态特例目录（字体/汉化图片等）：放在镜像之后叠加覆盖，并做路径穿越校验
    if sp_dir is not None:
        rep.special_copied = _apply_special_dir(
            sp_dir,
            target_root,
            dry_run=dry_run,
            in_place=in_place,
            backup_dir=backup_dir,
            manifest=manifest,
            say=say,
        )
        say(
            f"静态特例{'预览' if dry_run else '已合并'}："
            f"{rep.special_copied} 个文件 ← {sp_dir}"
        )

    if manifest:
        mf = Path(rep.backup_dir) / "manifest.json"
        mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")
        say(f"备份清单：{mf}")

    say(
        f"回写{'预览' if dry_run else '完成'}：写入 {rep.written} 条 / {rep.files} 个文件；"
        f"原文不一致 {rep.mismatched}、定位不到 {rep.missing}、"
        f"占位符拦截 {rep.skipped_placeholder}、不支持 {rep.unsupported}、"
        f"失败文件 {rep.failed_files}"
    )
    return rep


# --------------------------------------------------------------------- 内部
def _mirror_rest(gdir: Path, target_root: Path, skip: set[str], say: Callable[[str], None]) -> int:
    """把 game_dir 里**未被改写**的文件按相对路径复制到 target_root。

    被改动的文件不在这里（已由主流程直接写入），所以同一批 IO 不会做两遍。
    二进制文件按字节复制，不做任何解码——游戏目录里必然有图片/音频/字体。

    **重复运行必须能同步源文件的更新**：早期版本用「目标已存在就跳过」，
    结果第二轮回写时源文件改过也不生效，镜像里永远是最旧的副本。
    现在改为总是覆盖，仅在「大小与 mtime 都一致」时才跳过（copy2 保留 mtime，
    所以未改动文件会命中这个快速路径，不重复写盘）。
    """
    # 用归一化 key 比对：Windows 上路径分隔符/大小写都可能与提取 key 不一致
    skip_keys = {_norm_rel(r) for r in skip}
    copied = 0
    skipped = 0
    unchanged = 0
    for p in sorted(gdir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(gdir).as_posix()
        if _norm_rel(rel) in skip_keys:
            skipped += 1
            continue
        dst = target_root / rel
        try:
            if dst.exists():
                s, d = p.stat(), dst.stat()
                if s.st_size == d.st_size and int(s.st_mtime) == int(d.st_mtime):
                    unchanged += 1
                    continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
        except OSError as exc:
            say(f"复制失败 {rel}：{exc}")
            continue
        copied += 1
        if copied % COPY_LOG_EVERY == 0:
            say(f"已复制 {copied} 个文件…")
    if skipped:
        say(f"跳过 {skipped} 个（是本次改写的文件）")
    if unchanged:
        say(f"未变化 {unchanged} 个（大小与时间戳一致，不重复写盘）")
    return copied


def _norm_rel(rel: str) -> str:
    """相对路径归一：统一斜杠 + 小写（Windows 大小写不敏感）。"""
    return rel.replace("\\", "/").strip("/").casefold()


def _safe_rel(rel: str) -> bool:
    """key 里的文件相对路径能不能安全地拼到目录下面（game_dir / 输出目录 / 备份目录）。

    拒绝四类写法：
    - 空串 —— 没有相对路径就无从定位；
    - 绝对路径（`/x.json`、`\\\\host\\share\\x.json`）—— 拼上去会丢掉前缀；
    - 任何 `..` 路径段 —— `target_root / "../outside.json"` 直接跳出目录树，
      patch 模式下就是「key 指向哪儿就往哪儿写」，能读写游戏目录之外的任意文件；
    - 含 `:` 的路径 —— Windows 盘符（`C:/x.json`，`C:x.json` 是相对盘符的写法，
      同样会跑出目录）与 NTFS 数据流（`a.json:ads`，写它等于往文件里插一段隐藏流）。

    只认路径段等于 `..`，`data/..x.json` 这种正常文件名照常通过。
    """
    if not rel or ":" in rel:
        return False
    if rel[0] in ("/", "\\"):
        return False
    return all(part != ".." for part in rel.replace("\\", "/").split("/"))


def _resolve_out(gdir: Path, out_dir: str | Path, in_place: bool) -> Path:
    if in_place:
        return gdir
    if out_dir:
        return Path(out_dir).expanduser().resolve()
    return gdir.parent / f"{gdir.name}_cn"


def _check_out_dir(gdir: Path, out_dir: Path) -> None:
    """输出目录与游戏目录不能互相包含，且不能是盘符根/系统目录。

    镜像模式会把游戏目录整份复制过去——如果输出目录在游戏目录**里面**，
    复制会把自己也当成素材，轻则目录翻倍、重则无限递归把磁盘写满。
    另外 `--out-dir C:\\` 这种写法会把上千个游戏文件平铺到盘根，同样要拦。
    """
    g = gdir.resolve()
    o = out_dir.resolve()
    if g == o:
        raise WritebackError("输出目录不能就是游戏目录本身（想原地改请用 in_place）")
    if g in o.parents:
        raise WritebackError(f"输出目录不能放在游戏目录里面：{o} 在 {g} 之下")
    if o in g.parents:
        raise WritebackError(f"输出目录不能是游戏目录的上级目录：{o} 包含 {g}")
    if o.parent == o:
        raise WritebackError(f"输出目录不能是盘符根目录：{o}")
    lowered = {p.name.lower() for p in list(o.parents)[:3]}
    if lowered & {"windows", "program files", "program files (x86)", "programdata", "system volume information"}:
        raise WritebackError(f"输出目录不能是系统目录：{o}")


def _safe(name: str) -> str:
    out = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
    return out[:80] or "unknown"


def _backup_root(state_dir: Path, job_id: str) -> Path:
    """本次回写要用的备份目录（只算路径，不建目录）。

    必须落在 state 目录：放进游戏目录会被下次提取的 glob 再扫一遍。
    """
    base = state_dir / "writeback" / _safe(job_id)
    # 秒级时间戳不够：同一秒里跑两轮回写（脚本连着跑、或前端连点两次）会撞到
    # 同一个目录名，第二轮的备份写进第一轮的目录，还原点就退化成「第一次 run
    # 之后的状态」了。加短随机后缀消歧，时间戳前缀留着方便人眼看是哪一轮。
    name = f"backup-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    _prune_backups(base, current=name)
    return base / name


def _prune_backups(base: Path, *, current: str) -> None:
    """只保留最近 `BACKUP_KEEP` 份备份（含本次这一份）。

    目录名以时间戳开头，按名字倒序排就是时间倒序。清理失败一律忽略：
    多留一份备份只是占点空间，让整轮回写因为清理失败而失败不可接受。
    """
    try:
        names = {p.name for p in base.iterdir() if p.is_dir() and p.name.startswith("backup-")}
    except OSError:
        return  # 目录还不存在：这是第一次回写
    names.add(current)
    for name in sorted(names, reverse=True)[BACKUP_KEEP:]:
        try:
            shutil.rmtree(base / name)
        except OSError:
            continue


def _write_backup(backup_dir: Path, rel: str, text: str, encoding: str = "utf-8") -> Path:
    bak = backup_dir / rel
    bak.parent.mkdir(parents=True, exist_ok=True)
    bak.write_text(text, encoding=encoding, errors="surrogateescape")
    return bak


def _check_syntax_text(
    rel: str,
    new_text: str,
    orig_text: str,
    say: Callable[[str], None],
) -> str:
    """对 JSON / Python 做无副作用内存语法校验；原文件本就非标准语法时仅告警不阻断。"""
    ext = Path(rel).suffix.lower()
    if ext == ".json":
        try:
            json.loads(new_text.lstrip("\ufeff"))
            return ""
        except json.JSONDecodeError as exc:
            try:
                json.loads(orig_text.lstrip("\ufeff"))
            except json.JSONDecodeError:
                say(f"⚠ {rel} 语法校验未通过，但原文件基线亦非标准 JSON，跳过阻断：{exc}")
                return ""
            return f"{rel} 回写后 JSON 语法校验失败（已取消写入）：{exc}"
    if ext == ".py":
        try:
            ast.parse(new_text.lstrip("\ufeff"), filename=rel)
            return ""
        except SyntaxError as exc:
            try:
                ast.parse(orig_text.lstrip("\ufeff"), filename=rel)
            except SyntaxError:
                say(f"⚠ {rel} 语法校验未通过，但原文件基线亦未通过，跳过阻断：{exc}")
                return ""
            return f"{rel} 回写后 Python 语法校验失败（已取消写入）：{exc}"
    return ""


def _check_syntax_external(
    tmp_file: Path,
    orig_file: Path,
    rel: str,
    say: Callable[[str], None],
    *,
    tool_cache: dict[str, str | None] | None = None,
) -> str:
    """对 JS / Lua 用本机运行时做可选语法检查（带原文件基线对照防方言误拦）。"""
    ext = Path(rel).suffix.lower()
    tool_cmd: list[str] | None = None

    def _which(name: str) -> str | None:
        if tool_cache is None:
            return shutil.which(name)
        if name not in tool_cache:
            tool_cache[name] = shutil.which(name)
        return tool_cache[name]

    if ext in (".js", ".mjs", ".cjs"):
        node = _which("node")
        if node:
            tool_cmd = [node, "--check"]
    elif ext == ".lua":
        luac = _which("luac")
        if luac:
            tool_cmd = [luac, "-p"]
    if tool_cmd is None:
        return ""
    try:
        res = subprocess.run(  # noqa: S603 - 固定解释器语法检查参数，不执行目标代码
            [*tool_cmd, str(tmp_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if res.returncode == 0:
        return ""
    try:
        base = subprocess.run(  # noqa: S603
            [*tool_cmd, str(orig_file)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if base.returncode != 0:
            say(f"⚠ {rel} 语法校验未通过，但原文件基线亦未通过（可能为方言/模块语法），跳过阻断")
            return ""
    except (OSError, subprocess.SubprocessError):
        return ""
    detail = (res.stderr or res.stdout).strip().splitlines()[:3]
    return f"{rel} 回写后语法校验失败（已取消写入）：{' | '.join(detail)[:240]}"


def _ensure_within(target: Path, root: Path, label: str) -> None:
    rr = root.resolve()
    tr = target.resolve()
    if tr != rr and rr not in tr.parents:
        raise WritebackError(f"{label} 存在路径穿越风险：{target} 超出 {root}")


def _check_special_dir(sp_dir: Path, target_root: Path, *, gdir: Path | None = None) -> None:
    """校验静态特例目录：不能与输出/游戏目录互为父子（防递归自拷贝或原文反覆写），不能是盘根/系统目录。"""
    sp = sp_dir.resolve()
    tr = target_root.resolve()
    if sp == tr or tr in sp.parents or sp in tr.parents:
        raise WritebackError(f"静态特例目录不能与输出目录重合或互为包含：{sp}")
    if gdir is not None:
        g = gdir.resolve()
        if sp == g or g in sp.parents:
            raise WritebackError(f"静态特例目录不能等于或包含原游戏目录（会把未汉化原文覆写回成品）：{sp}")
    if sp.parent == sp:
        raise WritebackError(f"静态特例目录不能是盘符根目录：{sp}")
    lowered = {p.name.lower() for p in list(sp.parents)[:3]}
    if lowered & {"windows", "program files", "program files (x86)", "programdata", "system volume information"}:
        raise WritebackError(f"静态特例目录不能是系统目录：{sp}")
    for f in sp.rglob("*"):
        if f.is_file():
            _ensure_within(f, sp, "静态特例源文件")
            rel = f.relative_to(sp)
            _ensure_within(tr / rel, tr, "静态特例目标路径")


def _apply_special_dir(
    sp_dir: Path,
    target_root: Path,
    *,
    dry_run: bool,
    in_place: bool,
    backup_dir: Path | None,
    manifest: dict[str, dict[str, str]],
    say: Callable[[str], None],
) -> int:
    """把静态特例目录按相对路径叠加复制到输出目录（原地模式先备份已有原文件）。"""
    sp = sp_dir.resolve()
    tr = target_root.resolve()
    count = 0
    for f in sorted(sp.rglob("*")):
        if not f.is_file():
            continue
        _ensure_within(f, sp, "静态特例源文件")
        rel = f.relative_to(sp)
        rel_posix = rel.as_posix()
        dst = tr / rel
        _ensure_within(dst, tr, "静态特例目标路径")
        if dry_run:
            count += 1
            continue
        if in_place and dst.is_file() and rel_posix not in manifest:
            assert backup_dir is not None
            raw = dst.read_bytes()
            bak = backup_dir / rel
            bak.parent.mkdir(parents=True, exist_ok=True)
            bak.write_bytes(raw)
            manifest[rel_posix] = {
                "backup": str(bak),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, dst)
        count += 1
    return count


def locator_family_of(key: str) -> str:
    """诊断用：这个 key 归哪一族，认不出返回 unknown。"""
    return family_of_key(key)
