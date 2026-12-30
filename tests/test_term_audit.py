from __future__ import annotations

import json
import os
import subprocess

import pytest
from typer.testing import CliRunner

from paratranz_agent.cli import app
from paratranz_agent.client import ParaTranzClient
from paratranz_agent.fake import FakeParaTranz
from paratranz_agent.models import StringItem
from paratranz_agent.qa import name_terms
from paratranz_agent.store import Store


@pytest.fixture
def ptz(tmp_path):
    cfg = tmp_path / "agent.yml"
    cfg.write_text("state_dir: state\n", encoding="utf-8")
    runner = CliRunner()

    def run(*args, code=0):
        result = runner.invoke(app, ["revise", *args, "--config", str(cfg), "--mock", "--json"])
        assert result.exit_code == code, (result.output, result.exception)
        return json.loads(result.output)
    return run


def seed(tmp_path, strings, terms=None):
    state = FakeParaTranz().state
    if terms is not None:
        state["terms"] = [{"id": i, **t} for i, t in enumerate(terms, 1)]
    state["strings"] = [
        {"id": 1000 + i, "key": f"key{i}", "fileId": 101, "original": src,
         "translation": dst, "stage": stage, "context": "line"}
        for i, (src, dst, stage) in enumerate(strings)
    ]
    path = tmp_path / "state" / "fake_platform.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")
    return path


def test_mounted_scan_draft_validate_apply(ptz, tmp_path, monkeypatch):
    secret = "sk-" + "X" * 18
    platform = seed(tmp_path, [("Our FARMS are open.", "庄园开放了。", 2)], [
        {"term": "farm", "translation": "农场", "variants": ["farms"],
         "caseSensitive": True, "note": "建筑 " + secret},
    ])
    before = platform.read_bytes()
    out = tmp_path / "草稿.json"
    args = ("scan-terms", "--term", "Farms", "--file-id", "101", "--out-batch", str(out))
    preview = ptz(*args)
    assert preview["scan_complete"] and preview["dry_run"] and not preview["exported"]
    assert preview["matched"] == preview["count"] == 1
    assert not out.exists()
    result = ptz(*args, "--yes")
    assert result["exported"] and not result["dry_run"] and not result["truncated"]
    assert result["term_source"] == "platform"
    assert result["findings"][0]["issues"][0]["note"].startswith("建筑 ")
    assert secret not in json.dumps(result) and secret not in out.read_text("utf-8")
    assert platform.read_bytes() == before and not (platform.parent / "agent.db").exists()
    batch = json.loads(out.read_text("utf-8"))
    assert batch["format"] == "ptz.revision.v1"
    assert preview["batch_id"] == result["batch_id"] == batch["batch_id"]
    row, = batch["items"]
    assert row["context"] == "line" and row["reason"] and "农场" in row["reason"]
    assert row["new_translation"] == row["base_translation"] == "庄园开放了。"
    assert row["target_stage"] == row["base_stage"] == 2
    assert ptz("validate-batch", str(out))["unchanged"] == [1000]
    with monkeypatch.context() as m:
        m.setattr(ParaTranzClient, "batch_edit_strings", lambda *a, **kw: pytest.fail("unexpected write"))
        assert ptz("apply-batch", str(out), "--yes")["written"] == []
    row["new_translation"] = "我们的农场开放了。"
    out.write_text(json.dumps(batch), encoding="utf-8")
    assert ptz("validate-batch", str(out))["passed"] == 1
    assert ptz("apply-batch", str(out))["ready"] == [1000]
    assert ptz("apply-batch", str(out), "--yes")["written"] == [1000]


def test_full_glossary_resolves_names_before_filter(ptz, tmp_path):
    seed(tmp_path, [
        ("Sam said hi.", "有人问好。", 1), ("See Sandy.", "看她。", 1),
        ("sandy ground", "沙地", 1), ('<<npc "Sandy">>', '<<npc "桑迪">>', 2),
        ("Sam and Sandy", "两人", 3), ("On the farm", "在庄园", 3),
    ], [
        {"term": "Sandra", "translation": "桑迪", "note": "人名", "variants": ["Sam", "Sandy"]},
        {"term": "Samuel", "translation": "山姆", "pos": "propn", "variants": ["Sam"]},
        {"term": "farm", "translation": "农场"},
    ])
    out = tmp_path / "draft.json"
    result = ptz("scan-terms", "--names-only", "--term", "sAnDy", "--out-batch", str(out), "--yes")
    assert [r["id"] for r in result["findings"]] == [1001, 1003, 1004]
    assert [r["issues"][0]["rule"] for r in result["findings"]] == [
        "name_mismatch", "name_argument", "name_mismatch",
    ]
    assert result["issue_count"] == 3
    snapshot = {t["term"]: t for t in json.loads(out.read_text("utf-8"))["terms"]}
    assert set(snapshot) == {"Sandra", "Samuel"}
    assert "sam" not in name_terms(snapshot)
    assert ptz("scan-terms", "--names-only")["matched"] == 3
    assert ptz("scan-terms", "--term", "Sandra", "--term", "farm")["matched"] == 4
    assert ptz("scan-terms")["matched"] == 4


