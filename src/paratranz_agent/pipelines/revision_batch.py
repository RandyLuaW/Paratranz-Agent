"""Controlled revisions of already translated strings.

ParaTranz has no conditional batch edit. Fresh reads reduce the race between
reading and writing, and readback verifies the result. Prior chunks may remain
applied after a later conflict. Reuse the original batch and state to resume.
"""
from __future__ import annotations

import heapq
import json
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, BinaryIO, Literal

import httpx
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    ValidationError,
)

from ..client import ParaTranzClient, ParaTranzError
from ..config import AgentConfig
from ..mirror import unique_object
from ..models import StringItem, string_view
from ..qa import candidate_qa, name_terms
from ..server.extraction.errors import ExtractionError
from ..server.extraction.paths import is_reparse_or_link, resolve_state_child
from ..store import Store
from ..string_query import _row_matches_query, lookup_strings_batch
from .translation_batch import GlossaryEntry, _digest, _terms

MAX_ITEMS = 500
CHUNK = 100
STAGES = (1, 2, 3, 5)
BATCH_ID = re.compile(r"[0-9a-f]{64}")
Identifier = Annotated[str, Field(pattern=f"^{BATCH_ID.pattern}$")]
FAILURES = (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError)


def _revision_stage(value: int) -> int:
    if value not in STAGES:
        raise ValueError("修订阶段须为 1、2、3 或 5")
    return value


Stage = Annotated[int, AfterValidator(_revision_stage)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, validate_assignment=True)


class Revision(_Strict):
    id: PositiveInt
    file_id: PositiveInt
    file_name: str
    key: str
    original: str
    context: str
    base_translation: str
    base_stage: Stage
    new_translation: str
    target_stage: Stage
    reason: str

    @property
    def changed(self) -> bool:
        return (self.new_translation, self.target_stage) != (self.base_translation, self.base_stage)


class RevisionBatch(_Strict):
    format: Literal["ptz.revision.v1"]
    ok: bool
    mock: bool
    project_id: PositiveInt
    source_lang: str
    target_lang: str
    allow_reviewed: bool
    terms: list[GlossaryEntry]
    items: list[Revision] = Field(max_length=MAX_ITEMS)
    truncated: bool
    batch_id: Identifier

    def identity(self, cfg: AgentConfig) -> str:
        immutable = self.model_dump(exclude={
            "batch_id": True,
            "items": {"__all__": {"new_translation", "target_stage", "reason"}},
        })
        immutable["endpoint"] = "mock" if self.mock else cfg.api.base_url.rstrip("/")
        return _digest(immutable)


def _json_file(path: Path):
    return json.loads(path.read_text("utf-8-sig"), object_pairs_hook=unique_object)


def read_queries(path: Path) -> list:
    raw = _json_file(path)
    if isinstance(raw, dict) and raw.keys() == {"queries"}:
        raw = raw["queries"]
    if not isinstance(raw, list) or not raw:
        raise ValueError("查询清单须为非空 JSON 数组或包含 queries 数组的对象")
    return raw


def _check_batch(batch: RevisionBatch, cfg: AgentConfig, project: int, mock: bool) -> None:
    if (batch.project_id, batch.mock, batch.source_lang, batch.target_lang) != (
        project, mock, cfg.project.source_lang, cfg.project.target_lang,
    ):
        raise ValueError("批次项目、模拟模式或语言与当前配置不一致")
    if not batch.ok:
        raise ValueError("需要完整的成功导出批次")
    if len({r.id for r in batch.items}) != len(batch.items) or len({
        (r.file_id, r.key) for r in batch.items
    }) != len(batch.items):
        raise ValueError("批次包含重复 ID 或同文件 key")
    if len({t.term for t in batch.terms}) != len(batch.terms):
        raise ValueError("批次术语重复")
    for row in batch.items:
        if not all(s.strip() for s in (row.key, row.file_name, row.original, row.base_translation)):
            raise ValueError(f"词条 #{row.id} 缺少定位、原文或基线译文")
        if row.base_stage == 5 and not batch.allow_reviewed:
            raise ValueError(f"词条 #{row.id} 的已审核基线未获导出授权")
        row.new_translation.encode("utf-8")
        row.reason.encode("utf-8")
    if batch.identity(cfg) != batch.batch_id:
        raise ValueError("批次快照或平台地址变化，仅允许编辑 new_translation、target_stage 和 reason")


