"""无 Web 依赖的词条批量查证与本机上传筛选服务。

供无头 CLI（`ptz strings --local-only`、`ptz lookup-strings`）与 WebUI 路由共享：
- `fetch_rows_for_ids`：三级无损批量拉取（涉及文件整拉 → 少量文件扫描 → 逐条兜底）；
- `query_local_uploaded`：按本机账本反查上传词条，支持时间窗、文件、阶段与精确键/原文过滤；
- `lookup_strings_batch`：单次严格扫描完成批量多条件查证，区分 `matched` / `ambiguous` / `not_found`。
"""
from __future__ import annotations

import time as _time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Sequence

from .client import ParaTranzClient, ParaTranzError
from .models import STAGE_ZH, string_view
from .store import Store

MAX_LOCAL_HOURS = 24 * 365
MAX_LOOKUP_QUERIES = 500
_ALLOWED_QUERY_KEYS = frozenset({"id", "file_id", "key", "original", "original_contains", "stage", "label"})


def fetch_rows_for_ids(
    client: ParaTranzClient,
    ids: Sequence[int],
    *,
    file_ids: dict[int, int] | None = None,
    workers: int = 8,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """把一批词条 id 拉成标准化词条视图：优先整文件批量拉取，零散遗漏才回退逐条 GET。"""
    ordered = [int(x) for x in ids]
    if not ordered:
        return []
    want = set(ordered)
    found: dict[int, dict[str, Any]] = {}

    # 1) 已知 file_id 时，先按去重文件并发整文件拉取
    hint_fids: list[int] = []
    if file_ids:
        seen_f: set[int] = set()
        for sid in ordered:
            fid = int(file_ids.get(sid) or 0)
            if fid > 0 and fid not in seen_f:
                seen_f.add(fid)
                hint_fids.append(fid)

    if hint_fids and len(hint_fids) < len(ordered):
        file_names: dict[int, str] = {}
        try:
            file_names = {f.id: f.name for f in client.list_files()}
        except Exception:  # noqa: BLE001 - 文件名补全失败不影响整文件拉取
            pass

        def _fetch_file(fid: int) -> None:
            try:
                rows = client.get_file_strings(fid)
            except Exception:  # noqa: BLE001 - 单文件拉取失败时交给后续逐条兜底
                return
            fname = file_names.get(fid, "")
            for s in rows:
                if s.id in want:
                    row = string_view(s)
                    if fname and (not row["file_name"] or row["file_name"].startswith("#")):
                        row["file_name"] = fname
                    found[s.id] = row

        with ThreadPoolExecutor(max_workers=min(workers, max(1, len(hint_fids)))) as pool:
            list(pool.map(_fetch_file, hint_fids))

    # 2) 无 file_id 提示且目标较多、项目总文件数较少时，扫文件更省请求额度
    missing = [sid for sid in ordered if sid not in found]
    if len(missing) >= 12 and not hint_fids:
        try:
            all_files = client.list_files()
        except Exception:  # noqa: BLE001
            all_files = []
        if all_files and len(all_files) <= max(12, len(missing) // 3):
            rem = set(missing)
            for f in all_files:
                if not rem:
                    break
                try:
                    rows = client.get_file_strings(f.id)
                except Exception:  # noqa: BLE001
                    continue
                for s in rows:
                    if s.id in rem:
                        row = string_view(s)
                        if f.name and (not row["file_name"] or row["file_name"].startswith("#")):
                            row["file_name"] = f.name
                        found[s.id] = row
                        rem.discard(s.id)

    # 3) 零散遗漏回退逐条 GET；strict=True 仅允许跳过 404，其他错误必须上抛
    still_missing = [sid for sid in ordered if sid not in found]
    if still_missing:
        def _fetch_one(sid: int):
            try:
                return sid, string_view(client.get_string(sid))
            except ParaTranzError as exc:
                if strict and exc.status != 404:
                    raise
                return sid, None
            except Exception:  # noqa: BLE001
                if strict:
                    raise
                return sid, None

        with ThreadPoolExecutor(max_workers=min(workers, len(still_missing))) as pool:
            for sid, row in pool.map(_fetch_one, still_missing):
                if row is not None:
                    found[sid] = row

    return [found[sid] for sid in ordered if sid in found]


def _match_row_filters(
    row: dict[str, Any],
    *,
    stage: int | None,
    key: str | None,
    original: str | None,
    kw: str,
) -> bool:
    if stage is not None and int(row["stage"]) != stage:
        return False
    if key is not None and row.get("key") != key:
        return False
    if original is not None and row.get("original") != original:
        return False
    if kw and not any(
        kw in str(row.get(f) or "").casefold()
        for f in ("key", "original", "translation", "context")
    ):
        return False
    return True


def query_local_uploaded(
    client: ParaTranzClient,
    store: Store | None,
    *,
    project: int | None,
    file_id: int | None = None,
    stage: int | None = None,
    query: str = "",
    key: str | None = None,
    original: str | None = None,
    hours: int | None = None,
    limit: int = 100,
    offset: int = 0,
    max_scan: int = 5000,
    deadline_s: float = 12.0,
) -> dict[str, Any]:
    """按本机账本筛选本机上传的词条，不修改任何本地库或平台数据。"""
    if hours is not None and not (1 <= int(hours) <= MAX_LOCAL_HOURS):
        raise ValueError(f"local_hours 必须在 1 到 {MAX_LOCAL_HOURS} 之间")
    if stage is not None and stage not in STAGE_ZH:
        raise ValueError("未知的词条阶段")
    lim = max(1, min(500, int(limit)))
    off = max(0, int(offset))
    kw = (query or "").strip().casefold()

    if store is None:
        return {
            "items": [],
            "offset": off,
            "limit": lim,
            "total": 0,
            "local_only": True,
            "local_total": 0,
            "missing": 0,
            "scanned": 0,
            "truncated": False,
            "search_mode": "local_empty",
        }

    ledger_rows = store.ledger_uploaded_strings(project=project, hours=hours)
    if not ledger_rows:
        return {
            "items": [],
            "offset": off,
            "limit": lim,
            "total": 0,
            "local_only": True,
            "local_total": 0,
            "missing": 0,
            "scanned": 0,
            "truncated": False,
            "search_mode": "local_empty",
        }

    local_ts: dict[int, float] = {int(r["id"]): float(r["ts"]) for r in ledger_rows}
    local_fids: dict[int, int] = {
        int(r["id"]): int(r["file_id"]) for r in ledger_rows if int(r["file_id"]) > 0
    }

    # 1) 无附加过滤条件：直接按账本切片精确取回
    if file_id is None and stage is None and not kw and key is None and original is None:
        total = len(ledger_rows)
        slice_rows = ledger_rows[off : off + lim]
        slice_ids = [int(r["id"]) for r in slice_rows]
        slice_fids = {int(r["id"]): int(r["file_id"]) for r in slice_rows if int(r["file_id"]) > 0}
        fetched = fetch_rows_for_ids(client, slice_ids, file_ids=slice_fids, strict=True)
        for row in fetched:
            ts_val = local_ts.get(int(row["id"]))
            if ts_val is not None:
                row["local_uploaded_at"] = ts_val
        return {
            "items": fetched,
            "offset": off,
            "limit": lim,
            "total": total,
            "local_only": True,
            "local_total": total,
            "missing": len(slice_ids) - len(fetched),
            "scanned": len(slice_ids),
            "truncated": off + lim < total,
            "search_mode": "local_page",
        }

    matched: list[dict[str, Any]] = []
    scanned = 0
    missing = 0
    truncated = False

    if file_id is not None:
        search_mode = "local_file"
        all_rows = client.get_file_strings(int(file_id))
        fname = ""
        try:
            for f in client.list_files():
                if f.id == int(file_id):
                    fname = f.name
                    break
        except Exception:  # noqa: BLE001
            pass
        for s in all_rows:
            if s.file_id not in (None, int(file_id)):
                raise ValueError("平台返回的词条不属于指定文件")
            if int(s.id) not in local_ts:
                continue
            scanned += 1
            row = string_view(s)
            if fname and (not row["file_name"] or row["file_name"].startswith("#")):
                row["file_name"] = fname
            if not _match_row_filters(row, stage=stage, key=key, original=original, kw=kw):
                continue
            row["local_uploaded_at"] = local_ts[int(s.id)]
            matched.append(row)
    elif len(ledger_rows) <= 500:
        search_mode = "local_exact"
        all_ids = [int(r["id"]) for r in ledger_rows]
        fetched = fetch_rows_for_ids(client, all_ids, file_ids=local_fids, strict=True)
        scanned = len(fetched)
        missing = len(all_ids) - scanned
        for row in fetched:
            if not _match_row_filters(row, stage=stage, key=key, original=original, kw=kw):
                continue
            row["local_uploaded_at"] = local_ts.get(int(row["id"]), 0.0)
            matched.append(row)
    else:
        search_mode = "local_scan"
        deadline = _time.monotonic() + max(0.5, float(deadline_s))
        for s in client.iter_strings(page_size=500, stage=stage, max_items=max_scan + 1, strict=True):
            if scanned >= max_scan or _time.monotonic() >= deadline:
                truncated = True
                break
            scanned += 1
            if int(s.id) not in local_ts:
                continue
            row = string_view(s)
            if not _match_row_filters(row, stage=stage, key=key, original=original, kw=kw):
                continue
            row["local_uploaded_at"] = local_ts[int(s.id)]
            matched.append(row)

    matched.sort(key=lambda r: float(r.get("local_uploaded_at") or 0.0), reverse=True)
    total = len(matched)
    page_items = matched[off : off + lim]
    return {
        "items": page_items,
        "offset": off,
        "limit": lim,
        "total": total,
        "local_only": True,
        "local_total": len(ledger_rows),
        "missing": missing,
        "scanned": scanned,
        "truncated": truncated or (off + lim < total),
        "search_mode": search_mode,
    }


def _normalize_query(
    raw: dict[str, Any],
    idx: int,
    *,
    default_file_id: int | None,
    default_stage: int | None,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"第 {idx} 条查询必须是 JSON 对象")
    unknown = set(raw.keys()) - _ALLOWED_QUERY_KEYS
    if unknown:
        raise ValueError(f"第 {idx} 条查询包含未知字段：{', '.join(sorted(unknown))}")

    q: dict[str, Any] = {}
    if raw.get("label") is not None:
        if not isinstance(raw["label"], str):
            raise ValueError(f"第 {idx} 条查询 label 必须是字符串")
        q["label"] = raw["label"]

    for int_field in ("id", "file_id"):
        if raw.get(int_field) is not None:
            val = raw[int_field]
            if type(val) is not int or val <= 0:
                raise ValueError(f"第 {idx} 条查询 {int_field} 必须是正整数")
            q[int_field] = val
    if "file_id" not in q and default_file_id is not None:
        q["file_id"] = int(default_file_id)

    if raw.get("stage") is not None:
        st = raw["stage"]
        if type(st) is not int or st not in STAGE_ZH:
            raise ValueError(f"第 {idx} 条查询 stage 非法：{st!r}")
        q["stage"] = st
    elif default_stage is not None:
        if default_stage not in STAGE_ZH:
            raise ValueError("未知的词条阶段")
        q["stage"] = int(default_stage)

    for str_field in ("key", "original", "original_contains"):
        if raw.get(str_field) is not None:
            val = raw[str_field]
            if not isinstance(val, str) or not val:
                raise ValueError(f"第 {idx} 条查询 {str_field} 必须是非空字符串")
            q[str_field] = val

    if not any(k in q for k in ("id", "key", "original", "original_contains")):
        raise ValueError(f"第 {idx} 条查询至少需要 id、key、original、original_contains 之一")
    return q


def _row_matches_query(row: dict[str, Any], q: dict[str, Any]) -> bool:
    if "id" in q and int(row["id"]) != q["id"]:
        return False
    if "file_id" in q and int(row.get("file_id") or 0) != q["file_id"]:
        return False
    if "stage" in q and int(row["stage"]) != q["stage"]:
        return False
    if "key" in q and row.get("key") != q["key"]:
        return False
    if "original" in q and row.get("original") != q["original"]:
        return False
    if "original_contains" in q and q["original_contains"] not in (row.get("original") or ""):
        return False
    return True


def lookup_strings_batch(
    client: ParaTranzClient,
    queries: Sequence[dict[str, Any]],
    *,
    default_file_id: int | None = None,
    default_stage: int | None = None,
    max_queries: int = MAX_LOOKUP_QUERIES,
) -> dict[str, Any]:
    """批量只读精确查证词条。

    - 含 `id` 的查询先批量通过 `fetch_rows_for_ids(..., strict=True)` 精确拉取；
    - 其余按 `key` / `original` / `original_contains` 的查询合并为单次严格分页扫描
      （`iter_strings(strict=True)`），杜绝把分页异常或截断误判为 `not_found`；
    - 每条查询独立给出 `matched`（唯一命中）、`ambiguous`（多条命中）或 `not_found`。
    """
    if default_stage is not None and default_stage not in STAGE_ZH:
        raise ValueError("未知的词条阶段")
    if not queries:
        raise ValueError("查询清单不能为空")
    if len(queries) > max_queries:
        raise ValueError(f"单次批量查证最多支持 {max_queries} 条查询")

    normalized = [
        _normalize_query(raw, idx, default_file_id=default_file_id, default_stage=default_stage)
        for idx, raw in enumerate(queries, 1)
    ]

    id_indices: list[int] = [i for i, q in enumerate(normalized) if "id" in q]
    scan_indices: list[int] = [i for i, q in enumerate(normalized) if "id" not in q]

    hits: list[list[dict[str, Any]]] = [[] for _ in normalized]

    if id_indices:
        uniq_ids = list(dict.fromkeys(normalized[i]["id"] for i in id_indices))
        id_fids = {
            normalized[i]["id"]: normalized[i]["file_id"]
            for i in id_indices
            if "file_id" in normalized[i]
        }
        fetched_by_id = {
            int(row["id"]): row
            for row in fetch_rows_for_ids(client, uniq_ids, file_ids=id_fids or None, strict=True)
        }
        for i in id_indices:
            q = normalized[i]
            row = fetched_by_id.get(q["id"])
            if row is not None and _row_matches_query(row, q):
                hits[i].append(row)

    if scan_indices:
        file_names: dict[int, str] = {}
        try:
            file_names = {f.id: f.name for f in client.list_files()}
        except Exception:  # noqa: BLE001
            pass

        scan_queries = [normalized[i] for i in scan_indices]
        if all("file_id" in q for q in scan_queries):
            scope_files: list[int] | None = sorted({q["file_id"] for q in scan_queries})
        else:
            scope_files = None

        stages = {q.get("stage") for q in scan_queries}
        scope_stage = next(iter(stages)) if len(stages) == 1 else None

        # 按 key 建索引以加速纯 key 查证；无 key 的查询线性遍历匹配
        by_key: dict[str, list[int]] = {}
        no_key: list[int] = []
        for idx in scan_indices:
            k = normalized[idx].get("key")
            if k is not None:
                by_key.setdefault(k, []).append(idx)
            else:
                no_key.append(idx)

        allowed_files = set(scope_files) if scope_files is not None else None
        for item in client.iter_strings(file=scope_files, stage=scope_stage, strict=True):
            if allowed_files is not None and item.file_id not in allowed_files:
                raise ValueError("平台返回的词条不属于指定文件")
            candidates = list(by_key.get(item.key, ())) + no_key
            if not candidates:
                continue
            row = string_view(item)
            fname = file_names.get(int(row.get("file_id") or 0), "")
            if fname and (not row["file_name"] or row["file_name"].startswith("#")):
                row["file_name"] = fname
            for idx in candidates:
                if _row_matches_query(row, normalized[idx]):
                    hits[idx].append(row)

    results: list[dict[str, Any]] = []
    matched_cnt = 0
    ambiguous_cnt = 0
    not_found_cnt = 0
    for q, matched_rows in zip(normalized, hits, strict=True):
        n = len(matched_rows)
        if n == 0:
            status = "not_found"
            not_found_cnt += 1
        elif n == 1:
            status = "matched"
            matched_cnt += 1
        else:
            status = "ambiguous"
            ambiguous_cnt += 1
        results.append({
            "query": q,
            "status": status,
            "count": n,
            "items": matched_rows,
        })

    return {
        "total_queries": len(results),
        "matched": matched_cnt,
        "ambiguous": ambiguous_cnt,
        "not_found": not_found_cnt,
        "results": results,
    }
