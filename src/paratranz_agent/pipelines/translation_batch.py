"""外部翻译批次。导出只读快照，复核草稿，写前比较平台现状，写后读回。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError

from ..client import ParaTranzClient, ParaTranzError
from ..config import AgentConfig
from ..filematch import matches_any
from ..mirror import unique_object
from ..models import Stage, StringItem
from ..qa import candidate_qa, name_terms, term_hit
from ..server.extraction.sync import fetch_files_strings
from ..server.redact import redact
from ..store import Store
from .translate import record_translations

CHUNK = 100
MAX_ITEMS = 500


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Draft(_Strict):
    id: PositiveInt
    file_id: PositiveInt
    file_name: str
    key: str
    original: str
    context: str
    stage: int = Field(ge=0, le=0)
    translation: str


class GlossaryEntry(_Strict):
    term: str
    translation: str
    pos: str | None
    note: str | None
    variants: list[str]


class Batch(_Strict):
    format: Literal["ptz.translation.v1"] = "ptz.translation.v1"
    ok: bool = True
    mock: bool
    project_id: PositiveInt
    source_lang: str
    target_lang: str
    terms: list[GlossaryEntry]
    items: list[Draft] = Field(max_length=MAX_ITEMS)
    truncated: bool
    batch_id: str = ""

    def identity(self, cfg: AgentConfig) -> str:
        """检测误改与错用环境。摘要不代替写前实时复核。"""
        payload = self.model_dump(exclude={"batch_id": True, "items": {"__all__": {"translation"}}})
        payload["endpoint"] = "mock" if self.mock else cfg.api.base_url.rstrip("/")
        return _digest(payload)


def _digest(payload) -> str:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def read_batch(path: Path, cfg: AgentConfig, project: int, mock: bool) -> Batch:
    try:
        raw = json.loads(path.read_text("utf-8-sig"), object_pairs_hook=unique_object)
        batch = Batch.model_validate(raw)
    except ValidationError as exc:
        bad = exc.errors(include_input=False)[0]
        raise ValueError(f"批次字段非法 {bad['loc']} {bad['type']}") from exc
    if not isinstance(raw, dict) or raw.keys() != Batch.model_fields.keys() or not batch.ok:
        raise ValueError("需要完整的成功导出批次")
    if (batch.project_id != project or batch.mock != mock
            or batch.source_lang != cfg.project.source_lang or batch.target_lang != cfg.project.target_lang):
        raise ValueError("批次项目、模拟模式或语言与当前配置不一致")
    if not batch.items:
        raise ValueError("空批次没有可提交的译文")
    if (len({r.id for r in batch.items}) != len(batch.items)
            or len({(r.file_id, r.key) for r in batch.items}) != len(batch.items)):
        raise ValueError("批次词条 ID 或同文件 key 重复")
    if batch.identity(cfg) != batch.batch_id:
        raise ValueError("批次快照或平台地址变化，请仅填写 translation 并保持顺序")
    for item in batch.items:
        if not item.original.strip() or not item.key.strip() or not item.file_name.strip():
            raise ValueError(f"词条 #{item.id} 原文或定位信息为空")
        item.translation.encode("utf-8")
    return batch


def _terms(client, store, texts, cfg):
    # 只读查询术语，失败时中止。平台新值优先于同词面旧缓存。
    local = store.term_all(project=client.project_id) if store else {}
    pool = {k: v for k, v in local.items() if v.get("source") != "platform"}
    live = {t.term: t.model_dump() for t in client.iter_terms(strict=True)}
    if not live and any(v.get("source") == "platform" for v in local.values()):
        raise ValueError("平台返回空术语表且已有平台缓存，请核对权限与项目")
    pool.update(live)
    joined = "\n".join(texts)
    result = []
    for key, meta in sorted(pool.items()):
        variants = meta.get("variants") or []
        if not any(v and term_hit(joined, v) for v in (key, *variants)):
            continue
        note = meta.get("note")
        result.append(GlossaryEntry(
            term=key, translation=meta["translation"], pos=meta.get("pos"), variants=variants,
            note=redact(note, [cfg.api.token, cfg.llm.api_key]) if note else None,
        ))
    return result


def _require_translation_state(item: StringItem) -> None:
    # 通用模型的默认值不能作为“未翻译且无草稿”的证据。
    missing = {"stage", "translation"} - item.model_fields_set
    if missing:
        raise RuntimeError(f"平台词条 #{item.id} 缺少字段 {', '.join(sorted(missing))}")


def export_batch(client: ParaTranzClient, cfg: AgentConfig, store: Store | None, *,
                 mock: bool, limit: int, file_id: int | None) -> Batch:
    files = {f.id: f.name for f in client.list_files()
             if matches_any(f.name, cfg.translate.files) and (file_id is None or f.id == file_id)}
    if not files and (cfg.translate.files or file_id is not None):
        raise ValueError("指定文件不存在或超出 translate.files 范围")
    queued = store.blocked_pending_string_ids(project=client.project_id) if store else set()
    items = []
    truncated = False
    scope = list(files) if cfg.translate.files or file_id is not None else None
    for s in client.iter_strings(file=scope, stage=Stage.UNTRANSLATED, strict=True):
        _require_translation_state(s)
        if s.file_id not in files:
            raise ValueError(f"平台词条 #{s.id} 文件归属不明")
        if (s.stage != Stage.UNTRANSLATED or s.translation or s.id in queued
                or len(s.original.strip()) < max(1, cfg.translate.min_length)):
            continue
        if not s.key.strip() or not files[s.file_id].strip():
            raise ValueError(f"平台词条 #{s.id} 缺少定位信息")
        if len(items) == limit:
            truncated = True
            break
        items.append(Draft(id=s.id, file_id=s.file_id, file_name=files[s.file_id], key=s.key,
                           original=s.original, context=s.context or "", stage=0, translation=""))
    if len({(r.file_id, r.key) for r in items}) != len(items):
        raise ValueError("平台同一文件中出现重复 key")
    terms = _terms(client, store, [r.original for r in items], cfg) if items else []
    batch = Batch(mock=mock, project_id=client.project_id, items=items, terms=terms,
                  source_lang=cfg.project.source_lang, target_lang=cfg.project.target_lang,
                  truncated=truncated)
    batch.batch_id = batch.identity(cfg)
    return batch


def validate_batch(batch: Batch, cfg: AgentConfig, *, terms=None) -> dict:
    glossary = {t.term: t.model_dump() for t in (batch.terms if terms is None else terms)}
    names = name_terms(glossary) if cfg.translate.enforce_terms else {}
    findings = []
    blocked = 0
    for r in batch.items:
        rep = candidate_qa(r.original, r.translation, cfg.review, glossary, names)
        if not rep.ok:
            blocked += 1
        if rep.issues:
            findings.append(dict(id=r.id, file_id=r.file_id, key=r.key, passed=rep.ok,
                                 issues=[i.as_dict() for i in rep.issues]))
    return dict(ok=not blocked, batch_id=batch.batch_id, total=len(batch.items), blocked=blocked,
                passed=len(batch.items) - blocked, findings=findings, term_count=len(glossary))


def _snapshot(client, files, rows) -> dict[int, StringItem]:
    wanted = {r.id for r in rows}
    file_ids = sorted({r.file_id for r in rows if r.file_id in files})
    pages, _ = fetch_files_strings(client, file_ids, use_cache=False)
    result = {}
    for fid, page in pages.items():
        for s in page:
            if s.id not in wanted:
                continue
            _require_translation_state(s)
            if s.id in result or s.file_id not in (None, fid):
                raise ValueError(f"平台文件与词条归属不一致 #{s.id}")
            if s.file_id is None:
                s.fileId = fid
            result[s.id] = s
    return result


def _state(r: Draft, current: StringItem | None, files, cfg, queued) -> str:
    if not current:
        return "missing"
    if current.file_id != r.file_id or files.get(r.file_id) != r.file_name or current.key != r.key:
        return "identity_changed"
    if current.original != r.original or (current.context or "") != r.context:
        return "source_changed"
    if not matches_any(r.file_name, cfg.translate.files) or len(r.original.strip()) < cfg.translate.min_length:
        return "out_of_scope"
    if r.id in queued:
        return "pending_review"
    if current.stage == Stage.TRANSLATED and current.translation == r.translation:
        return "matched"
    if current.stage != Stage.UNTRANSLATED or current.translation:
        return "translation_or_stage_changed"
    return "ready"


def apply_batch(batch: Batch, client: ParaTranzClient, cfg: AgentConfig, store: Store | None,
                *, dry_run: bool) -> dict:
    """先整批检查，写入时逐块复核。未确认的提交在下一次同批重放时按现状恢复。"""
    terms = _terms(client, store, [r.original for r in batch.items], cfg)
    result = validate_batch(batch, cfg, terms=terms)
    result.update(dry_run=dry_run, target_stage=1, terms_changed=terms != batch.terms,
                  conflicts=[], ready=[], matched=[], written=[], recovered=[], unconfirmed=[],
                  warnings=[])
    if not result["ok"]:
        return result
    pid = client.project_id
    checkpoint = "translation_batch:" + batch.batch_id
    pending = json.loads(store.meta_get(checkpoint) or "{}") if store else {}
    touched = set()

    def inspect(rows):
        files = {f.id: f.name for f in client.list_files()}
        current = _snapshot(client, files, rows)
        queued = store.blocked_pending_string_ids(project=pid) if store else set()
        states = {r.id: _state(r, current.get(r.id), files, cfg, queued) for r in rows}
        return current, states

    def confirm(rows, current, key):
        if not rows:
            return
        ids = [r.id for r in rows]
        record_translations(store, pid, ids, current, {r.id: r.translation for r in rows},
                            origin="external", batch_id=batch.batch_id, touched_files=touched)
        result[key].extend(ids)
        for i in ids:
            pending.pop(str(i), None)
        store.meta_set(checkpoint, json.dumps(pending))

    current, states = inspect(batch.items)
    ready, recover = [], []
    for r in batch.items:
        state = states[r.id]
        if state == "matched":
            if pending.get(str(r.id)) == _digest(r.translation):
                recover.append(r)
            else:
                result["matched"].append(r.id)
        elif state == "ready":
            ready.append(r)
        else:
            result["conflicts"].append({"id": r.id, "reason": state})
    result["ready"] = [r.id for r in ready]
    result["recoverable"] = [r.id for r in recover]
    result["ok"] = not result["conflicts"]
    if dry_run or not result["ok"]:
        return result
    if store is None:
        raise RuntimeError("批次写入需要本地账本")
    try:
        confirm(recover, current, "recovered")
        for start in range(0, len(ready), CHUNK):
            part = ready[start:start + CHUNK]
            _, before = inspect(part)
            changed = [{"id": r.id, "reason": before[r.id]} for r in part if before[r.id] != "ready"]
            if changed:
                result["conflicts"].extend(changed)
                result["ok"] = False
                break
            edits = [dict(id=r.id, translation=r.translation, stage=int(Stage.TRANSLATED)) for r in part]
            pending.update({str(r.id): _digest(r.translation) for r in part})
            store.meta_set(checkpoint, json.dumps(pending))
            result["unconfirmed"] = [r.id for r in part]
            try:
                client.batch_edit_strings(edits, idempotent=False)
            except ParaTranzError as exc:
                if exc.status not in (401, 403):
                    raise
                for r in part:
                    pending.pop(str(r.id), None)
                store.meta_set(checkpoint, json.dumps(pending))
                result.update(ok=False, unconfirmed=[], http_status=exc.status,
                              error=f"平台拒绝批次写入，请检查账号权限与项目 API 写入设置。{exc}")
                break
            current, after = inspect(part)
            verified = [r for r in part if after[r.id] == "matched"]
            confirm(verified, current, "written")
            result["unconfirmed"] = [r.id for r in part if after[r.id] != "matched"]
            if result["unconfirmed"]:
                result.update(ok=False, error="平台回读未确认全部写入，已停止后续批次")
                break
    except (ValueError, RuntimeError, OSError, sqlite3.Error, httpx.HTTPError) as exc:
        result.update(ok=False, error=f"批次中断，请用原批次重新预览。{exc}")
    if touched:
        try:
            progress = client.sync_file_progress(sorted(touched))
            if progress["synced"] != len(touched):
                result["warnings"].append(f"部分文件统计未刷新 {progress['failed']}")
        except (RuntimeError, ValueError, OSError, httpx.HTTPError) as exc:
            result["warnings"].append(f"平台进度刷新失败 {exc}")
    return result
