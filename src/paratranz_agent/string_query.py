"""无 Web 依赖的词条批量查证与本机上传筛选服务。

供无头 CLI（`ptz strings --local-only`、`ptz lookup-strings`）与 WebUI 路由共享：
- `fetch_rows_for_ids`：三级无损批量拉取（涉及文件整拉 → 少量文件扫描 → 逐条兜底）；
- `query_local_uploaded`：按本机账本反查上传词条，支持时间窗、文件、阶段与精确键/原文过滤；
- `lookup_strings_batch`：单次严格扫描完成批量多条件查证，区分 `matched` / `ambiguous` / `not_found`。
"""
from __future__ import annotations

import time as _time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Iterator, Sequence

from .client import (
    FILE_FILTER_CHUNK,
    ParaTranzClient,
    ParaTranzError,
    _check_query_page,
    _check_query_total,
    _merge_query_total,
)
from .models import STAGE_ZH, StringItem, string_view
from .store import Store

MAX_LOCAL_HOURS = 24 * 365
MAX_LOOKUP_QUERIES = 500
DEFAULT_LOOKUP_WORKERS = 6
MAX_LOOKUP_WORKERS = 8
MAX_SERVER_FILTER_QUERIES = 50
HARD_MAX_SCAN_PAGES = 2000
VALID_SCAN_MODES = ("auto", "full")
_ALLOWED_QUERY_KEYS = frozenset({"id", "file_id", "key", "original", "original_contains", "stage", "label"})


def _is_safe_server_filter(val: str) -> bool:
    return (
        isinstance(val, str)
        and 1 <= len(val) <= 120
        and bool(val.strip())
        and "\\" not in val
        and not any(ord(c) < 32 for c in val)
    )


def _server_filter_for_query(q: dict[str, Any]) -> tuple[str, str] | None:
    # 仅对精确 key 或精确 original 启用服务端窄化：纯片段 original_contains 若遇到精确匹配型服务端
    # 会漏掉包含该片段的更长原文并把 ambiguous 误判为唯一 matched，故纯片段查询必须走全量扫描。
    if "key" in q and _is_safe_server_filter(q["key"]):
        return ("key", q["key"])
    if "original" in q and _is_safe_server_filter(q["original"]):
        return ("original", q["original"])
    return None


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

        eff_workers = max(1, int(workers or 1))
        if eff_workers == 1 or len(hint_fids) == 1:
            for fid in hint_fids:
                _fetch_file(fid)
        else:
            with ThreadPoolExecutor(max_workers=min(eff_workers, len(hint_fids))) as pool:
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

        eff_workers = max(1, int(workers or 1))
        if eff_workers == 1 or len(still_missing) == 1:
            for sid in still_missing:
                _, row = _fetch_one(sid)
                if row is not None:
                    found[sid] = row
        else:
            with ThreadPoolExecutor(max_workers=min(eff_workers, len(still_missing))) as pool:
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


