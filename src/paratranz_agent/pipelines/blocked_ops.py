"""Shared queue operations for the CLI and WebUI."""
from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence
from contextlib import nullcontext
from typing import Any

import httpx

from ..client import BATCH_LIMIT, ParaTranzError
from ..models import Stage, StringItem
from ..qa import check_names, check_placeholders, is_link_localization_false_positive, name_terms
from ..store import BLOCKED_KINDS, Store, is_guard_natural_omission

_STATUSES = ("pending", "approved", "discarded", "all")
_TARGET_STAGES = (Stage.TRANSLATED, Stage.DISPUTED, Stage.CHECKED, Stage.REVIEWED)


def _attach_qa(item, *, terms, names):
    orig, tr = item["original"], item["translation"]
    issues = check_placeholders(orig, tr, terms=terms) + check_names(orig, tr, names)
    messages = [i.message for i in issues]
    if not tr.strip():
        messages.append("译文为空")
    return {
        **item,
        "qa_ok": not messages,
        "qa_issues": messages,
        "is_link_false_positive": is_link_localization_false_positive(orig, tr, issues=issues),
        "is_guard_natural_omission": is_guard_natural_omission(
            orig, tr, str(item.get("review_note") or ""), issues=issues,
        ),
    }


def list_blocked(store: Store | None, *, project: int | None, status="pending", q="", kind="all",
                 limit=100, offset=0, include_counts=True) -> dict[str, Any]:
    status = (status or "pending").strip().lower()
    kind = (kind or "all").strip().lower()
    if status not in _STATUSES:
        raise ValueError(f"status 只能是 {' / '.join(_STATUSES)}")
    if kind not in BLOCKED_KINDS:
        raise ValueError(f"kind 只能是 {' / '.join(BLOCKED_KINDS)}")
    if not 1 <= limit <= 500 or offset < 0:
        raise ValueError("limit 必须在 1 到 500 之间，offset 不能为负")
    if store is None:
        return {"items": [], "total": 0, "pending_count": 0}
    result = store.blocked_list(project=project, status=status, q=q, kind=kind, limit=limit,
                                offset=offset, include_counts=include_counts)
    terms = store.term_all(project=project)
    names = name_terms(terms)
    result["items"] = [_attach_qa(row, terms=terms, names=names) for row in result["items"]]
    return result


def _ids(ids: Sequence[int]) -> list[int]:
    if not ids or len(ids) > BATCH_LIMIT or any(type(i) is not int or i < 1 for i in ids):
        raise ValueError(f"请提供 1 到 {BATCH_LIMIT} 个有效的待复核记录 ID")
    return list(dict.fromkeys(ids))


def _rows(store, ids, project, *, exact_project=False):
    # Different projects and unknown IDs are intentionally indistinguishable to callers.
    indexed = {r["id"]: r for r in store.blocked_get_by_ids(ids, project=project)} if store else {}
    for row_id in ids:
        row = indexed.get(row_id)
        if row is None or (exact_project and row["project"] != project):
            yield row_id, None, "missing"
        elif row["status"] != "pending":
            yield row_id, row, "not_pending"
        else:
            yield row_id, row, ""


def _conflict(row_id, row, reason):
    result = {"id": row_id, "reason": reason}
    if row is not None:
        result["string_id"] = row["string_id"]
    return result


_SNAPSHOT_FIELDS = (
    "id", "project", "string_id", "file_id", "key_name", "original",
    "translation", "job_id", "reason", "status", "review_decision", "review_note",
)


def _snapshot_matches(before: dict, after: dict | None) -> bool:
    if after is None or after.get("status") != "pending":
        return False
    return all(after.get(k) == before.get(k) for k in _SNAPSHOT_FIELDS)


def _set_if_pending(
    store,
    row,
    *,
    status="pending",
    translation=None,
    review_decision: str | None = None,
    review_note: str | None = None,
):
    # Store's general update helpers can change closed rows. Manual and review
    # operations must preserve a concurrent edit, discard, or pipeline requeue.
    new_dec = row["review_decision"] if review_decision is None else str(review_decision or "")[:24]
    new_note = row["review_note"] if review_note is None else str(review_note or "")[:500]
    with store._lock, store.db:
        changed = store.db.execute(
            "UPDATE blocked_queue SET status=?, translation=?, review_decision=?, review_note=?, updated_at=?"
            " WHERE id=? AND project=? AND status='pending' AND string_id=?"
            " AND file_id=? AND key_name=? AND original=? AND translation=?"
            " AND job_id=? AND reason=? AND review_decision=? AND review_note=?",
            (
                status,
                row["translation"] if translation is None else translation,
                new_dec,
                new_note,
                time.time(),
                *(row[k] for k in ("id", "project", "string_id", "file_id", "key_name", "original",
                                    "translation", "job_id", "reason", "review_decision", "review_note")),
            ),
        ).rowcount
        if changed != 1:
            return None
        return dict(store.db.execute("SELECT * FROM blocked_queue WHERE id=?", (row["id"],)).fetchone())


