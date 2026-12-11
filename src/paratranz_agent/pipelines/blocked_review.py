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
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Sequence

from ..config import AgentConfig
from ..errors import BudgetExceeded
from ..llm import BaseLLM, LLMError, LLMNotConfigured, build_messages, extract_json
from ..models import Stage
from ..qa import check_blocked_review_safety

if TYPE_CHECKING:  # pragma: no cover
    from ..client import ParaTranzClient
    from ..store import Store

WRITE_CHUNK = 500
ITEM_EVENT_CHUNK = 50
DEFAULT_REVIEW_BATCH_SIZE = 20
DEFAULT_REVIEW_MAX_CHARS = 6000

BLOCKED_REVIEW_SYSTEM = """你是资深游戏本地化质检专家，负责复核「因占位符/变量数量不一致被规则拦截」的英文→简体中文译文。

每条输入包含 `id`、`original`（英文原文）、`translation`（待复核译文）、`reason`（拦截原因）。
请逐条比对原文与译文，输出严格裁决：

1. `approve`（原样放行）：
   - 仅当译文质量合格、语义完整，且被拦的**唯一原因**是中文自然表达省略了重复出现的主语/物主代词/宾语代词插值变量（如 `{{girl.pronouns.subject}}`、`{{girl.pronouns.possessive}}`、`{{girl.pronouns.possessiveDet}}` 等），不造成人称歧义、不丢失人名/物品/数值/条件控制标签，且**不存在任何变量拼写错误或首字母大小写错误**。
2. `fix`（修正后放行）：
   - 译文整体可用，但存在可明确修复的问题，例如：
     * 变量首字母大小写写错（如把 `{{girl.pronouns.Subject}}` 误写成 `{{girl.pronouns.subject}}`）→ 必须改回与原文完全一致的大小写；
     * 遗漏了不可省略的人物名、物品名、数值、条件标签（如 `{if ...}`/`{/if}`、`%s`、`\\N[1]`、`{{girl.name}}`）→ 补回正确变量并保持语句自然；
     * 省略代词导致指代不清 → 补回对应变量。
   - 判 `fix` 时必须在 `translation` 字段给出**完整修正后的中文译文**（不是片段，不解释）。
3. `manual`（留待人工复核）：
   - 译文为空、严重漏译/错译、上下文不足以判断、或控制流结构复杂无法确保安全修复 → 留给人工处理，在 `note` 中简明说明原因。

硬性底线：
- 严禁放行任何变量拼写错误或大小写不匹配的译文（必须用 `fix` 修正或判 `manual`）。
- 拿不准时宁可判 `manual`，绝不勉强放行。

输出格式：严格 JSON，形如：
{"items":[{"id":1,"decision":"approve|fix|manual","translation":"<仅 fix 时填完整修正译文，其余留空串>","note":"<30字以内简明中文理由>"}]}"""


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
    budget_stopped: bool = False
    dry_run: bool = False
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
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
            "budget_stopped": self.budget_stopped,
            "dry_run": self.dry_run,
            "errors": self.errors,
            "warnings": self.warnings,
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

    def _build_messages(self, batch: Sequence[dict]) -> list[dict[str, str]]:
        payload = {
            "project_style": self.cfg.project.style,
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
                self._build_messages(batch),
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
                unsafe = check_blocked_review_safety(orig, old_tr)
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
                unsafe = check_blocked_review_safety(orig, fixed_tr)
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
    ) -> None:
        if not pending_writes:
            return
        if dry_run:
            stats.would_write += len(pending_writes)
            return
        for start in range(0, len(pending_writes), WRITE_CHUNK):
            part = pending_writes[start : start + WRITE_CHUNK]
            payload = [
                {"id": int(w["id"]), "translation": w["translation"], "stage": int(w["stage"])}
                for w in part
            ]
            try:
                lock_ctx = self.write_lock if self.write_lock is not None else contextlib.nullcontext()
                with lock_ctx:
                    done = self.client.batch_edit_strings(payload, chunk=WRITE_CHUNK)
            except Exception as exc:  # noqa: BLE001 - 单块写入失败保留队列状态
                stats.failed += len(part)
                stats.warnings.append(
                    f"复核写回平台失败（{type(exc).__name__}: {exc}），{len(part)} 条仍保留在待复核队列"
                )
                break
            confirmed = set(int(x) for x in done) if done else set()
            if not confirmed and done.reported >= len(part):
                confirmed = {int(w["id"]) for w in part}
            if not confirmed:
                stats.failed += len(part)
                stats.warnings.append(
                    f"平台未确认复核写入（报告更新 {done.reported} 条），{len(part)} 条仍保留在待复核队列"
                )
                continue
            unconfirmed_n = len(part) - len(confirmed)
            if unconfirmed_n > 0:
                stats.failed += unconfirmed_n
                stats.warnings.append(
                    f"复核写回不完整：提交 {len(part)} 条，平台确认 {len(confirmed)} 条，其余保留在待复核队列"
                )
            tm_rows: list[tuple[str, str]] = []
            written_events: list[dict] = []
            for w in part:
                sid = int(w["id"])
                if sid not in confirmed:
                    continue
                row = w["row"]
                is_fix = w["decision"] == "fix"
                self.store.blocked_set_review(
                    int(row["id"]),
                    decision=w["decision"],
                    note=w["note"],
                    translation=w["translation"] if is_fix else None,
                    status="approved",
                    project=self.client.project_id,
                )
                if (w["original"] or "").strip() and (w["translation"] or "").strip():
                    tm_rows.append((w["original"], w["translation"]))
                self.store.ledger_mark(
                    self.name,
                    str(sid),
                    "write",
                    f"blocked_review_{w['decision']}",
                    replace=True,
                    project=self.client.project_id,
                    file_id=int(row.get("file_id") or 0),
                )
                written_events.append(
                    {
                        "id": sid,
                        "translation": w["translation"],
                        "status": "written",
                        "stage": int(w["stage"]),
                    }
                )
            if tm_rows:
                self.store.tm_add_many(tm_rows, project=self.client.project_id, origin="blocked_review")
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
            cap = max(1, min(2000, int(limit)))
            rows = []
            offset = 0
            total_pending = 0
            while len(rows) < cap:
                page = self.store.blocked_list(
                    project=proj,
                    status="pending",
                    limit=min(500, cap - len(rows)),
                    offset=offset,
                )
                total_pending = int(page.get("total") or 0)
                batch_rows = page.get("items") or []
                if not batch_rows:
                    break
                rows.extend(batch_rows)
                offset += len(batch_rows)
                if len(batch_rows) < 500:
                    break
            if total_pending > len(rows):
                msg = f"当前共有 {total_pending} 条待复核，本轮按上限处理前 {len(rows)} 条，其余可再次执行"
                stats.warnings.append(msg)
                if self.log is not None:
                    self.log(msg)
        stats.fetched = len(rows)
        if not rows:
            return stats

        batch_items = min(max(1, int(self.cfg.translate.batch_size)), DEFAULT_REVIEW_BATCH_SIZE)
        max_chars = int(getattr(self.cfg.translate, "batch_max_chars", DEFAULT_REVIEW_MAX_CHARS))
        if max_chars <= 0:
            max_chars = DEFAULT_REVIEW_MAX_CHARS
        batches = _chunk_rows(rows, batch_items, max_chars)
        stats.llm_batches = len(batches)
        conc = max(1, int(self.cfg.llm.concurrency))

        pending_writes: list[dict] = []
        stop_dispatch = False
        fatal_exc: BaseException | None = None

        next_idx = 0
        in_flight: dict[Future, list[dict]] = {}
        with ThreadPoolExecutor(max_workers=conc) as pool:
            def _submit_next() -> bool:
                nonlocal next_idx
                if next_idx >= len(batches):
                    return False
                b = batches[next_idx]
                next_idx += 1
                ctx_copy = contextvars.copy_context()
                fut = pool.submit(ctx_copy.run, self._review_batch, b, on_item=on_items)
                in_flight[fut] = b
                return True

            while len(in_flight) < conc and next_idx < len(batches):
                if self.cancel_check is not None and self.cancel_check():
                    stop_dispatch = True
                    break
                _submit_next()

            while in_flight:
                done_set, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                for fut in done_set:
                    batch = in_flight.pop(fut)
                    try:
                        w_list, m_list, g_rej, fail_n, err = fut.result()
                    except LLMNotConfigured as exc:
                        fatal_exc = exc
                        stop_dispatch = True
                        continue
                    except Exception as exc:  # noqa: BLE001
                        stats.failed += len(batch)
                        self._note_error(stats, f"{type(exc).__name__}: {exc}")
                        continue

                    if err.startswith("BudgetExceeded"):
                        stats.budget_stopped = True
                        stop_dispatch = True
                        self._note_error(stats, err)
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
                            self.store.blocked_set_review(
                                int(row["id"]),
                                decision="manual",
                                note=m["note"],
                                project=proj,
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
                        self.log(f"检测到取消请求，停止派发剩余 {len(batches) - next_idx} 个复核批次")

                if len(pending_writes) >= WRITE_CHUNK:
                    to_flush = list(pending_writes)
                    pending_writes.clear()
                    self._commit_writes(to_flush, stats, dry_run=dry_run, on_items=on_items)

                if stop_dispatch:
                    for rem in list(in_flight.keys()):
                        rem.cancel()
                else:
                    while len(in_flight) < conc and next_idx < len(batches):
                        if self.cancel_check is not None and self.cancel_check():
                            stop_dispatch = True
                            break
                        _submit_next()

        if fatal_exc is not None:
            raise fatal_exc

        if pending_writes:
            self._commit_writes(pending_writes, stats, dry_run=dry_run, on_items=on_items)

        for note in getattr(self.llm, "json_warnings", []) or []:
            if note not in stats.warnings:
                stats.warnings.append(note)

        if dry_run and stats.would_write:
            stats.warnings.append("演练模式：仅预览 Agent 复核判定，未修改平台与待复核队列")

        return stats