def iter_strings_parallel(
    client: ParaTranzClient,
    *,
    file: Sequence[int] | None = None,
    stage: int | None = None,
    key: str | None = None,
    original: str | None = None,
    page_size: int = 500,
    workers: int = DEFAULT_LOOKUP_WORKERS,
    max_pages: int = HARD_MAX_SCAN_PAGES,
    stats: dict[str, Any] | None = None,
    prefetched_first: tuple[list[StringItem], dict[str, Any]] | None = None,
) -> Iterator[StringItem]:
    """严格并发分页迭代词条：按页序确定性产出，逐页校验页码、重复 ID 与跨页总数。

    - `workers == 1` 或平台响应为裸数组（无 `pageCount`）时无损回退严格顺序分页；
    - `workers > 1` 且响应含 `pageCount` 时，先探测第 1 页获取 `pageCount`/`rowCount`，再用有界滑动窗口
      （最多预取 `2 * workers` 页）通过线程池并发拉取 `2..pageCount` 页，自动受 `client.limiter` 限流保护；
    - 任一页发生网络/HTTP 错、页码错位、重复 ID、`pageCount`/`rowCount` 前后漂移或超页数上限时，
      立即取消未开始任务并抛错，绝不把截断或异常伪装成完整结果。
    """
    if type(workers) is not int or not 1 <= workers <= MAX_LOOKUP_WORKERS:
        raise ValueError(f"workers 必须是 1 到 {MAX_LOOKUP_WORKERS} 之间的整数")
    hard_cap = max(1, int(max_pages or HARD_MAX_SCAN_PAGES))
    if stats is not None:
        stats.setdefault("pages", 0)
        stats.setdefault("scanned", 0)
        stats["workers"] = workers
        stats["strategy"] = "sequential"

    filter_kw: dict[str, Any] = {}
    if key is not None:
        filter_kw["key"] = key
    if original is not None:
        filter_kw["original"] = original

    has_page_strings = callable(getattr(client, "page_strings", None))
    if not has_page_strings:
        for item in client.iter_strings(
            page_size=page_size, file=file, stage=stage, max_pages=hard_cap, strict=True
        ):
            if stats is not None:
                stats["scanned"] += 1
            yield item
        return

    if file:
        uniq_files = list(dict.fromkeys(int(fid) for fid in file))
        file_chunks: list[list[int] | None] = [
            uniq_files[i : i + FILE_FILTER_CHUNK]
            for i in range(0, len(uniq_files), FILE_FILTER_CHUNK)
        ]
    else:
        file_chunks = [None]

    queue_chunks: list[list[int] | None] = list(file_chunks)
    seen: set[int] = set()
    pages_used = 0
    used_concurrent = False
    pending_first = prefetched_first if len(queue_chunks) == 1 else None

    while queue_chunks:
        if pages_used >= hard_cap:
            raise ValueError("平台词条超过读取页数上限，结果不完整")
        chunk_files = queue_chunks.pop(0)
        if pending_first is not None:
            first_batch, meta = pending_first
            pending_first = None
        else:
            try:
                first_batch, meta = client.page_strings(
                    page=1, page_size=page_size, file=chunk_files, stage=stage, **filter_kw
                )
            except ParaTranzError as exc:
                if exc.status == 414 and chunk_files and len(chunk_files) > 1:
                    mid = len(chunk_files) // 2
                    queue_chunks.insert(0, chunk_files[mid:])
                    queue_chunks.insert(0, chunk_files[:mid])
                    continue
                raise

        pages_used += 1
        if stats is not None:
            stats["pages"] += 1

        page_count_raw = meta.get("pageCount") if isinstance(meta, dict) else None
        if page_count_raw is None:
            # 裸数组/无分页元信息：无损回退严格顺序分页（直接消费第 1 页已校验内容）
            _check_query_page(first_batch, meta, 1, seen)
            expected_total = _merge_query_total(None, meta)
            chunk_count = 0
            for item in first_batch:
                seen.add(item.id)
                chunk_count += 1
                if stats is not None:
                    stats["scanned"] += 1
                yield item
            if not first_batch or len(first_batch) < page_size:
                _check_query_total(meta, chunk_count, expected_total)
                continue
            # 裸数组且满页：按顺序翻后续页
            page = 2
            while True:
                if pages_used >= hard_cap:
                    raise ValueError("平台词条超过读取页数上限，结果不完整")
                batch, pmeta = client.page_strings(
                    page=page, page_size=page_size, file=chunk_files, stage=stage, **filter_kw
                )
                pages_used += 1
                if stats is not None:
                    stats["pages"] += 1
                _check_query_page(batch, pmeta, page, seen)
                expected_total = _merge_query_total(expected_total, pmeta)
                if not batch:
                    _check_query_total(pmeta, chunk_count, expected_total)
                    break
                for item in batch:
                    seen.add(item.id)
                    chunk_count += 1
                    if stats is not None:
                        stats["scanned"] += 1
                    yield item
                if len(batch) < page_size:
                    _check_query_total(pmeta, chunk_count, expected_total)
                    break
                page += 1
            continue

        if type(page_count_raw) is not int or page_count_raw < 0:
            raise ValueError("平台分页元信息非法，结果不完整")
        page_count = page_count_raw

        _check_query_page(first_batch, meta, 1, seen)
        expected_total = _merge_query_total(None, meta)
        chunk_count = 0
        for item in first_batch:
            seen.add(item.id)
            chunk_count += 1
            if stats is not None:
                stats["scanned"] += 1
            yield item

        if not first_batch or page_count <= 1:
            _check_query_total(meta, chunk_count, expected_total)
            continue

        remaining = page_count - 1
        if pages_used + remaining > hard_cap:
            raise ValueError("平台词条超过读取页数上限，结果不完整")

        last_meta = meta
        if workers == 1:
            for p in range(2, page_count + 1):
                batch, pmeta = client.page_strings(
                    page=p, page_size=page_size, file=chunk_files, stage=stage, **filter_kw
                )
                pages_used += 1
                if stats is not None:
                    stats["pages"] += 1
                if "pageCount" in pmeta and pmeta["pageCount"] != page_count:
                    raise ValueError("平台分页总页数前后不一致，结果不完整")
                if not batch:
                    _check_query_total(pmeta, chunk_count, expected_total)
                    raise ValueError("平台分页提前结束，结果不完整")
                _check_query_page(batch, pmeta, p, seen)
                expected_total = _merge_query_total(expected_total, pmeta)
                last_meta = pmeta
                for item in batch:
                    seen.add(item.id)
                    chunk_count += 1
                    if stats is not None:
                        stats["scanned"] += 1
                    yield item
            _check_query_total(last_meta, chunk_count, expected_total)
            continue

        used_concurrent = True
        pool_n = min(workers, remaining)
        prefetch_cap = min(remaining, max(pool_n, pool_n * 2))

        def _fetch_page(
            p: int,
            files_arg: list[int] | None = chunk_files,
        ) -> tuple[list[StringItem], dict[str, Any]]:
            return client.page_strings(
                page=p, page_size=page_size, file=files_arg, stage=stage, **filter_kw
            )

        with ThreadPoolExecutor(max_workers=pool_n) as pool:
            inflight: dict[int, Future] = {}
            next_submit = 2
            try:
                while next_submit <= page_count and len(inflight) < prefetch_cap:
                    inflight[next_submit] = pool.submit(_fetch_page, next_submit)
                    next_submit += 1

                for p in range(2, page_count + 1):
                    fut = inflight.pop(p)
                    batch, pmeta = fut.result()
                    pages_used += 1
                    if stats is not None:
                        stats["pages"] += 1
                    if "pageCount" in pmeta and pmeta["pageCount"] != page_count:
                        raise ValueError("平台分页总页数前后不一致，结果不完整")
                    if not batch:
                        _check_query_total(pmeta, chunk_count, expected_total)
                        raise ValueError("平台分页提前结束，结果不完整")
                    _check_query_page(batch, pmeta, p, seen)
                    expected_total = _merge_query_total(expected_total, pmeta)
                    last_meta = pmeta
                    while next_submit <= page_count and len(inflight) < prefetch_cap:
                        inflight[next_submit] = pool.submit(_fetch_page, next_submit)
                        next_submit += 1
                    for item in batch:
                        seen.add(item.id)
                        chunk_count += 1
                        if stats is not None:
                            stats["scanned"] += 1
                        yield item
            except BaseException:
                for rem_fut in inflight.values():
                    rem_fut.cancel()
                raise

        _check_query_total(last_meta, chunk_count, expected_total)

    if stats is not None and used_concurrent:
        stats["strategy"] = "concurrent_pages"


