"""平台术语表完整同步至本地缓存。

只读访问 ParaTranz 平台，先通过 `iter_terms(strict=True)` 完整拉取并校验分页完整性，
确认无 403/404、重复页、提前结束、总数不符或中途异常后，才在单个事务内写入本地
`agent.db` 并将平台上已移除的 `source="platform"` 术语置为 `stale`。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:  # pragma: no cover
    from ..client import ParaTranzClient
    from ..store import Store


def sync_terms_from_platform(
    client: ParaTranzClient,
    store: Store | Callable[[], Store] | None,
    *,
    dry_run: bool = False,
    raise_on_error: bool = True,
) -> dict[str, Any]:
    """严格拉取平台术语表并原子刷新本地项目缓存。

    返回字典结构：
    - 成功：`{"ok": True, "reason": "ok", "count": int, "retired": int}`
      （若命中空表护栏附 `"note": "empty_platform"`；若 `dry_run=True` 附 `"dry_run": True, "would_retire": int`）
    - 不可见（403/404）：`{"ok": False, "reason": "forbidden"|"not_found", "count": 0, "retired": 0}`，
      不抛异常且不修改本地缓存；
    - 其他失败（5xx、网络异常、strict 分页不完整等）：不修改本地缓存；
      `raise_on_error=True` 时直接抛出，`False` 时返回
      `{"ok": False, "reason": "error", "count": 0, "retired": 0, "error": "..."}`。
    """
    from ..client import ParaTranzError

    try:
        fetched = list(client.iter_terms(strict=True))
    except Exception as exc:  # noqa: BLE001 - 区分不可见与真失败，且绝不半截落库
        status = getattr(exc, "status", None) if isinstance(exc, ParaTranzError) else None
        if status in (403, 404):
            return {
                "ok": False,
                "reason": "forbidden" if status == 403 else "not_found",
                "count": 0,
                "retired": 0,
            }
        if raise_on_error:
            raise
        return {
            "ok": False,
            "reason": "error",
            "count": 0,
            "retired": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }

    project_id = client.project_id
    rows = [
        {
            "term": t.term,
            "translation": t.translation,
            "pos": t.pos,
            "note": t.note,
            "variants": list(t.variants or ()),
        }
        for t in fetched
    ]

    try:
        if dry_run:
            target_store = store() if callable(store) else store
            local = target_store.term_all(project=project_id) if target_store is not None else {}
            seen = {r["term"] for r in rows}
            stale = [
                term
                for term, meta in local.items()
                if meta.get("source") == "platform" and term not in seen
            ]
            note = "empty_platform" if (not seen and stale) else ""
            out: dict[str, Any] = {
                "ok": True,
                "reason": "ok",
                "dry_run": True,
                "count": len(rows),
                "retired": 0,
                "would_retire": 0 if note else len(stale),
            }
            if note:
                out["note"] = note
            return out

        target_store = store() if callable(store) else store
        if target_store is None:
            raise RuntimeError("写入术语缓存需要本地存储实例")

        count, retired, note = target_store.term_sync_platform(rows, project=project_id)
    except Exception as exc:  # noqa: BLE001 - 本地落库失败同样遵守 raise_on_error 契约
        if raise_on_error:
            raise
        return {
            "ok": False,
            "reason": "error",
            "count": 0,
            "retired": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }
    out = {"ok": True, "reason": "ok", "count": count, "retired": retired}
    if note:
        out["note"] = note
    return out