def edit_blocked(store: Store | None, row_id: int, translation: str, *, project: int | None,
                 dry_run: bool = False) -> dict:
    if not isinstance(translation, str):
        raise ValueError("translation 必须是字符串")
    _, row, reason = next(_rows(store, _ids([row_id]), project))
    if reason:
        return {"ok": False, "error": "待复核记录不存在或已处理", "conflicts": [_conflict(row_id, row, reason)]}
    terms = store.term_all(project=project)
    item = {**row, "translation": translation} if dry_run else _set_if_pending(store, row, translation=translation)
    if item is None:
        return {"ok": False, "error": "待复核记录已变化", "conflicts": [_conflict(row_id, row, "queue_changed")]}
    return {"ok": True, "dry_run": dry_run, "item": _attach_qa(item, terms=terms, names=name_terms(terms))}


def discard_blocked(store: Store | None, ids: Sequence[int], *, project: int | None, dry_run=True) -> dict:
    conflicts = []
    discarded = would_discard = 0
    for row_id, row, reason in _rows(store, _ids(ids), project):
        if not reason:
            if dry_run:
                would_discard += 1
                continue
            if _set_if_pending(store, row, status="discarded"):
                discarded += 1
                continue
            reason = "queue_changed"
        conflicts.append(_conflict(row_id, row, reason))
    return {"ok": not conflicts, "dry_run": dry_run, "discarded": discarded,
            "would_discard": would_discard, "conflicts": conflicts}


def _identity(row: dict, item: StringItem, project: int) -> str:
    fields = item.model_fields_set
    if not {"id", "key", "original", "translation", "stage"} <= fields:
        return "incomplete_platform_row"
    if item.id != row["string_id"]:
        return "string_id_changed"
    if not row["file_id"] or not item.file_id or item.file_id != row["file_id"]:
        return "file_changed"
    if isinstance(item.file, dict) and item.file.get("id") is not None:
        if str(item.file["id"]) != str(row["file_id"]):
            return "file_changed"
    for obj in (item.model_extra or {}, item.file if isinstance(item.file, dict) else {}):
        for key in ("project", "projectId"):
            parent = obj.get(key)
            if isinstance(parent, dict):
                parent = parent.get("id")
            if parent is not None and str(parent) != str(project):
                return "project_changed"
    # Store retains at most 200 characters of the key. For a longer platform
    # key, an exactly 200-character stored key can only be checked as a prefix.
    key = row["key_name"]
    if not key or (item.key != key and not (len(key) == 200 and len(item.key) > 200
                                           and item.key.startswith(key))):
        return "key_changed"
    if item.original != row["original"]:
        return "source_changed"
    return ""


def _get(client, string_id):
    try:
        return client.get_string(string_id)
    except ParaTranzError as exc:
        if exc.status != 404:
            raise
        return None


