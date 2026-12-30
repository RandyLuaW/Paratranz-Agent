"""Step A 回归测试：无 Web 依赖的批量精确查证（lookup-strings）与本机上传筛选（strings --local-only）。"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from paratranz_agent.cli import app
from paratranz_agent.client import ParaTranzError
from paratranz_agent.models import StringItem
from paratranz_agent.store import Store
from paratranz_agent.string_query import (
    fetch_rows_for_ids,
    iter_strings_parallel,
    lookup_strings_batch,
    query_local_uploaded,
)

runner = CliRunner()


def _cfg(tmp_path: Path) -> Path:
    path = tmp_path / "agent.yaml"
    path.write_text(
        "project:\n  id: 6896\n  name: Demo\n"
        f"state_dir: {(tmp_path / 'state').as_posix()}\n",
        encoding="utf-8",
    )
    return path


def _row(sid: int, file_id: int, key: str, original: str, translation: str = "", stage: int = 1) -> dict:
    return {
        "id": sid,
        "fileId": file_id,
        "key": key,
        "original": original,
        "translation": translation,
        "context": "",
        "stage": stage,
    }


# ------------------------------------------------------- 1) 批量精确查证（含 6 截图键形态）
def test_lookup_strings_batch_six_key_review_and_ambiguity(client, fake):
    """模拟多文件下 6 条截图键 + 歧义原文 + 缺失键的单次严格扫描查证。"""
    fake.state["files"] = [
        {"id": 10, "name": "chapter1.json", "total": 4, "translated": 4, "checked": 0, "reviewed": 0, "disputed": 0, "words": 40},
        {"id": 20, "name": "chapter2.json", "total": 4, "translated": 4, "checked": 0, "reviewed": 0, "disputed": 0, "words": 40},
    ]
    fake.state["strings"] = [
        _row(101, 10, "k_01", "Niki glances back.", "尼基瞥了一眼。", 1),
        _row(102, 10, "k_02", "Niki circles around.", "尼基绕着走动。", 1),
        _row(103, 10, "k_03", "You notice Sydney.", "你注意到西德尼。", 3),
        _row(104, 10, "k_dup", "Open the door.", "打开门。", 1),
        _row(201, 20, "k_04", "Sydney smiles.", "悉尼笑了。", 3),
        _row(202, 20, "k_05", "Sam nods.", "山姆点了点头。", 1),
        _row(203, 20, "k_06", "Follow Niki.", "跟着尼基。", 1),
        _row(204, 20, "k_dup", "Open the door.", "开门。", 3),
    ]

    queries = [
        {"label": "shot-1", "key": "k_01", "original_contains": "Niki"},
        {"label": "shot-2", "key": "k_02"},
        {"label": "shot-3", "key": "k_03", "file_id": 10},
        {"label": "shot-4", "key": "k_04"},
        {"label": "shot-5", "key": "k_05"},
        {"label": "shot-6", "id": 203, "key": "k_06"},
        {"label": "ambiguous-key", "key": "k_dup"},
        {"label": "missing-key", "key": "k_missing"},
    ]

    out = lookup_strings_batch(client, queries)
    assert out["total_queries"] == 8
    assert out["matched"] == 6
    assert out["ambiguous"] == 1
    assert out["not_found"] == 1

    by_label = {r["query"]["label"]: r for r in out["results"]}
    assert by_label["shot-1"]["status"] == "matched"
    assert by_label["shot-1"]["items"][0]["id"] == 101
    assert by_label["shot-1"]["items"][0]["file_name"] == "chapter1.json"
    assert by_label["shot-6"]["status"] == "matched"
    assert by_label["shot-6"]["items"][0]["id"] == 203
    assert by_label["ambiguous-key"]["status"] == "ambiguous"
    assert by_label["ambiguous-key"]["count"] == 2
    assert by_label["missing-key"]["status"] == "not_found"


def test_lookup_strings_batch_rejects_bad_queries_and_incomplete_pages(client, monkeypatch):
    with pytest.raises(ValueError, match="未知字段"):
        lookup_strings_batch(client, [{"key": "a", "bogus": 1}])
    with pytest.raises(ValueError, match="至少需要"):
        lookup_strings_batch(client, [{"file_id": 10}])

    def incomplete_page(page: int = 1, page_size: int = 500, **kwargs):
        if page == 1:
            return [StringItem(id=1, key="k1", original="A", translation="", stage=0, fileId=1)], {
                "page": 1, "pageCount": 2, "rowCount": 2,
            }
        return [], {"page": 2, "pageCount": 2}

    monkeypatch.setattr(client, "_strings_page", incomplete_page)
    with pytest.raises(ValueError, match="总数不一致"):
        lookup_strings_batch(client, [{"key": "k_missing"}])


def test_cli_lookup_strings_with_input_file_and_flags(tmp_path):
    cfg = _cfg(tmp_path)
    qfile = tmp_path / "queries.json"
    qfile.write_text(
        json.dumps({"queries": [{"label": "one", "key": "m1"}, {"label": "miss", "key": "no_such"}]}),
        encoding="utf-8",
    )

    res = runner.invoke(app, ["lookup-strings", "--input", str(qfile), "--id", "1001", "--config", str(cfg), "--mock", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["total_queries"] == 3
    assert data["matched"] == 2
    assert data["not_found"] == 1


# ------------------------------------------------------- 2) 本机上传筛选 --local-only
def test_cli_strings_local_only_no_db_does_not_create_db(tmp_path):
    cfg = _cfg(tmp_path)
    db_path = tmp_path / "state" / "agent.db"

    res = runner.invoke(app, ["strings", "--local-only", "--config", str(cfg), "--mock", "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["ok"] is True
    assert data["database_exists"] is False
    assert data["local_only"] is True
    assert data["items"] == [] and data["local_total"] == 0
    assert not db_path.exists()

    bad = runner.invoke(app, ["strings", "--local-hours", "24", "--config", str(cfg), "--mock", "--json"])
    assert bad.exit_code == 2
    assert json.loads(bad.output)["ok"] is False


def test_cli_strings_local_only_filters_by_hours_file_key_and_original(tmp_path):
    cfg = _cfg(tmp_path)
    db_path = tmp_path / "state" / "agent.db"
    with Store(db_path) as store:
        # 1001（file 101）最近写入；1002（file 101）写入时间早于 48 小时
        store.ledger_mark("translate", "1001", "write", "ok", project=6896, file_id=101)
        store.ledger_mark("translate", "1002", "write", "ok", project=6896, file_id=101)
        old_ts = time.time() - 72 * 3600
        store.db.execute("UPDATE ledger SET ts=? WHERE item_id='1002'", (old_ts,))
        store.db.commit()

    # 无时间窗：两条均命中
    all_local = runner.invoke(app, ["strings", "--local-only", "--config", str(cfg), "--mock", "--json"])
    assert all_local.exit_code == 0, all_local.output
    d_all = json.loads(all_local.output)
    assert d_all["ok"] is True and d_all["local_total"] == 2
    assert {r["id"] for r in d_all["items"]} == {1001, 1002}
    assert all("local_uploaded_at" in r for r in d_all["items"])

    # 24 小时时间窗：仅 1001 命中
    recent = runner.invoke(app, ["strings", "--local-only", "--local-hours", "24", "--config", str(cfg), "--mock", "--json"])
    assert recent.exit_code == 0, recent.output
    d_recent = json.loads(recent.output)
    assert [r["id"] for r in d_recent["items"]] == [1001]

    # 配合 --file-id 和 --key 精确过滤（FakeParaTranz 中 #1001 的 key 为 m2）
    exact = runner.invoke(
        app,
        ["strings", "--local-only", "--file-id", "101", "--key", "m2", "--config", str(cfg), "--mock", "--json"],
    )
    assert exact.exit_code == 0, exact.output
    d_exact = json.loads(exact.output)
    assert [r["id"] for r in d_exact["items"]] == [1001]
    assert d_exact["search_mode"] == "local_file"


def test_local_only_propagates_read_error_in_strict_mode(client, store, monkeypatch):
    store.ledger_mark("translate", "1001", "write", "ok", project=client.project_id, file_id=0)

    def boom(sid: int):
        raise ParaTranzError(500, "upstream 500", f"/strings/{sid}")

    monkeypatch.setattr(client, "get_string", boom)
    with pytest.raises(ParaTranzError):
        query_local_uploaded(client, store, project=client.project_id)

    # 非 strict 模式下允许跳过错误返回空列表（兼容历史下钻）
    assert fetch_rows_for_ids(client, [1001], strict=False) == []


def test_local_only_large_ledger_raises_on_duplicate_page_in_strict_scan(client, store, monkeypatch):
    """审计回归：本机上传超过 500 条进入 local_scan 时，分页异常（重复页）必须显式报错，不能静默返回空且 truncated=False。"""
    for sid in range(1, 506):
        store.ledger_mark("translate", str(sid), "write", "ok", project=client.project_id, file_id=0)

    def dup_page(page: int = 1, page_size: int = 500, **kwargs):
        # 第 1 页和第 2 页返回完全相同的词条 ID，但声明还有更多页
        return [
            StringItem(id=9991, key="k1", original="A", translation="甲", stage=1, fileId=1),
            StringItem(id=9992, key="k2", original="B", translation="乙", stage=1, fileId=1),
        ], {"page": page, "pageCount": 3, "rowCount": 6}

    monkeypatch.setattr(client, "_strings_page", dup_page)
    with pytest.raises(ValueError, match="分页重复"):
        query_local_uploaded(client, store, project=client.project_id, stage=1)


# ------------------------------------------------------- 3) 超大项目严格并发分页查证
def test_iter_strings_parallel_multi_page_strict_concurrent_and_ordered(client, monkeypatch):
    """多页扫描启用并发线程池且严格按页序产出，无遗漏与重复。"""
    import threading

    pages_data: dict[int, list[StringItem]] = {}
    total_pages = 8
    per_page = 5
    for p in range(1, total_pages + 1):
        base = (p - 1) * per_page + 1
        pages_data[p] = [
            StringItem(id=sid, key=f"k_{sid}", original=f"Src {sid}", translation=f"译 {sid}", stage=1, fileId=10)
            for sid in range(base, base + per_page)
        ]

    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    def fake_page(page: int = 1, page_size: int = 500, **kwargs):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            if page > 1:
                time.sleep(0.03)
            return pages_data[page], {
                "page": page, "pageSize": per_page, "pageCount": total_pages, "rowCount": total_pages * per_page,
            }
        finally:
            with lock:
                in_flight -= 1

    monkeypatch.setattr(client, "_strings_page", fake_page)
    stats: dict = {}
    items = list(iter_strings_parallel(client, workers=4, stats=stats))
    assert [it.id for it in items] == list(range(1, total_pages * per_page + 1))
    assert max_in_flight >= 2
    assert stats["pages"] == total_pages
    assert stats["scanned"] == total_pages * per_page
    assert stats["strategy"] == "concurrent_pages"

    out = lookup_strings_batch(
        client,
        [{"label": "first", "key": "k_1"}, {"label": "last", "key": "k_40"}, {"label": "miss", "key": "k_999"}],
        workers=4,
    )
    assert out["matched"] == 2 and out["not_found"] == 1
    assert out["scanned"] == 40 and out["pages"] == 8 and out["strategy"] == "concurrent_pages"
    assert out["workers"] == 4 and out["elapsed_ms"] >= 0

    out_seq = lookup_strings_batch(
        client,
        [{"label": "first", "key": "k_1"}, {"label": "last", "key": "k_40"}],
        workers=1,
    )
    assert out_seq["matched"] == 2 and out_seq["scanned"] == 40 and out_seq["strategy"] == "sequential"


def test_iter_strings_parallel_rejects_anomalies_and_falls_back_for_bare_arrays(client, monkeypatch):
    """并发分页必须拒绝重复 ID、pageCount 漂移、rowCount 漂移、总数不足、超页限与 HTTP 错；裸数组无损退回顺序。"""
    with pytest.raises(ValueError, match="workers"):
        list(iter_strings_parallel(client, workers=0))
    with pytest.raises(ValueError, match="workers"):
        list(iter_strings_parallel(client, workers=9))
    with pytest.raises(ValueError, match="workers"):
        list(iter_strings_parallel(client, workers=True))  # type: ignore[arg-type]

    # 1) 跨页重复 ID
    def dup_across_pages(page: int = 1, page_size: int = 500, **kwargs):
        sid = 1 if page in (1, 2) else page
        return [StringItem(id=sid, key=f"k{sid}", original="A", translation="甲", stage=1, fileId=1)], {
            "page": page, "pageCount": 3, "rowCount": 3,
        }

    monkeypatch.setattr(client, "_strings_page", dup_across_pages)
    with pytest.raises(ValueError, match="分页重复"):
        list(iter_strings_parallel(client, workers=3))

    # 2) pageCount 前后漂移
    def page_count_drift(page: int = 1, page_size: int = 500, **kwargs):
        return [StringItem(id=page, key=f"k{page}", original="A", translation="甲", stage=1, fileId=1)], {
            "page": page, "pageCount": 3 if page == 1 else 4, "rowCount": 3,
        }

    monkeypatch.setattr(client, "_strings_page", page_count_drift)
    with pytest.raises(ValueError, match="总页数前后不一致"):
        list(iter_strings_parallel(client, workers=3))

    # 3) rowCount 前后漂移
    def row_count_drift(page: int = 1, page_size: int = 500, **kwargs):
        return [StringItem(id=page, key=f"k{page}", original="A", translation="甲", stage=1, fileId=1)], {
            "page": page, "pageCount": 3, "rowCount": 3 if page < 3 else 4,
        }

    monkeypatch.setattr(client, "_strings_page", row_count_drift)
    with pytest.raises(ValueError, match="总数前后不一致"):
        list(iter_strings_parallel(client, workers=3))

    # 4) 声明总数与实际不符
    def total_mismatch(page: int = 1, page_size: int = 500, **kwargs):
        return [StringItem(id=page, key=f"k{page}", original="A", translation="甲", stage=1, fileId=1)], {
            "page": page, "pageCount": 2, "rowCount": 5,
        }

    monkeypatch.setattr(client, "_strings_page", total_mismatch)
    with pytest.raises(ValueError, match="与声明总数不一致"):
        list(iter_strings_parallel(client, workers=2))

    # 5) 超页数上限
    def too_many_pages(page: int = 1, page_size: int = 500, **kwargs):
        return [StringItem(id=1, key="k1", original="A", translation="甲", stage=1, fileId=1)], {
            "page": 1, "pageCount": 50, "rowCount": 50,
        }

    monkeypatch.setattr(client, "_strings_page", too_many_pages)
    with pytest.raises(ValueError, match="超过读取页数上限"):
        list(iter_strings_parallel(client, workers=4, max_pages=10))

    # 6) 中途 HTTP 500 上抛
    def page2_boom(page: int = 1, page_size: int = 500, **kwargs):
        if page == 2:
            raise ParaTranzError(500, "boom", "/strings")
        return [StringItem(id=page, key=f"k{page}", original="A", translation="甲", stage=1, fileId=1)], {
            "page": page, "pageCount": 4, "rowCount": 4,
        }

    monkeypatch.setattr(client, "_strings_page", page2_boom)
    with pytest.raises(ParaTranzError):
        list(iter_strings_parallel(client, workers=3))

    # 7) 裸数组无 pageCount：无损回退顺序
    def bare_array(page: int = 1, page_size: int = 500, **kwargs):
        return [StringItem(id=10, key="k10", original="A", translation="甲", stage=1, fileId=1)], {}

    monkeypatch.setattr(client, "_strings_page", bare_array)
    st: dict = {}
    got = list(iter_strings_parallel(client, workers=4, stats=st))
    assert [x.id for x in got] == [10] and st["strategy"] == "sequential" and st["pages"] == 1


def test_cli_lookup_strings_workers_option_and_telemetry(tmp_path):
    cfg = _cfg(tmp_path)
    ok = runner.invoke(app, ["lookup-strings", "--key", "m1", "--workers", "4", "--config", str(cfg), "--mock", "--json"])
    assert ok.exit_code == 0, ok.output
    data = json.loads(ok.output)
    assert data["ok"] is True and data["matched"] == 1
    assert data["workers"] == 4 and data["scanned"] > 0 and data["pages"] >= 1
    assert data["strategy"] in ("sequential", "concurrent_pages") and data["elapsed_ms"] >= 0

    bad = runner.invoke(app, ["lookup-strings", "--key", "m1", "--workers", "9", "--config", str(cfg), "--mock", "--json"])
    assert bad.exit_code != 0

    bad_mode = runner.invoke(app, ["lookup-strings", "--key", "m1", "--scan-mode", "bogus", "--config", str(cfg), "--mock", "--json"])
    assert bad_mode.exit_code == 2 and json.loads(bad_mode.output)["ok"] is False


def test_lookup_strings_auto_server_filter_on_large_project_and_full_override(client, monkeypatch):
    """超大项目（如 544 页）无 file_id 时，auto 自动走并发服务端窄化；--scan-mode full 走全量并发分页。"""
    seen_calls: list[dict] = []

    def fake_page(page: int = 1, page_size: int = 500, key: str | None = None, original: str | None = None, **kwargs):
        seen_calls.append({"page": page, "key": key, "original": original})
        if key == "item_42|":
            return [
                StringItem(id=101, key="1item_42|", original="Other", translation="其他", stage=1, fileId=1),
                StringItem(id=102, key="item_42|", original="Alice walks past.", translation="爱丽丝走过。", stage=1, fileId=2),
            ], {"page": 1, "pageCount": 1, "rowCount": 2}
        if original == "You notice Bob is here.":
            return [
                StringItem(id=201, key="item_88|", original="You notice Bob is here.", translation="你注意到鲍勃在这里。", stage=1, fileId=3),
            ], {"page": 1, "pageCount": 1, "rowCount": 1}
        # 全量探测第 1 页宣称 544 页（超大项目）
        return [
            StringItem(id=page, key=f"other_{page}", original="x", translation="", stage=0, fileId=1),
        ], {"page": page, "pageCount": 544, "rowCount": 544}

    monkeypatch.setattr(client, "_strings_page", fake_page)
    out = lookup_strings_batch(
        client,
        [
            {"label": "k1", "key": "item_42|", "original_contains": "Alice walks"},
            {"label": "o1", "original": "You notice Bob is here."},
        ],
        workers=4,
        scan_mode="auto",
    )
    assert out["strategy"] == "server_filtered"
    assert out["matched"] == 2 and out["pages"] == 3 and out["scanned"] == 3
    by_label = {r["query"]["label"]: r for r in out["results"]}
    assert by_label["k1"]["items"][0]["id"] == 102
    assert by_label["o1"]["items"][0]["id"] == 201

    # 纯片段 original_contains（无精确 key/original）即使遇超大项目也必须走全扫，防止精确匹配服务端漏掉含该片段的更长原文
    def fake_exact_original_server(
        page: int = 1, page_size: int = 500, key: str | None = None, original: str | None = None, **kwargs
    ):
        all_rows = [
            StringItem(id=1, key="k1", original="Open", translation="打开", stage=1, fileId=1),
            StringItem(id=2, key="k2", original="Open the door", translation="开门", stage=1, fileId=1),
        ] + [
            StringItem(id=i, key=f"k{i}", original=f"Other {i}", translation="其他", stage=1, fileId=1)
            for i in range(3, 21)
        ]
        if original is not None:
            exact_hits = [r for r in all_rows if r.original == original]
            return exact_hits, {"page": 1, "pageCount": 1, "rowCount": len(exact_hits)}
        row = all_rows[page - 1]
        return [row], {"page": page, "pageCount": len(all_rows), "rowCount": len(all_rows)}

    monkeypatch.setattr(client, "_strings_page", fake_exact_original_server)
    frag = lookup_strings_batch(client, [{"original_contains": "Open"}], workers=4, scan_mode="auto")
    assert frag["strategy"] == "concurrent_pages"
    assert frag["ambiguous"] == 1 and frag["results"][0]["count"] == 2

    # scan_mode="full" 强制走全量并发分页（在 6 页小集上验证不传 key/original）
    seen_calls.clear()

    def fake_6pages(page: int = 1, page_size: int = 500, key: str | None = None, original: str | None = None, **kwargs):
        seen_calls.append({"page": page, "key": key, "original": original})
        return [
            StringItem(id=page, key=f"k_{page}", original=f"Src {page}", translation="译", stage=1, fileId=1),
        ], {"page": page, "pageCount": 6, "rowCount": 6}

    monkeypatch.setattr(client, "_strings_page", fake_6pages)
    full = lookup_strings_batch(client, [{"key": "k_6"}], workers=3, scan_mode="full")
    assert full["strategy"] == "concurrent_pages" and full["matched"] == 1 and full["pages"] == 6
    assert all(c["key"] is None and c["original"] is None for c in seen_calls)

    # 若服务端实际忽略 key/original 参数（首条过滤探针 pageCount 未缩小），自动退回单次全量并发扫描
    def fake_ignores_filter(page: int = 1, page_size: int = 500, **kwargs):
        return [
            StringItem(id=page, key=f"k_{page}", original=f"Src {page}", translation="译", stage=1, fileId=1),
        ], {"page": page, "pageCount": 15, "rowCount": 15}

    monkeypatch.setattr(client, "_strings_page", fake_ignores_filter)
    fallback = lookup_strings_batch(client, [{"key": "k_1"}, {"key": "k_15"}], workers=4, scan_mode="auto")
    assert fallback["strategy"] == "concurrent_pages" and fallback["matched"] == 2 and fallback["scanned"] == 15


def test_iter_strings_parallel_and_strict_reject_empty_page_with_missing_meta(client, monkeypatch):
    """审计回归：首页声明 20 页但无 rowCount、第 2 页返回空数组且丢失分页元信息时，串行/并发与 iter_strings 均须报错。"""
    def empty_page2_no_meta(page: int = 1, page_size: int = 500, **kwargs):
        if page == 1:
            return [StringItem(id=1, key="dup", original="A", translation="甲", stage=1, fileId=1)], {
                "page": 1, "pageCount": 20,
            }
        if page == 2:
            return [], {}
        return [StringItem(id=page, key="dup" if page == 3 else f"k{page}", original="A", translation="甲", stage=1, fileId=1)], {
            "page": page, "pageCount": 20,
        }

    monkeypatch.setattr(client, "_strings_page", empty_page2_no_meta)
    for w in (1, 4):
        with pytest.raises(ValueError, match="提前结束"):
            list(iter_strings_parallel(client, workers=w))
    with pytest.raises(ValueError, match="提前结束"):
        list(client.iter_strings(strict=True))


def test_lookup_strings_workers_passed_to_id_fetch_and_mixed_stage_probe_uses_same_stage(client, monkeypatch):
    """审计回归：ID 查询遵守 --workers 1 串行；混合阶段查询探测 key 过滤时须使用相同 stage 范围，避免退化放大请求。"""
    import threading

    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    def slow_get(sid: int):
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(0.02)
            return StringItem(id=sid, key=f"k{sid}", original=f"S{sid}", translation="译", stage=1, fileId=1)
        finally:
            with lock:
                in_flight -= 1

    monkeypatch.setattr(client, "get_string", slow_get)
    id_res = lookup_strings_batch(client, [{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4}], workers=1)
    assert id_res["matched"] == 4 and max_in_flight == 1

    # 混合 stage 查询（stage=1 与 stage=3），服务端只按 stage 缩页（10 页）而忽略 key 参数：
    # 探针必须用同一 scope_stage=None 与 20 页比较，识别出 key 过滤无效后退回单次 20 页全扫（共 21 次请求而非 62 次）。
    calls = 0

    def stage_only_server(page: int = 1, page_size: int = 500, stage: int | None = None, **kwargs):
        nonlocal calls
        calls += 1
        if stage in (1, 3):
            base = 0 if stage == 1 else 10
            sid = base + page
            return [StringItem(id=sid, key=f"k_{sid}", original="S", translation="译", stage=stage, fileId=1)], {
                "page": page, "pageCount": 10, "rowCount": 10,
            }
        st = 1 if page <= 10 else 3
        return [StringItem(id=page, key=f"k_{page}", original="S", translation="译", stage=st, fileId=1)], {
            "page": page, "pageCount": 20, "rowCount": 20,
        }

    monkeypatch.setattr(client, "_strings_page", stage_only_server)
    mixed = lookup_strings_batch(
        client,
        [{"key": "k_1", "stage": 1}, {"key": "k_15", "stage": 3}],
        workers=4,
        scan_mode="auto",
    )
    assert mixed["strategy"] == "concurrent_pages"
    assert mixed["matched"] == 2
    assert calls == 21