def read_batch(path: Path, cfg: AgentConfig, project: int, mock: bool) -> RevisionBatch:
    try:
        batch = RevisionBatch.model_validate(_json_file(path))
    except ValidationError as exc:
        bad = exc.errors(include_input=False)[0]
        raise ValueError(f"修订批次字段非法 {bad['loc']} {bad['type']}") from exc
    _check_batch(batch, cfg, project, mock)
    return batch


def _file_names(client: ParaTranzClient) -> dict[int, str]:
    files = client.list_files()
    names = {f.id: f.name for f in files}
    if len(names) != len(files):
        raise RuntimeError("平台返回了重复文件 ID")
    return names


def _require_state(item: StringItem) -> None:
    if not {"key", "original", "stage", "translation"} <= item.model_fields_set:
        raise RuntimeError(f"平台词条 #{item.id} 缺少核对所需字段")


def _belongs(item: StringItem, project: int) -> bool:
    if not isinstance(item.file, dict):
        return item.file is None or item.file == item.file_id
    fid = item.file.get("id")
    owner = item.file.get("project")
    if isinstance(owner, dict):
        owner = owner.get("id")
    return ((fid is None or str(fid) == str(item.file_id))
            and (owner is None or str(owner) == str(project)))


def _fetch(client: ParaTranzClient, sid: int) -> StringItem | None:
    try:
        item = client.get_string(sid)
    except ParaTranzError as exc:
        if exc.status == 404:
            return None
        raise
    _require_state(item)
    return item


def export_batch(client: ParaTranzClient, cfg: AgentConfig, store: Store | None, *,
                 mock: bool, limit: int, ids: Sequence[int] = (),
                 queries: Sequence[dict] = (), file_id: int | None = None,
                 stage: int | None = None, query: str = "", allow_reviewed: bool = False,
                 redact_note: Callable[[str], str] | None = None) -> RevisionBatch:
    if not 1 <= limit <= MAX_ITEMS:
        raise ValueError("limit 超出修订批次范围")
    if stage is not None and (stage not in STAGES or (stage == 5 and not allow_reviewed)):
        raise ValueError("只支持已译阶段 1/2/3/5，阶段 5 需 --allow-reviewed")
    if ids and queries:
        raise ValueError("--id 与 --input 不可同时使用")
    if (ids or queries) and query.strip():
        raise ValueError("-q 仅用于按范围筛选")
    if len(ids or queries) > limit:
        raise ValueError("精确选择的数量超过 --limit")

    files = _file_names(client)
    if file_id is not None and file_id not in files:
        raise ValueError("指定文件不存在")
    normalized = []
    if queries:
        lookup = lookup_strings_batch(client, queries, default_file_id=file_id, default_stage=stage)
        ids = []
        for i, row in enumerate(lookup["results"], 1):
            if row["status"] != "matched":
                raise ValueError(f"第 {i} 个查证条件没有唯一匹配")
            ids.append(row["items"][0]["id"])
            normalized.append(row["query"])
    explicit = bool(ids)
    if explicit:
        if len(set(ids)) != len(ids) or any(sid <= 0 for sid in ids):
            raise ValueError("精确选择含重复或非法 ID")
        picked = []
        for i, sid in enumerate(ids):
            s = _fetch(client, sid)
            if s is None or s.id != sid:
                raise ValueError(f"词条 #{sid} 不存在或身份已变化")
            if normalized and not _row_matches_query(string_view(s), normalized[i]):
                raise ValueError(f"第 {i + 1} 个查证条件的匹配已变化")
            picked.append(s)
        candidates: Iterator[StringItem] = iter(picked)
    else:
        candidates = client.iter_strings(
            file=[file_id] if file_id is not None else None, stage=stage, strict=True,
        )

    rows = []
    truncated = False
    needle = query.strip().casefold()
    for s in candidates:
        _require_state(s)
        fid = s.file_id
        if fid is None or fid not in files or not _belongs(s, client.project_id):
            raise ValueError(f"平台词条 #{s.id} 文件归属不明")
        eligible = (
            (file_id is None or fid == file_id)
            and (stage is None or s.stage == stage)
            and s.stage in STAGES and (allow_reviewed or s.stage != 5)
            and bool(s.translation.strip())
        )
        if not eligible:
            if explicit:
                raise ValueError(f"词条 #{s.id} 不符合修订导出条件")
            continue
        if needle and not any(needle in value.casefold() for value in (
            s.key, s.original, s.translation, s.context or "",
        )):
            continue
        if len(rows) == limit:
            truncated = True
            break
        rows.append(revision_row(s, fid, files[fid]))
    terms = _terms(client, store, [r.original for r in rows], cfg) if rows else []
    return build_batch(cfg, client.project_id, mock=mock, rows=rows, terms=terms,
                       allow_reviewed=allow_reviewed, truncated=truncated, redact_note=redact_note)


