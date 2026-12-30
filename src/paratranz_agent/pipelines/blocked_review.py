"""拦截复核：用独立路由模型审核「待复核」队列中被占位符规则拦下的译文。

典型场景：
- 英语原文里同一主语/物主代词变量（如 `{{girl.pronouns.subject}}`、`{{girl.pronouns.possessive}}`）
  出现多次，中文自然表达省略了重复主语，静态规则判为“丢失占位符”而拦截；
- 模型误把首字母大小写改错（如 `{{girl.pronouns.Subject}}` 写成 `{{girl.pronouns.subject}}`）
  或漏掉了不可省略的物品/人物/控制流变量。

复核策略（LLM 语义判断 + 确定性安全护栏双保险）：
1. `approve`（原样放行）：仅当省略的是无害重复代词且语义自然完整、**且通过确定性安全护栏**
   （零多出/大小写错误占位符，无控制流或格式标签损坏）时才允许写回平台 `stage=1`；
2. `fix`（修正并放行）：模型给出修正后的完整译文，**经安全护栏校验通过后**写回平台 `stage=1`；
3. `manual`（留待人工）：无法安全自动处理或未通过安全护栏的条目留在 `pending`，并记录复核意见。
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import math
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Sequence

from ..config import AgentConfig
from ..errors import BudgetExceeded
from ..llm import BaseLLM, LLMError, LLMNotConfigured, build_messages, extract_json
from ..models import Stage
from ..qa import check_blocked_review_safety, check_names, name_terms

if TYPE_CHECKING:  # pragma: no cover
    from ..client import ParaTranzClient
    from ..store import Store

WRITE_CHUNK = 500
ITEM_EVENT_CHUNK = 50
# 复核批上限刻意比翻译更紧凑：推理模型一次复核过多长句容易输出 20k+ token 触发 180s 超时
DEFAULT_REVIEW_BATCH_SIZE = 8
DEFAULT_REVIEW_MAX_CHARS = 3600
MAX_SPLIT_DEPTH = 3

BLOCKED_REVIEW_SYSTEM = """你是资深游戏本地化质检专家，负责复核因占位符、变量或姓名译法被拦截的英文→简体中文译文。

每条输入含 `id`、`original`、`translation`、`reason`，顶层可能附带 `glossary`（项目术语表，含可选 `note` 语境说明）。逐条给出裁决：
1. `approve`（原样放行）：仅当译文自然完整，且被拦的唯一原因是中文自然省略了重复主语/物主/反身代词变量（如 `{{girl.pronouns.subject}}`），或历史遗留的 `<<link [[显示文本|目标]]>>` 仅本地化了显示文本（目标与开闭及其余占位符完整），无歧义、不丢人名/物品/数值/条件标签，且无任何变量拼写或大小写错误。
2. `fix`（修正放行）：正文姓名与术语表 name=true 的译名不符、宏内姓名参数被改动、变量大小写错误或漏掉不可省略变量时，在 `translation` 给出完整修正译文。正文用指定译名，宏参数和链接目标保留原文。
3. `manual`（留待人工）：空译文、严重错漏、或无法安全自动修复。

术语说明：`glossary` 中显式指定的英文/变量名译法（如 `hair_cn`、`_toolcn`）在符合 `note` 语境时属于正确译法，**不是漏译或英文残留**，不得误判删改；若 `note` 限定了适用语境（如仅用于变量）而译文在普通语境下误套用了，则应 `fix` 修正或 `manual` 留待人工。

