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
from paratranz_agent.string_query import fetch_rows_for_ids, lookup_strings_batch, query_local_uploaded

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