def revision_row(s: StringItem, fid: int, file_name: str, *, reason: str = "") -> Revision:
    """新草稿只记录基线和说明，不自动改动译文或阶段。"""
    return Revision(
        id=s.id, file_id=fid, file_name=file_name, key=s.key, original=s.original,
        context=s.context or "", base_translation=s.translation, base_stage=s.stage,
        new_translation=s.translation, target_stage=s.stage, reason=reason,
    )


def build_batch(cfg: AgentConfig, project: int, *, mock: bool, rows: list[Revision],
                terms: list[GlossaryEntry], allow_reviewed: bool, truncated: bool,
                redact_note: Callable[[str], str] | None = None) -> RevisionBatch:
    """用同一套快照、身份与结构校验封装所有修订草稿。"""
    if redact_note:
        for term in terms:
            if term.note:
                term.note = redact_note(term.note)
    batch = RevisionBatch(
        format="ptz.revision.v1", ok=True, mock=mock, project_id=project,
        source_lang=cfg.project.source_lang, target_lang=cfg.project.target_lang,
        allow_reviewed=allow_reviewed, items=rows, truncated=truncated, batch_id="0" * 64,
        terms=terms,
    )
    batch.batch_id = batch.identity(cfg)
    _check_batch(batch, cfg, project, mock)
    return batch


def validate_batch(batch: RevisionBatch, cfg: AgentConfig, *,
                   allow_stage_upgrade: bool = False) -> dict:
    glossary = {t.term: t.model_dump() for t in batch.terms}
    names = name_terms(glossary) if cfg.translate.enforce_terms else {}
    findings, unchanged = [], []
    blocked = invalid = ready = 0
    for row in batch.items:
        if not row.changed:
            unchanged.append(row.id)
            continue
        if not row.new_translation.strip():
            invalid += 1
            findings.append({"id": row.id, "reason": "blank_translation"})
            continue
        if row.target_stage > row.base_stage and not allow_stage_upgrade:
            invalid += 1
            findings.append({"id": row.id, "reason": "stage_upgrade_requires_opt_in"})
            continue
        report = candidate_qa(row.original, row.new_translation, cfg.review, glossary, names)
        if report.issues:
            findings.append({"id": row.id, "passed": report.ok,
                             "issues": [issue.as_dict() for issue in report.issues]})
        if report.ok:
            ready += 1
        else:
            blocked += 1
    return {
        "ok": not (invalid or blocked), "batch_id": batch.batch_id, "total": len(batch.items),
        "unchanged": unchanged, "changed": len(batch.items) - len(unchanged), "passed": ready,
        "invalid": invalid, "blocked": blocked, "findings": findings, "term_count": len(glossary),
    }


_Outcome = Literal["intent", "written", "recovered", "unconfirmed", "not_sent"]


