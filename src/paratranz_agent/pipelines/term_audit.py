"""只读检查已译词条。仅在完整扫描后构造可人工编辑的修订草稿。"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Sequence

from ..client import ParaTranzClient
from ..config import AgentConfig
from ..qa import check_names, check_terms, name_terms, term_hit
from ..server.redact import redact
from ..store import Store
from ..string_query import DEFAULT_LOOKUP_WORKERS, MAX_LOOKUP_WORKERS, iter_strings_parallel
from .revision_batch import (
    MAX_ITEMS,
    STAGES,
    RevisionBatch,
    _belongs,
    _file_names,
    _require_state,
    build_batch,
    revision_row,
)
from .translation_batch import GlossaryEntry


def _glossary(client: ParaTranzClient, store: Store | None, source: str) -> dict[str, dict]:
    if source == "cache":
        if store is None:
            raise RuntimeError("未找到术语缓存，请先执行 sync-terms 或选择 --term-source platform")
        return store.term_all(project=client.project_id)
    if source != "platform":
        raise ValueError("--term-source 仅支持 platform 或 cache")
    # 与 term_sync 使用相同的严格分页和字段。扫描不刷新缓存，也不在失败时回退。
    terms = {}
    for t in client.iter_terms(strict=True):
        if t.term in terms:
            raise RuntimeError("平台术语表存在重复词面，无法建立唯一快照")
        terms[t.term] = t.model_dump(include={"term", "translation", "pos", "note", "variants"})
    return terms


def _forms(term: str, meta: dict) -> tuple[str, ...]:
    return (term, *(meta.get("variants") or ()))


# QA 的 ASCII 整词规则使用 re.IGNORECASE，包含以下四个非 ASCII 字母。
_WORD = re.compile(r"[A-Za-z0-9_]+", re.I)
_FOLD = str.maketrans({"İ": "i", "ı": "i", "ſ": "s", "K": "k"})


class _Checks:
    """按词索引缩小本地候选，最终命中与宏语义仍由 QA 判定。"""

    def __init__(self, glossary: dict[str, dict], wanted: set[str], names_only: bool):
        self.glossary = glossary
        self.names: dict[str, dict[str, str]] = {}
        self.index: dict[str, set[str]] = defaultdict(set)
        self.other: set[str] = set()
        resolved = name_terms(glossary)
        for term, meta in sorted(glossary.items()):
            forms = _forms(term, meta)
            if wanted and not any(v.casefold() in wanted for v in forms):
                continue
            aliases = name_terms({term: meta})
            if aliases:
                # 冲突的别名不能在 --term 筛选后复活，也不能退回普通术语检查。
                aliases = {k: v for k, v in aliases.items() if resolved.get(k) == v}
                if not aliases:
                    continue
                self.names[term] = aliases
                forms = tuple(aliases)
            elif names_only or not meta.get("translation"):
                continue
            for form in forms:
                if not form:
                    continue
                word = _WORD.search(form) if form.isascii() else None
                if word:
                    self.index[word[0].lower()].add(term)
                else:
                    self.other.add(term)

    def issues(self, src: str, dst: str) -> list[dict]:
        candidates = self.other.copy()
        for word in _WORD.findall(src.translate(_FOLD)):
            candidates.update(self.index.get(word.lower(), ()))
        issues = []
        seen_names = set()
        for term in sorted(candidates):
            meta = self.glossary[term]
            if term in self.names:
                aliases = {k: v for k, v in self.names[term].items() if k not in seen_names}
                seen_names.update(aliases)
                found = check_names(src, dst, aliases)
            else:
                found = check_terms(src, dst, {term: meta})
            issues.extend({**issue.as_dict(), "term": term, "note": meta.get("note")}
                          for issue in found)
        return issues


def scan_terms(client: ParaTranzClient, cfg: AgentConfig, store: Store | None = None, *,
               mock: bool, term_source: str = "platform", terms: Sequence[str] = (),
               names_only: bool = False, file_id: int | None = None, stages: Sequence[int] = (),
               allow_reviewed: bool = False, workers: int = DEFAULT_LOOKUP_WORKERS,
               limit: int = 100, redact_note: Callable[[str], str] | None = None,
               ) -> tuple[dict, RevisionBatch]:
    if not 1 <= limit <= MAX_ITEMS or not 1 <= workers <= MAX_LOOKUP_WORKERS:
        raise ValueError("--limit 或 --workers 超出范围")
    scope = set(stages or (STAGES if allow_reviewed else (1, 2, 3)))
    if scope.difference(STAGES) or (5 in scope and not allow_reviewed):
        raise ValueError("只支持已译阶段 1/2/3/5，阶段 5 需 --allow-reviewed")
    wanted = {term.strip().casefold() for term in terms}
    if "" in wanted:
        raise ValueError("--term 不可为空")
    if redact_note is None:
        def redact_note(text: str) -> str:
            return redact(text, [cfg.api.token, cfg.llm.api_key])

    files = _file_names(client)
    if file_id is not None and file_id not in files:
        raise ValueError("指定文件不存在")
    glossary = _glossary(client, store, term_source)
    checks = _Checks(glossary, wanted, names_only)
    stats = {}
    rows, findings = [], []
    checked = matched = issue_count = 0
    for item in iter_strings_parallel(
        client, file=[file_id] if file_id is not None else None,
        stage=next(iter(scope)) if len(scope) == 1 else None, workers=workers, stats=stats,
    ):
        _require_state(item)
        fid = item.file_id
        if (fid is None or fid not in files or not _belongs(item, client.project_id)
                or (file_id is not None and fid != file_id)):
            raise RuntimeError(f"平台词条 #{item.id} 文件归属与扫描范围不符")
        if item.stage not in scope or not item.translation.strip():
            continue
        checked += 1
        issues = checks.issues(item.original, item.translation)
        if not issues:
            continue
        matched += 1
        issue_count += len(issues)
        if len(rows) >= limit:
            continue
        for issue in issues:
            if issue["note"]:
                issue["note"] = redact_note(issue["note"])
        reason = redact_note("；".join(issue["message"] for issue in issues))
        rows.append(revision_row(item, fid, files[fid], reason=reason))
        findings.append({"id": item.id, "file_id": fid, "key": item.key,
                         "stage": item.stage, "issues": issues})

    # 使用完整词表里与草稿相关的所有词条，保留筛选外的别名冲突和其他 QA 约束。
    originals = "\n".join(row.original for row in rows)
    snapshot = [
        GlossaryEntry(term=term, translation=meta["translation"], pos=meta.get("pos"),
                      note=meta.get("note"), variants=meta.get("variants") or [])
        for term, meta in sorted(glossary.items())
        if originals and any(term_hit(originals, form) for form in _forms(term, meta))
    ]
    batch = build_batch(cfg, client.project_id, mock=mock, rows=rows, terms=snapshot,
                        allow_reviewed=allow_reviewed, truncated=matched > len(rows),
                        redact_note=redact_note)
    return {
        **stats, "ok": True, "scan_complete": True, "project_id": client.project_id,
        "mock": mock, "term_source": term_source, "term_count": len(glossary),
        "stages": sorted(scope), "checked": checked, "matched": matched, "issue_count": issue_count,
        "count": len(rows), "truncated": batch.truncated, "batch_id": batch.batch_id,
        "findings": findings,
    }, batch