def lookup_strings_batch(
    client: ParaTranzClient,
    queries: Sequence[dict[str, Any]],
    *,
    default_file_id: int | None = None,
    default_stage: int | None = None,
    max_queries: int = MAX_LOOKUP_QUERIES,
    workers: int = DEFAULT_LOOKUP_WORKERS,
    scan_mode: str = "auto",
) -> dict[str, Any]:
    """批量只读精确查证词条。

    - 含 `id` 的查询先批量通过 `fetch_rows_for_ids(..., strict=True)` 精确拉取；
    - 其余查询在 `scan_mode="auto"` 且无 `file_id`、项目页数显著多于查询条数且每条均可安全服务端过滤时，
      自动启用并发服务端窄化分页（`server_filtered`），同时对返回集合逐页做严格分页校验与本地精确复核；
    - 其余情况（小项目、指定 `file_id` 或 `scan_mode="full"`）执行单次严格并发分页全扫（`iter_strings_parallel`）；
    - 每条查询独立给出 `matched`（唯一命中）、`ambiguous`（多条命中）或 `not_found`。
    """
    t0 = _time.monotonic()
    mode = (scan_mode or "auto").strip().lower()
    if mode not in VALID_SCAN_MODES:
        raise ValueError(f"scan_mode 只能是 {' / '.join(VALID_SCAN_MODES)}")
    if default_stage is not None and default_stage not in STAGE_ZH:
        raise ValueError("未知的词条阶段")
    if type(workers) is not int or not 1 <= workers <= MAX_LOOKUP_WORKERS:
        raise ValueError(f"workers 必须是 1 到 {MAX_LOOKUP_WORKERS} 之间的整数")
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
    scanned_total = 0
    pages_total = 0
    strategy = "id_only"

    if id_indices:
        uniq_ids = list(dict.fromkeys(normalized[i]["id"] for i in id_indices))
        id_fids = {
            normalized[i]["id"]: normalized[i]["file_id"]
            for i in id_indices
            if "file_id" in normalized[i]
        }
        fetched_by_id = {
            int(row["id"]): row
            for row in fetch_rows_for_ids(
                client, uniq_ids, file_ids=id_fids or None, workers=workers, strict=True
            )
        }
        scanned_total += len(fetched_by_id)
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

        def _row_view(item: StringItem) -> dict[str, Any]:
            row = string_view(item)
            fname = file_names.get(int(row.get("file_id") or 0), "")
            if fname and (not row["file_name"] or row["file_name"].startswith("#")):
                row["file_name"] = fname
            return row

        prefetched_first: tuple[list[StringItem], dict[str, Any]] | None = None
        used_server_filter = False

        # 自适应超大项目快路径：先探测第 1 页；仅当无 file_id、项目总页数远超查询数且全部查询可安全窄化时启用
        if (
            mode == "auto"
            and scope_files is None
            and callable(getattr(client, "page_strings", None))
        ):
            filter_buckets: dict[tuple[str, str, int | None], list[int]] = {}
            all_filterable = True
            for idx in scan_indices:
                flt = _server_filter_for_query(normalized[idx])
                if flt is None:
                    all_filterable = False
                    break
                bkey = (flt[0], flt[1], normalized[idx].get("stage"))
                filter_buckets.setdefault(bkey, []).append(idx)

            if all_filterable and 0 < len(filter_buckets) <= MAX_SERVER_FILTER_QUERIES:
                first_batch, first_meta = client.page_strings(page=1, page_size=500, stage=scope_stage)
                page_count = first_meta.get("pageCount") if isinstance(first_meta, dict) else None
                if isinstance(page_count, int) and page_count > max(12, len(filter_buckets) * 4):
                    # 探针首条服务端过滤：必须使用与基线首页完全一致的 stage=scope_stage，
                    # 防止混合阶段查询把 stage 缩小误判为 key/original 过滤生效。
                    bucket_list = list(filter_buckets.items())
                    (p0_field, p0_val, p0_stage), _ = bucket_list[0]
                    p0_batch, p0_meta = client.page_strings(
                        page=1, page_size=500, stage=scope_stage, **{p0_field: p0_val}
                    )
                    p0_pages = p0_meta.get("pageCount") if isinstance(p0_meta, dict) else None
                    if isinstance(p0_pages, int) and p0_pages < page_count:
                        used_server_filter = True
                        pages_total += 1
                        reuse_probe = p0_stage == scope_stage
                        if not reuse_probe:
                            pages_total += 1
                        pool_n = min(workers, len(bucket_list))
                        inner_workers = max(1, workers // max(1, pool_n))

                        def _run_bucket(
                            idx_and_entry: tuple[int, tuple[tuple[str, str, int | None], list[int]]],
                        ) -> tuple[list[int], list[dict[str, Any]], dict[str, Any]]:
                            b_idx, ((field_name, field_val, f_stage), q_indices) = idx_and_entry
                            kw = {field_name: field_val}
                            sub_stats: dict[str, Any] = {"pages": 0, "scanned": 0}
                            pref = (p0_batch, p0_meta) if (b_idx == 0 and reuse_probe) else None
                            rows = [
                                _row_view(it)
                                for it in iter_strings_parallel(
                                    client,
                                    stage=f_stage,
                                    workers=inner_workers,
                                    stats=sub_stats,
                                    prefetched_first=pref,
                                    **kw,
                                )
                            ]
                            return q_indices, rows, sub_stats

                        indexed_buckets = list(enumerate(bucket_list))
                        if pool_n == 1:
                            bucket_outs = [_run_bucket(b) for b in indexed_buckets]
                        else:
                            with ThreadPoolExecutor(max_workers=pool_n) as pool:
                                futs = [pool.submit(_run_bucket, b) for b in indexed_buckets]
                                try:
                                    bucket_outs = [f.result() for f in futs]
                                except BaseException:
                                    for f in futs:
                                        f.cancel()
                                    raise

                        for q_indices, rows, sub_stats in bucket_outs:
                            pages_total += int(sub_stats["pages"])
                            scanned_total += int(sub_stats["scanned"])
                            for row in rows:
                                for idx in q_indices:
                                    if _row_matches_query(row, normalized[idx]):
                                        hits[idx].append(row)
                        strategy = "server_filtered"
                    else:
                        pages_total += 1
                        prefetched_first = (first_batch, first_meta)
                else:
                    prefetched_first = (first_batch, first_meta)

        if not used_server_filter:
            by_key: dict[str, list[int]] = {}
            no_key: list[int] = []
            for idx in scan_indices:
                k = normalized[idx].get("key")
                if k is not None:
                    by_key.setdefault(k, []).append(idx)
                else:
                    no_key.append(idx)

            allowed_files = set(scope_files) if scope_files is not None else None
            scan_stats: dict[str, Any] = {
                "pages": 0, "scanned": 0, "workers": workers, "strategy": "sequential",
            }
            for item in iter_strings_parallel(
                client,
                file=scope_files,
                stage=scope_stage,
                workers=workers,
                stats=scan_stats,
                prefetched_first=prefetched_first,
            ):
                if allowed_files is not None and item.file_id not in allowed_files:
                    raise ValueError("平台返回的词条不属于指定文件")
                candidates = list(by_key.get(item.key, ())) + no_key
                if not candidates:
                    continue
                row = _row_view(item)
                for idx in candidates:
                    if _row_matches_query(row, normalized[idx]):
                        hits[idx].append(row)
            scanned_total += int(scan_stats["scanned"])
            pages_total += int(scan_stats["pages"])
            strategy = str(scan_stats["strategy"])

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
        "scanned": scanned_total,
        "pages": pages_total,
        "workers": workers,
        "strategy": strategy,
        "elapsed_ms": int((_time.monotonic() - t0) * 1000),
        "results": results,
    }