class AuditEvent(_Strict):
    timestamp_ns: PositiveInt
    batch_id: Identifier
    project_id: PositiveInt
    id: PositiveInt
    file_id: PositiveInt
    base_stage: Stage
    target_stage: Stage
    outcome: _Outcome


def _audit_path(state: Path, batch_id: str | None = None) -> Path:
    if is_reparse_or_link(state):
        raise ValueError("拒绝使用符号链接或目录联接作为修订状态目录")
    parts = ("revisions",)
    if batch_id is not None:
        if not BATCH_ID.fullmatch(batch_id):
            raise ValueError("batch_id 格式非法")
        parts += (batch_id + ".jsonl",)
    try:
        path = resolve_state_child(state, *parts, what="修订审计路径")
    except ExtractionError as exc:
        raise ValueError(str(exc)) from exc
    if path.exists() and not (path.is_file() if batch_id else path.is_dir()):
        raise ValueError("修订审计路径类型非法")
    if batch_id and path.exists() and path.stat().st_nlink > 1:
        raise ValueError("拒绝使用硬链接作为修订审计日志")
    return path


def _audit_events(stream: BinaryIO, batch_id: str, *, repair_tail: bool = False) -> Iterator[AuditEvent]:
    while True:
        offset = stream.tell()
        line = stream.readline()
        if not line:
            return
        if not line.endswith(b"\n"):
            # A crash can leave only part of the last event. The writer can
            # remove it under the exclusive lock; audit reads never edit it.
            if repair_tail:
                stream.truncate(offset)
            return
        try:
            event = AuditEvent.model_validate(json.loads(line, object_pairs_hook=unique_object))
        except ValueError as exc:
            raise RuntimeError("修订审计日志存在无效记录") from exc
        if event.batch_id != batch_id:
            raise RuntimeError("修订审计日志与批次不一致")
        yield event


def audit(state: Path, *, batch_id: str | None = None, limit: int = 50) -> list[dict]:
    if not 1 <= limit <= MAX_ITEMS:
        raise ValueError("limit 超出修订审计范围")
    root = _audit_path(state)
    if batch_id is not None:
        paths = [_audit_path(state, batch_id)]
    elif root.is_dir():
        paths = [_audit_path(state, p.stem) for p in root.iterdir()
                 if p.suffix == ".jsonl" and BATCH_ID.fullmatch(p.stem)]
    else:
        paths = []

    def events():
        for path in paths:
            if path.is_file():
                with path.open("rb") as stream:
                    yield from enumerate(_audit_events(stream, path.stem))

    return [event.model_dump() for _, event in heapq.nlargest(
        limit, events(), key=lambda pair: (pair[1].timestamp_ns, pair[0]),
    )]