要求：严禁放行大小写错误或多余变量；`note` 控制在 15 字以内，直接给结论，不要长篇展开。
严格输出 JSON：{"items":[{"id":1,"decision":"approve|fix|manual","translation":"<仅fix填，其余空串>","note":"<15字内理由>"}]}"""


BLOCKED_REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "decision": {"type": "string", "enum": ["approve", "fix", "manual"]},
                    "translation": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["id", "decision", "translation", "note"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}


_APPROVE_WORDS = {"approve", "approved", "pass", "ok", "放行", "通过", "原样放行"}
_FIX_WORDS = {"fix", "fixed", "edit", "repair", "修正", "修复", "修改", "修正放行"}
_MANUAL_WORDS = {"manual", "hold", "reject", "fail", "人工", "留待人工", "打回"}


def _norm_decision(raw: Any) -> str:
    """将模型输出归一为 approve / fix / manual；无法识别时一律回退 manual（fail-closed）。"""
    v = str(raw if raw is not None else "").strip().lower()
    if v in _APPROVE_WORDS:
        return "approve"
    if v in _FIX_WORDS:
        return "fix"
    if v in _MANUAL_WORDS:
        return "manual"
    return "manual"


def _chunk_rows(rows: Sequence[dict], max_items: int, max_chars: int) -> list[list[dict]]:
    cap_items = max(1, int(max_items))
    cap_chars = max(0, int(max_chars))
    batches: list[list[dict]] = []
    cur: list[dict] = []
    cur_chars = 0
    for r in rows:
        cost = len(r.get("original") or "") + len(r.get("translation") or "") + len(r.get("reason") or "")
        if cur and (len(cur) >= cap_items or (cap_chars > 0 and cur_chars + cost > cap_chars)):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(r)
        cur_chars += cost
    if cur:
        batches.append(cur)
    return batches


def _plan_review_batches(
    rows: Sequence[dict],
    max_items: int,
    max_chars: int,
    concurrency: int,
) -> list[list[dict]]:
    """兼顾吞吐与并发利用率：先按紧凑上限切批，若批数低于并发度则自动均分打满并发槽位。"""
    batches = _chunk_rows(rows, max_items, max_chars)
    conc = max(1, int(concurrency))
    if conc > 1 and len(rows) >= 2 and len(batches) < conc:
        balanced = max(2, math.ceil(len(rows) / conc))
        if balanced < max_items:
            batches = _chunk_rows(rows, balanced, max_chars)
    return batches


@dataclass
class BlockedReviewStats:
    fetched: int = 0
    llm_batches: int = 0
    approved: int = 0
    fixed: int = 0
    manual: int = 0
    guard_rejected: int = 0
    failed: int = 0
    written: int = 0
    would_write: int = 0
    progress_synced: int = 0
    budget_stopped: bool = False
    dry_run: bool = False
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    samples: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "fetched": self.fetched,
            "llm_batches": self.llm_batches,
            "approved": self.approved,
            "fixed": self.fixed,
            "manual": self.manual,
            "guard_rejected": self.guard_rejected,
            "failed": self.failed,
            "written": self.written,
            "would_write": self.would_write,
            "progress_synced": self.progress_synced,
            "budget_stopped": self.budget_stopped,
            "dry_run": self.dry_run,
            "errors": self.errors,
            "warnings": self.warnings,
            "conflicts": self.conflicts,
            "samples": self.samples[:20],
        }


class BlockedReviewPipeline:
    name = "blocked_review"

    def __init__(
        self,
        client: "ParaTranzClient",
        cfg: AgentConfig,
        store: "Store",
        llm: BaseLLM,
        *,
        system_prompt: str = "",
        log: Callable[[str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
        budget_check: Callable[[], None] | None = None,
        write_lock: Any = None,
        strict_commit: bool = False,
    ):
        self.client = client
        self.cfg = cfg
        self.store = store
        self.llm = llm
        self.system_prompt = (system_prompt or "").strip() or BLOCKED_REVIEW_SYSTEM
        self.log = log
        self.cancel_check = cancel_check
        self.budget_check = budget_check
        self.write_lock = write_lock
        self.strict_commit = bool(strict_commit)

    def _build_messages(
        self, batch: Sequence[dict], *, terms: dict[str, dict] | None = None
    ) -> list[dict[str, str]]:
        glossary = (
            self.store.glossary_for([str(r.get("original") or "") for r in batch], terms=terms, limit=40)
            if terms
            else []
        )
        payload: dict[str, Any] = {
            "project_style": self.cfg.project.style,
            **({"glossary": glossary} if glossary else {}),
            "items": [
                {
                    "id": int(r["id"]),
                    "string_id": int(r["string_id"]),
                    "original": r.get("original") or "",
                    "translation": r.get("translation") or "",
                    "reason": r.get("reason") or "",
                }
                for r in batch
            ],
        }
        return build_messages(
            self.system_prompt,
            json.dumps(payload, ensure_ascii=False),
        )

    def _parse(self, raw: str) -> dict[int, dict[str, str]]:
        data = extract_json(raw)
        items = data.get("items") if isinstance(data, dict) else (data if isinstance(data, list) else None)
        if not isinstance(items, list):
            raise LLMError(f"模型返回的复核 JSON 缺少 items 数组：{raw[:200]}")
        out: dict[int, dict[str, str]] = {}
        for it in items:
            if not isinstance(it, dict) or "id" not in it:
                continue
            try:
                rid = int(it["id"])
            except (TypeError, ValueError):
                continue
            out[rid] = {
                "decision": _norm_decision(it.get("decision")),
                "translation": str(it.get("translation") or ""),
                "note": str(it.get("note") or "").strip(),
            }
        return out

    def _review_batch(
        self,
        batch: list[dict],
        *,
        terms: dict[str, dict] | None = None,
        on_item: Callable[[list[dict]], None] | None = None,
    ) -> tuple[list[dict], list[dict], int, int, str]:
        """返回 (待写回列表, 留待人工列表, 护栏拒放条数, 失败条数, 错误摘要)。"""
        if on_item is not None:
            on_item(
                [
                    {
                        "id": int(r["string_id"]),
                        "original": r.get("original") or "",
                        "translation": r.get("translation") or "",
                        "status": "running",
                    }
                    for r in batch
                ]
            )
        if self.budget_check is not None:
            try:
                self.budget_check()
            except BudgetExceeded as exc:
                return [], [], 0, len(batch), f"BudgetExceeded: {exc}"
        try:
            raw = self.llm.chat(
                self._build_messages(batch, terms=terms),
                json_mode=True,
                json_schema=BLOCKED_REVIEW_SCHEMA,
            )
            parsed = self._parse(raw)
        except LLMNotConfigured:
            raise
        except LLMError as exc:
            if on_item is not None:
                on_item(
                    [
                        {
                            "id": int(r["string_id"]),
                            "original": r.get("original") or "",
                            "translation": r.get("translation") or "",
                            "status": "failed",
                            "reason": f"{type(exc).__name__}: {str(exc)[:120]}",
                        }
                        for r in batch
                    ]
                )
            return [], [], 0, len(batch), f"{type(exc).__name__}: {exc}"

        writes: list[dict] = []
        manuals: list[dict] = []
        guard_rejected = 0
        failed = 0
        events: list[dict] = []

        names = name_terms(terms) if self.cfg.translate.enforce_terms else {}
        for r in batch:
            rid = int(r["id"])
            sid = int(r["string_id"])
            orig = r.get("original") or ""
            old_tr = r.get("translation") or ""
            verdict = parsed.get(rid)
            if verdict is None:
                failed += 1
                events.append(
                    {
                        "id": sid,
                        "original": orig,
                        "translation": old_tr,
                        "status": "failed",
                        "reason": "模型未返回该条复核结论",
                    }
                )
                continue

            dec = verdict["decision"]
            note = verdict["note"]
            if dec == "approve":
                unsafe = check_blocked_review_safety(orig, old_tr, terms=terms)
                unsafe.extend(i.message for i in check_names(orig, old_tr, names))
                if unsafe:
                    guard_rejected += 1
                    guard_msg = f"安全护栏拦截放行：{'；'.join(unsafe)}"
                    full_note = f"{guard_msg}" + (f"（模型意见：{note}）" if note else "")
                    manuals.append({"row": r, "decision": "manual", "note": full_note})
                    events.append(
                        {
                            "id": sid,
                            "original": orig,
                            "translation": old_tr,
                            "status": "blocked",
                            "reason": full_note[:160],
                        }
                    )
                else:
                    ok_note = note or "Agent 复核通过（中文自然省略重复变量）"
                    writes.append(
                        {
                            "row": r,
                            "id": sid,
                            "original": orig,
                            "translation": old_tr,
                            "stage": int(Stage.TRANSLATED),
                            "decision": "approve",
                            "note": ok_note,
                        }
                    )
                    events.append(
                        {
                            "id": sid,
                            "original": orig,
                            "translation": old_tr,
                            "status": "ok",
                            "reason": ok_note[:120],
                        }
                    )
            elif dec == "fix":
                fixed_tr = verdict["translation"]
                unsafe = check_blocked_review_safety(orig, fixed_tr, terms=terms)
                unsafe.extend(i.message for i in check_names(orig, fixed_tr, names))
                if unsafe:
                    guard_rejected += 1
                    guard_msg = f"安全护栏拦截修正稿：{'；'.join(unsafe)}"
                    full_note = f"{guard_msg}" + (f"（模型意见：{note}）" if note else "")
                    manuals.append({"row": r, "decision": "manual", "note": full_note})
                    events.append(
                        {
                            "id": sid,
                            "original": orig,
                            "translation": old_tr,
                            "status": "blocked",
                            "reason": full_note[:160],
                        }
                    )
                else:
                    fix_note = note or "Agent 已修正占位符/译文并放行"
                    writes.append(
                        {
                            "row": r,
                            "id": sid,
                            "original": orig,
                            "translation": fixed_tr,
                            "stage": int(Stage.TRANSLATED),
                            "decision": "fix",
                            "note": fix_note,
                        }
                    )
                    events.append(
                        {
                            "id": sid,
                            "original": orig,
                            "translation": fixed_tr,
                            "status": "ok",
                            "reason": fix_note[:120],
                        }
                    )
            else:
                m_note = note or "Agent 判定需人工复核"
                manuals.append({"row": r, "decision": "manual", "note": m_note})
                events.append(
                    {
                        "id": sid,
                        "original": orig,
                        "translation": old_tr,
                        "status": "blocked",
                        "reason": m_note[:160],
                    }
                )

        if on_item is not None and events:
            on_item(events)
        return writes, manuals, guard_rejected, failed, ""

    def _note_error(self, stats: BlockedReviewStats, err: str) -> None:
        if err and err not in stats.errors and len(stats.errors) < 5:
            stats.errors.append(err)

    def _commit_writes(
        self,
        pending_writes: list[dict],
        stats: BlockedReviewStats,
        *,
        dry_run: bool,
        on_items: Callable[[list[dict]], None] | None,
        touched_files: set[int] | None = None,
    ) -> None:
        if not pending_writes:
            return
        import sqlite3

        from .blocked_ops import _get, _identity, _set_if_pending, _snapshot_matches

        project = self.client.project_id

        def _record_conflict(row: dict, sid: int, reason: str, warning: str) -> None:
            stats.failed += 1
            stats.conflicts.append({"id": int(row["id"]), "string_id": sid, "reason": reason})
            stats.warnings.append(warning)

        def _precheck(w: dict) -> tuple[Any | None, str]:
            row = w["row"]
            sid = int(w["id"])
            if self.strict_commit and int(row.get("project") or 0) != project:
                return None, "missing"
            item = _get(self.client, sid)
            if item is None:
                return None, "string_missing"
            if self.strict_commit:
                reason = _identity(row, item, project)
                if reason:
                    return None, reason
            else:
                if item.original != row["original"]:
                    return None, "source_changed"
                if row.get("file_id") and item.file_id and item.file_id != row["file_id"]:
                    return None, "file_changed"
                key = str(row.get("key_name") or "")
                if key and item.key != key and not (
                    len(key) == 200 and len(item.key) > 200 and item.key.startswith(key)
                ):
                    return None, "key_changed"
            if item.stage != Stage.UNTRANSLATED or item.translation:
                return None, "translation_or_stage_changed"
            return item, ""

        if dry_run:
            checked_dry: list[dict] = []
            for w in pending_writes:
                row = w["row"]
                sid = int(w["id"])
                try:
                    _before, reason = _precheck(w)
                except Exception as exc:  # noqa: BLE001
                    _record_conflict(row, sid, "preread_failed", f"词条 {sid} 写前复核失败（{type(exc).__name__}: {exc}）")
                    continue
                if reason:
                    _record_conflict(row, sid, reason, f"词条 {sid} 未通过写前校验（{reason}），跳过写入")
                else:
                    checked_dry.append(w)
            if checked_dry:
                latest_dry = {
                    r["id"]: r
                    for r in self.store.blocked_get_by_ids(
                        [int(w["row"]["id"]) for w in checked_dry], project=project
                    )
                }
                for w in checked_dry:
                    row = w["row"]
                    sid = int(w["id"])
                    if not _snapshot_matches(row, latest_dry.get(int(row["id"]))):
                        _record_conflict(
                            row, sid, "queue_changed", f"词条 {sid} 本地待复核记录已变更（queue_changed），跳过写入"
                        )
                    else:
                        stats.would_write += 1
            return

        for start in range(0, len(pending_writes), WRITE_CHUNK):
            part = pending_writes[start : start + WRITE_CHUNK]
            lock_ctx = self.write_lock if self.write_lock is not None else contextlib.nullcontext()
            with lock_ctx:
                checked: list[tuple[dict, Any]] = []
                row_ids = [int(w["row"]["id"]) for w in part]
                latest_pre = {r["id"]: r for r in self.store.blocked_get_by_ids(row_ids, project=project)}
                for w in part:
                    row = w["row"]
                    sid = int(w["id"])
                    if not _snapshot_matches(row, latest_pre.get(int(row["id"]))):
                        _record_conflict(
                            row, sid, "queue_changed", f"词条 {sid} 本地待复核记录已变更（queue_changed），跳过写入"
                        )
                        continue
                    try:
                        before, reason = _precheck(w)
                    except Exception as exc:  # noqa: BLE001
                        _record_conflict(row, sid, "preread_failed", f"词条 {sid} 写前复核失败（{type(exc).__name__}: {exc}）")
                        continue
                    if reason:
                        _record_conflict(row, sid, reason, f"词条 {sid} 未通过写前校验（{reason}），跳过写入")
                        continue
                    checked.append((w, before))

                if not checked:
                    continue

                # 平台预读期间独立进程可能已编辑或丢弃该记录；发出写入前再次核对完整队列快照
                latest_now = {
                    r["id"]: r
                    for r in self.store.blocked_get_by_ids(
                        [int(w["row"]["id"]) for w, _ in checked], project=project
                    )
                }
                ready: list[tuple[dict, Any]] = []
                for w, before in checked:
                    row = w["row"]
                    sid = int(w["id"])
                    if not _snapshot_matches(row, latest_now.get(int(row["id"]))):
                        _record_conflict(
                            row, sid, "queue_changed", f"词条 {sid} 写前本地待复核记录已变更（queue_changed），跳过写入"
                        )
                        continue
                    ready.append((w, before))

                if not ready:
                    continue

                payload = [
                    {"id": int(w["id"]), "translation": w["translation"], "stage": int(w["stage"])}
                    for w, _ in ready
                ]
                try:
                    self.client.batch_edit_strings(payload, chunk=WRITE_CHUNK, idempotent=False)
                except Exception as exc:  # noqa: BLE001 - 响应可能丢失，仍逐条回读确认实际落地状态
                    stats.warnings.append(
                        f"复核写回平台异常（{type(exc).__name__}: {exc}），将逐条回读核对结果"
                    )

                tm_rows: list[tuple[str, str]] = []
                written_events: list[dict] = []
                unconfirmed_n = 0
                for w, before in ready:
                    sid = int(w["id"])
                    row = w["row"]
                    try:
                        saved = _get(self.client, sid)
                        matched = (
                            saved is not None
                            and saved.original == row["original"]
                            and saved.translation == w["translation"]
                            and int(saved.stage) == int(w["stage"])
                            and (
                                not self.strict_commit
                                or (not _identity(row, saved, project) and saved.key == before.key)
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        stats.warnings.append(f"词条 {sid} 写后回读失败（{type(exc).__name__}: {exc}）")
                        matched = False
                    if not matched:
                        unconfirmed_n += 1
                        continue
                    # 平台写入已回读确认：先记录不可撤销的平台侧账本/TM/进度，再以条件快照更新本地队列
                    if (w["original"] or "").strip() and (w["translation"] or "").strip():
                        tm_rows.append((w["original"], w["translation"]))
                    fid = int(row.get("file_id") or getattr(before, "file_id", 0) or 0)
                    if fid > 0 and touched_files is not None:
                        touched_files.add(fid)
                    self.store.ledger_mark(
                        self.name,
                        str(sid),
                        "write",
                        f"blocked_review_{w['decision']}",
                        replace=True,
                        project=project,
                        file_id=fid,
                    )
                    written_events.append(
                        {
                            "id": sid,
                            "translation": w["translation"],
                            "status": "written",
                            "stage": int(w["stage"]),
                        }
                    )
                    is_fix = w["decision"] == "fix"
                    try:
                        updated = _set_if_pending(
                            self.store,
                            row,
                            status="approved",
                            translation=w["translation"] if is_fix else None,
                            review_decision=w["decision"],
                            review_note=w["note"],
                        )
                    except sqlite3.Error as exc:
                        _record_conflict(
                            row,
                            sid,
                            "queue_update_failed",
                            f"词条 {sid} 已写入平台，但本地待复核队列更新失败：{exc}",
                        )
                        continue
                    if updated is None:
                        _record_conflict(
                            row,
                            sid,
                            "queue_changed_after_write",
                            f"词条 {sid} 已写入平台，但期间本地待复核记录已被其他进程修改（queue_changed_after_write），已保留本地变更",
                        )
                if unconfirmed_n > 0:
                    stats.failed += unconfirmed_n
                    stats.warnings.append(
                        f"复核写回未全部确认：提交 {len(ready)} 条，回读确认 {len(written_events)} 条，其余保留在待复核队列"
                    )
                if tm_rows:
                    self.store.tm_add_many(tm_rows, project=project, origin="blocked_review")
                self.store.ledger_commit()
                stats.written += len(written_events)
                if on_items is not None and written_events:
                    for i in range(0, len(written_events), ITEM_EVENT_CHUNK):
                        on_items(written_events[i : i + ITEM_EVENT_CHUNK])

    def run(
        self,
        *,
        ids: Sequence[int] | None = None,
        limit: int = 200,
        kind: str = "all",
        q: str = "",
        dry_run: bool = False,
        on_items: Callable[[list[dict]], None] | None = None,
    ) -> BlockedReviewStats:
        stats = BlockedReviewStats(dry_run=dry_run)
        proj = self.client.project_id or None
        if ids:
            raw_rows = self.store.blocked_get_by_ids(ids, project=proj)
            rows = [r for r in raw_rows if r.get("status") == "pending"]
            skipped_done = len(raw_rows) - len(rows)
            if skipped_done > 0:
                msg = f"已跳过 {skipped_done} 条已放行/已丢弃记录，仅复核待处理条目"
                stats.warnings.append(msg)
                if self.log is not None:
                    self.log(msg)
        else:
            raw_limit = int(limit) if limit is not None else 0
            cap: int | None = None if raw_limit <= 0 else raw_limit
            rows = []
            offset = 0
            total_pending = 0
            while cap is None or len(rows) < cap:
                want = 500 if cap is None else min(500, cap - len(rows))
                page = self.store.blocked_list(
                    project=proj,
                    status="pending",
                    q=q,
                    kind=kind,
                    limit=want,
                    offset=offset,
                    include_counts=False,
                )
                total_pending = int(page.get("total") or 0)
                batch_rows = page.get("items") or []
                if not batch_rows:
                    break
                rows.extend(batch_rows)
                offset += len(batch_rows)
                if len(batch_rows) < want:
                    break
            if total_pending > len(rows):
                scope_label = "当前筛选" if ((kind and kind != "all") or (q or "").strip()) else "当前"
                msg = f"{scope_label}共有 {total_pending} 条待复核，本轮按上限处理前 {len(rows)} 条，其余可再次执行"
                stats.warnings.append(msg)
                if self.log is not None:
                    self.log(msg)
        stats.fetched = len(rows)
        if not rows:
            return stats

        batch_items = min(max(1, int(self.cfg.translate.batch_size)), DEFAULT_REVIEW_BATCH_SIZE)
        cfg_chars = int(getattr(self.cfg.translate, "batch_max_chars", DEFAULT_REVIEW_MAX_CHARS))
        # 复核单批字符上限封顶 DEFAULT_REVIEW_MAX_CHARS，防止用户把翻译设为 30000 拖慢复核推理
        max_chars = (
            min(cfg_chars, DEFAULT_REVIEW_MAX_CHARS)
            if cfg_chars > 0
            else DEFAULT_REVIEW_MAX_CHARS
        )
        conc = max(1, int(self.cfg.llm.concurrency))
        init_batches = _plan_review_batches(rows, batch_items, max_chars, conc)
        # 待派发队列元素：(batch_rows, split_depth)
        queue: list[tuple[list[dict], int]] = [(b, 0) for b in init_batches]
        stats.llm_batches = len(queue)
        if self.log is not None:
            self.log(
                f"复核切分为 {len(queue)} 批（每批≤{batch_items} 条 / ≤{max_chars} 字符，并发度 {conc}）"
            )

        pending_writes: list[dict] = []
        touched_files: set[int] = set()
        stop_dispatch = False
        fatal_exc: BaseException | None = None

        terms = self.store.term_all(project=self.client.project_id)
        in_flight: dict[Future, tuple[list[dict], int]] = {}
        with ThreadPoolExecutor(max_workers=conc) as pool:
            def _submit_next() -> bool:
                if not queue:
                    return False
                b, depth = queue.pop(0)
                ctx_copy = contextvars.copy_context()
                fut = pool.submit(ctx_copy.run, self._review_batch, b, terms=terms, on_item=on_items)
                in_flight[fut] = (b, depth)
                return True

            while len(in_flight) < conc and queue:
                if self.cancel_check is not None and self.cancel_check():
                    stop_dispatch = True
                    break
                _submit_next()

            while in_flight:
                done_set, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                for fut in done_set:
                    batch, depth = in_flight.pop(fut)
                    try:
                        w_list, m_list, g_rej, fail_n, err = fut.result()
                    except LLMNotConfigured as exc:
                        fatal_exc = exc
                        stop_dispatch = True
                        continue
                    except Exception as exc:  # noqa: BLE001
                        w_list, m_list, g_rej, fail_n, err = [], [], 0, len(batch), f"{type(exc).__name__}: {exc}"

                    if err.startswith("BudgetExceeded"):
                        stats.budget_stopped = True
                        stop_dispatch = True
                        self._note_error(stats, err)
                        continue

                    # 整批模型调用/解析失败且条数 >= 2 且未超拆批深度 → 自动对半拆分重试，避免长尾超时报废整批
                    if err and not w_list and not m_list and len(batch) >= 2 and depth < MAX_SPLIT_DEPTH and not stop_dispatch:
                        mid = len(batch) // 2
                        left, right = batch[:mid], batch[mid:]
                        queue.insert(0, (right, depth + 1))
                        queue.insert(0, (left, depth + 1))
                        stats.llm_batches += 2
                        if self.log is not None:
                            self.log(
                                f"复核批次（{len(batch)} 条）失败（{err[:80]}），已自动对半拆分为 {len(left)}+{len(right)} 条并发重试"
                            )
                        continue

                    if err:
                        self._note_error(stats, err)
                    stats.guard_rejected += g_rej
                    stats.failed += fail_n

                    for w in w_list:
                        if w["decision"] == "fix":
                            stats.fixed += 1
                        else:
                            stats.approved += 1
                        if len(stats.samples) < 20:
                            stats.samples.append(
                                {
                                    "id": int(w["id"]),
                                    "decision": w["decision"],
                                    "note": w["note"][:120],
                                    "original": (w["original"] or "")[:100],
                                }
                            )
                    pending_writes.extend(w_list)

                    for m in m_list:
                        stats.manual += 1
                        row = m["row"]
                        if not dry_run:
                            import sqlite3

                            from .blocked_ops import _set_if_pending

                            sid = int(row["string_id"])
                            try:
                                updated = _set_if_pending(
                                    self.store,
                                    row,
                                    status="pending",
                                    review_decision="manual",
                                    review_note=m["note"],
                                )
                            except sqlite3.Error as exc:
                                stats.failed += 1
                                stats.conflicts.append(
                                    {"id": int(row["id"]), "string_id": sid, "reason": "queue_update_failed"}
                                )
                                stats.warnings.append(f"词条 {sid} 标记人工复核失败（{exc}）")
                            else:
                                if updated is None:
                                    stats.failed += 1
                                    stats.conflicts.append(
                                        {"id": int(row["id"]), "string_id": sid, "reason": "queue_changed"}
                                    )
                                    stats.warnings.append(
                                        f"词条 {sid} 判为人工复核时本地记录已被其他进程修改（queue_changed），已保留本地变更"
                                    )
                        if len(stats.samples) < 20:
                            stats.samples.append(
                                {
                                    "id": int(row["string_id"]),
                                    "decision": "manual",
                                    "note": m["note"][:120],
                                    "original": (row.get("original") or "")[:100],
                                }
                            )

                if not stop_dispatch and self.cancel_check is not None and self.cancel_check():
                    stop_dispatch = True
                    if self.log is not None:
                        self.log(f"检测到取消请求，停止派发剩余 {len(queue)} 个复核批次")

                if len(pending_writes) >= WRITE_CHUNK:
                    to_flush = list(pending_writes)
                    pending_writes.clear()
                    self._commit_writes(
                        to_flush, stats, dry_run=dry_run, on_items=on_items, touched_files=touched_files
                    )

                if stop_dispatch:
                    for rem in list(in_flight.keys()):
                        rem.cancel()
                else:
                    while len(in_flight) < conc and queue:
                        if self.cancel_check is not None and self.cancel_check():
                            stop_dispatch = True
                            break
                        _submit_next()

        if fatal_exc is not None:
            raise fatal_exc

        if pending_writes:
            self._commit_writes(
                pending_writes, stats, dry_run=dry_run, on_items=on_items, touched_files=touched_files
            )

        if not dry_run and touched_files and hasattr(self.client, "sync_file_progress"):
            try:
                ps = self.client.sync_file_progress(sorted(touched_files))
                stats.progress_synced = int(ps.get("synced") or 0)
                if ps.get("forbidden"):
                    stats.warnings.append("复核已写回，但当前账号非管理员无法自动刷新文件进度统计")
                elif self.log is not None and stats.progress_synced > 0:
                    self.log(f"已自动刷新 {stats.progress_synced} 个受影响文件的平台进度统计")
            except Exception as exc:  # noqa: BLE001
                stats.warnings.append(f"自动刷新平台文件进度失败：{exc}")

        for note in getattr(self.llm, "json_warnings", []) or []:
            if note not in stats.warnings:
                stats.warnings.append(note)

        if dry_run and stats.would_write:
            stats.warnings.append("演练模式：仅预览 Agent 复核判定，未修改平台与待复核队列")

        return stats