def approve_blocked(store: Store | None, client, ids: Sequence[int], *, project: int,
                    stage: int = Stage.TRANSLATED, force: bool = False, dry_run: bool = True,
                    write_lock=None) -> dict:
    """Read before writing and confirm each outcome by reading it back.

    ParaTranz has no conditional update for these fields. Other processes can
    still edit a row between the last read and the write.
    """
    ids = _ids(ids)
    if stage not in _TARGET_STAGES:
        raise ValueError("stage 仅支持 1 / 2 / 3 / 5")
    if project <= 0 or project != client.project_id:
        raise ValueError("本地队列项目与平台项目不一致")
    result: dict[str, Any] = {
        "ok": False, "dry_run": dry_run, "approved": 0, "approved_ids": [], "confirmed_string_ids": [],
        "would_write": 0, "total_selected": 0, "reported": 0, "skipped_empty": [],
        "skipped_qa": [], "conflicts": [], "unconfirmed": [], "warnings": [],
    }
    with write_lock if write_lock is not None else nullcontext():
        terms = store.term_all(project=project) if store and not force else {}
        names = name_terms(terms)
        entries = []
        for row_id, row, reason in _rows(store, ids, project, exact_project=True):
            if not reason:
                item = _get(client, row["string_id"])
                reason = "string_missing" if item is None else _identity(row, item, project)
                if not reason and (item.stage != Stage.UNTRANSLATED or item.translation):
                    reason = "translation_or_stage_changed"
            if reason:
                result["conflicts"].append(_conflict(row_id, row, reason))
                continue
            if not row["translation"].strip():
                result["skipped_empty"].append(row_id)
                continue
            if not force:
                report = _attach_qa(row, terms=terms, names=names)
                if not report["qa_ok"]:
                    result["skipped_qa"].append(_conflict(row_id, row, "；".join(report["qa_issues"])))
                    continue
            entries.append((row, item))

        # The queue can also be edited by an independent CLI while network
        # reads are running. Recheck locally immediately before building the list.
        latest = {r["id"]: r for r in store.blocked_get_by_ids(ids, project=project)} if store else {}
        ready = []
        for row, item in entries:
            if latest.get(row["id"]) != row:
                result["conflicts"].append(_conflict(row["id"], row, "queue_changed"))
            else:
                ready.append((row, item))
        result["total_selected"] = len(ready)
        if not ready:
            return result
        if dry_run:
            result.update(would_write=len(ready), ok=not result["conflicts"])
            return result

        payload = [{"id": r["string_id"], "translation": r["translation"], "stage": int(stage)} for r, _ in ready]
        try:
            done = client.batch_edit_strings(payload, idempotent=False)
            result["reported"] = done.reported
        except (ParaTranzError, ValueError, OSError, httpx.HTTPError) as exc:
            # The response may have been lost after the platform committed.
            # Read back without replaying the write or inferring per-ID success.
            result.update(http_status=getattr(exc, "status", 0), error=str(exc))

        verified = []
        for row, before in ready:
            try:
                saved = _get(client, row["string_id"])
                matched = (saved is not None and not _identity(row, saved, project) and saved.key == before.key
                           and saved.translation == row["translation"] and saved.stage == stage)
            except (ParaTranzError, ValueError, OSError, httpx.HTTPError) as exc:
                result["warnings"].append(f"词条 {row['string_id']} 写后回读失败：{exc}")
                matched = False
            if matched:
                verified.append(row)
                try:
                    updated = _set_if_pending(store, row, status="approved")
                except sqlite3.Error as exc:
                    result["warnings"].append(f"记录 {row['id']} 已写入平台，本地队列更新失败：{exc}")
                    result["conflicts"].append(_conflict(row["id"], row, "queue_update_failed"))
                    continue
                if updated:
                    result["approved_ids"].append(row["id"])
                else:
                    result["conflicts"].append(_conflict(row["id"], row, "queue_changed_after_write"))
            else:
                result["unconfirmed"].append(_conflict(row["id"], row, "write_unconfirmed"))

        result["confirmed_string_ids"] = [r["string_id"] for r in verified]
        result["approved"] = len(result["approved_ids"])
        result["ok"] = not result["conflicts"] and not result["unconfirmed"]
        if result["ok"] and "error" in result:
            result["warnings"].append(result.pop("error"))
        _record_confirmed(store, client, verified, project, stage, force, result["warnings"])
        return result


def _record_confirmed(store, client, rows, project, stage, force, warnings):
    if not rows:
        return
    dispute = stage == Stage.DISPUTED
    try:
        for row in rows:
            store.ledger_mark("translate", str(row["string_id"]), "dispute" if dispute else "write",
                              "blocked_approve_force" if force else "blocked_approve",
                              replace=True, project=project, file_id=row["file_id"])
        if not dispute:
            store.tm_add_many([(r["original"], r["translation"]) for r in rows if r["original"].strip()],
                              project=project, origin="manual_blocked")
    except Exception as exc:  # noqa: BLE001 - confirmed platform writes cannot be rolled back
        warnings.append(f"本地账本或翻译记忆更新失败：{exc}")
    try:
        progress = client.sync_file_progress(sorted({r["file_id"] for r in rows}))
        if progress.get("forbidden") or progress.get("failed"):
            warnings.append("部分文件的进度统计未刷新，请检查平台权限或手动刷新")
    except Exception as exc:  # noqa: BLE001 - progress is ancillary to string approval
        warnings.append(f"文件进度刷新失败：{exc}")