@contextmanager
def _audit_writer(state: Path, batch_id: str):
    path = _audit_path(state, batch_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path = _audit_path(state, batch_id)
    with path.open("a+b") as stream:
        fd = stream.fileno()
        _lock_file(fd)
        # Closing the handle also releases the advisory lock.
        stream.seek(0)
        yield stream


def _lock_file(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        # Lock a byte past the end of the file so readers can still read the log.
        os.lseek(fd, 1 << 30, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _log(stream: BinaryIO, batch: RevisionBatch, rows: Sequence[Revision], outcome: _Outcome) -> None:
    for row in rows:
        event = AuditEvent(timestamp_ns=time.time_ns(), batch_id=batch.batch_id,
                           project_id=batch.project_id, id=row.id, file_id=row.file_id,
                           base_stage=row.base_stage, target_stage=row.target_stage, outcome=outcome)
        stream.write(event.model_dump_json().encode("utf-8") + b"\n")
    stream.flush()
    os.fsync(stream.fileno())


class _Checkpoint(_Strict):
    edits: Identifier
    attempted: list[PositiveInt]
    completed: list[PositiveInt]
    progress: list[PositiveInt]


def _load_checkpoint(store: Store | None, key: str, edits: str,
                     changed: dict[int, Revision]) -> _Checkpoint:
    raw = store.meta_get(key) if store else None
    if raw is None:
        return _Checkpoint(edits=edits, attempted=[], completed=[], progress=[])
    try:
        cp = _Checkpoint.model_validate(json.loads(raw, object_pairs_hook=unique_object))
    except ValueError as exc:
        raise RuntimeError("修订批次恢复记录损坏") from exc
    if cp.edits != edits:
        raise ValueError("批次已有写入记录，请使用原有修订内容和目标阶段恢复")
    if (not set(cp.completed) <= set(cp.attempted) <= changed.keys()
            or not set(cp.progress) <= {changed[sid].file_id for sid in cp.completed}):
        raise RuntimeError("修订批次恢复记录内容不一致")
    return cp


def _state(row: Revision, item: StringItem | None, files: dict[int, str], project: int) -> str:
    if item is None:
        return "missing"
    if (item.id != row.id or item.file_id != row.file_id or files.get(row.file_id) != row.file_name
            or item.key != row.key or not _belongs(item, project)):
        return "identity_changed"
    if item.original != row.original or (item.context or "") != row.context:
        return "source_changed"
    state = item.translation, item.stage
    if state == (row.base_translation, row.base_stage):
        return "baseline"
    if state == (row.new_translation, row.target_stage):
        return "desired"
    return "translation_or_stage_changed"


def _inspect(rows: Sequence[Revision], client: ParaTranzClient, store: Store | None) -> dict[int, str]:
    files = _file_names(client)
    current = {row.id: _fetch(client, row.id) for row in rows}
    queued = store.blocked_pending_string_ids(project=client.project_id) if store else set()
    return {
        row.id: ("pending_review" if row.id in queued else
                 _state(row, current[row.id], files, client.project_id))
        for row in rows
    }


def apply_batch(batch: RevisionBatch, client: ParaTranzClient, cfg: AgentConfig,
                store: Store | None, *, dry_run: bool = True, allow_stage_upgrade: bool = False,
                open_store: Callable[[], Store] | None = None) -> dict:
    """Preflight the whole batch, then recheck chunks and verify individual writes."""
    _check_batch(batch, cfg, client.project_id, batch.mock)
    result = validate_batch(batch, cfg, allow_stage_upgrade=allow_stage_upgrade)
    result.update(dry_run=dry_run, ready=[], conflicts=[], already_applied=[], recoverable=[],
                  written=[], recovered=[], unconfirmed=[], warnings=[])
    if not result["ok"]:
        return result
    _audit_path(cfg.state_location, batch.batch_id)
    changed = {row.id: row for row in batch.items if row.changed}
    edits = _digest([(row.id, row.new_translation, row.target_stage) for row in changed.values()])
    key = "revision_batch:" + batch.batch_id

    def plan(local: Store | None):
        cp = _load_checkpoint(local, key, edits, changed)
        states = _inspect(batch.items, client, local) if batch.items else {}
        ready, recover, complete, conflicts = [], [], [], []
        for row in batch.items:
            state = states[row.id]
            if state == "baseline" and row.id not in cp.completed:
                if row.changed:
                    ready.append(row.id)
            elif state == "desired" and row.id in cp.attempted:
                (complete if row.id in cp.completed else recover).append(row.id)
            else:
                why = {"desired": "desired_without_checkpoint", "baseline": "completed_state_changed"}
                conflicts.append({"id": row.id, "reason": why.get(state, state)})
        result.update(ok=not conflicts, ready=ready, recoverable=recover,
                      already_applied=complete, conflicts=conflicts)
        return cp

    cp = plan(store)
    if dry_run or not result["ok"] or not (result["ready"] or result["recoverable"] or cp.progress):
        return result
    with _audit_writer(cfg.state_location, batch.batch_id) as stream:
        logged = {event.id for event in _audit_events(stream, batch.batch_id, repair_tail=True)
                  if event.outcome in ("written", "recovered")}
        writable = open_store() if open_store is not None else store
        if writable is None:
            raise RuntimeError("修订写入需要本地账本")
        cp = plan(writable)
        if not result["ok"]:
            return result
        try:
            _commit(batch, client, writable, stream, logged, key, cp, result, changed)
        except FAILURES as exc:
            result.update(ok=False, error=f"修订中断，请用同批次和状态目录重新预览。{exc}")
        _refresh_progress(client, writable, key, cp, result)
    return result


def _commit(batch, client, store, stream, logged, key, cp, result, changed):
    def save():
        store.meta_set(key, cp.model_dump_json())

    def confirm(rows, outcome):
        if not rows:
            return
        store.tm_add_many(((row.original, row.new_translation) for row in rows),
                          project=batch.project_id, origin="revision", quality=1.0)
        for row in rows:
            store.ledger_mark("revise", str(row.id), "edit", batch.batch_id,
                              project=batch.project_id, job=batch.batch_id, file_id=row.file_id,
                              replace=True)
        new_logs = [row for row in rows if row.id not in logged]
        if new_logs:
            _log(stream, batch, new_logs, outcome)
            logged.update(row.id for row in new_logs)
        cp.completed.extend(row.id for row in rows)
        cp.progress = sorted(set(cp.progress) | {row.file_id for row in rows})
        save()
        result[outcome].extend(row.id for row in rows)

    confirm([changed[sid] for sid in result["recoverable"]], "recovered")
    ready = result["ready"]
    for start in range(0, len(ready), CHUNK):
        part = [changed[sid] for sid in ready[start:start + CHUNK]]
        observed = _inspect(part, client, store)
        conflicts = [{"id": row.id, "reason": ("desired_without_checkpoint"
                                              if observed[row.id] == "desired" else observed[row.id])}
                     for row in part if observed[row.id] != "baseline"]
        if conflicts:
            result["conflicts"].extend(conflicts)
            result["ok"] = False
            return
        _log(stream, batch, part, "intent")
        prior_attempts = set(cp.attempted)
        cp.attempted = sorted(prior_attempts | {row.id for row in part})
        save()
        pending = store.blocked_pending_string_ids(project=batch.project_id)
        queued = [{"id": row.id, "reason": "pending_review"} for row in part if row.id in pending]
        if queued:
            cp.attempted = sorted(prior_attempts)
            save()
            _log(stream, batch, part, "not_sent")
            result["conflicts"].extend(queued)
            result["ok"] = False
            return
        result["unconfirmed"] = [row.id for row in part]
        try:
            client.batch_edit_strings(
                [{"id": row.id, "translation": row.new_translation, "stage": row.target_stage}
                 for row in part],
                idempotent=False,
            )
        except ParaTranzError as exc:
            if exc.status in (401, 403):
                cp.attempted = sorted(prior_attempts)
                save()
                _log(stream, batch, part, "not_sent")
                result.update(ok=False, unconfirmed=[], error=f"平台拒绝修订写入 HTTP {exc.status}")
                return
            result["warnings"].append("平台写入响应失败，已尝试逐条回读确认")
        except (httpx.HTTPError, RuntimeError, ValueError, OSError):
            result["warnings"].append("平台写入响应中断，已尝试逐条回读确认")
        files = _file_names(client)
        verified, unconfirmed = [], []
        for row in part:
            try:
                state = _state(row, _fetch(client, row.id), files, client.project_id)
            except FAILURES:
                state = "readback_failed"
            (verified if state == "desired" else unconfirmed).append(row)
        confirm(verified, "written")
        result["unconfirmed"] = [row.id for row in unconfirmed]
        if unconfirmed:
            _log(stream, batch, unconfirmed, "unconfirmed")
            result.update(ok=False, error="平台回读未确认全部修订，已停止后续批次")
            return


def _refresh_progress(client, store, key, cp, result):
    if not cp.progress:
        return
    try:
        progress = client.sync_file_progress(cp.progress)
        if progress["synced"] == len(cp.progress):
            cp.progress = []
            store.meta_set(key, cp.model_dump_json())
        else:
            result["warnings"].append("部分文件统计未刷新，重放原批次可重试")
    except FAILURES:
        result["warnings"].append("文件统计刷新失败，重放原批次可重试")