def test_stage_scope_and_nonblank(ptz, tmp_path):
    seed(tmp_path, [("farm", "村庄", s) for s in (1, 2, 3, 5, 0, -1, 9)] + [("farm", " \t", 1)])
    assert ptz("scan-terms")["checked"] == 3
    assert ptz("scan-terms", "--allow-reviewed")["matched"] == 4
    assert ptz("scan-terms", "--stage", "3", "--stage", "1")["matched"] == 2
    result = ptz("scan-terms", "--stage", "5", "--allow-reviewed", "--workers", "1")
    assert result["workers"] == 1 and result["matched"] == 1
    assert result["findings"][0]["id"] == 1003


def test_cache_source_is_project_scoped_readonly(ptz, tmp_path, monkeypatch):
    monkeypatch.setattr(ParaTranzClient, "iter_terms", lambda *a, **kw: pytest.fail("platform terms"))
    args = ("scan-terms", "--term-source", "cache")
    assert not ptz(*args, code=1)["scan_complete"]
    assert not (tmp_path / "state").exists()
    seed(tmp_path, [("Many FARMS here", "庄园", 1), ("Ranch", "牧场", 1)])
    db = tmp_path / "state" / "agent.db"
    with Store(db) as store:
        store.term_upsert("farm", "农场", variants=["farms"], note="建筑", project=6896)
        store.term_upsert("Ranch", "农场", project=123)
        store.term_upsert("Many", "很多", status="stale", project=6896)
    before = db.read_bytes()
    result = ptz(*args)
    assert result["term_source"] == "cache" and result["term_count"] == 1
    assert result["matched"] == 1 and result["findings"][0]["issues"][0]["note"] == "建筑"
    assert db.read_bytes() == before


@pytest.mark.parametrize("args", [
    ("--stage", "5"), ("--stage", "0"), ("--stage", "-1"), ("--stage", "9"),
    ("--term", "  "), ("--term-source", "other"), ("--yes",), ("--file-id", "9999"),
])
def test_invalid_arguments(ptz, args):
    result = ptz("scan-terms", *args, code=2)
    assert not result["ok"] and not result["scan_complete"] and not result["exported"]


@pytest.mark.parametrize("fail", [False, True])
def test_full_strict_pagination_even_after_limit(ptz, tmp_path, monkeypatch, fail):
    def page_strings(self, *, page, page_size, stage, file):
        assert stage is None and file == [101]
        item = StringItem(id=page, original="farm", translation="庄园", key=str(page), fileId=101, stage=1)
        if fail and page == 3:
            return [], {}
        return [item], {"page": page, "pageCount": 3}

    monkeypatch.setattr(ParaTranzClient, "page_strings", page_strings)
    out = tmp_path / "draft.json"
    result = ptz("scan-terms", "--limit", "1", "--workers", "2", "--file-id", "101",
                 "--term", "farm", "--out-batch", str(out), "--yes", code=2 if fail else 0)
    if fail:
        assert not result["scan_complete"] and not result["exported"] and not out.exists()
        assert "不完整" in result["error"]
        return
    assert result["scan_complete"] and result["truncated"]
    assert result["pages"] == result["scanned"] == result["matched"] == 3
    assert result["count"] == 1 and result["strategy"] == "concurrent_pages"
    batch = json.loads(out.read_text("utf-8"))
    assert batch["truncated"] and [r["id"] for r in batch["items"]] == [1]


def test_glossary_pagination_failure_never_exports(ptz, tmp_path, monkeypatch):
    original = ParaTranzClient._terms_page

    def repeated(self, *, page, page_size):
        items, _ = original(self, page=1, page_size=page_size)
        return items, {"page": page, "pageCount": 2}

    monkeypatch.setattr(ParaTranzClient, "_terms_page", repeated)
    out = tmp_path / "draft.json"
    result = ptz("scan-terms", "--out-batch", str(out), "--yes", code=2)
    assert "重复" in result["error"] and not result["scan_complete"] and not out.exists()


def test_refuse_existing_file_and_linked_ancestor(ptz, tmp_path):
    out = tmp_path / "draft.json"
    out.write_bytes(b"keep")
    assert not ptz("scan-terms", "--out-batch", str(out), "--yes", code=2)["exported"]
    assert out.read_bytes() == b"keep"
    target = tmp_path / "target"
    (target / "sub").mkdir(parents=True)
    link = tmp_path / "link"
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
                       check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    result = ptz("scan-terms", "--out-batch", str(link / "sub" / "draft.json"), "--yes", code=2)
    assert "联接" in result["error"] and not list((target / "sub").iterdir())
