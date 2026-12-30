from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from paratranz_agent.cli_revise import revise_app
from paratranz_agent.client import ParaTranzError
from paratranz_agent.config import AgentConfig
from paratranz_agent.fake import FakeParaTranz
from paratranz_agent.pipelines import revision_batch as rev
from paratranz_agent.store import Store


@pytest.fixture
def env(tmp_path):
    cfg = AgentConfig.model_validate({"state_dir": str(tmp_path / "state"), "project": {"id": 6896}})
    fake = FakeParaTranz()
    with fake.client() as client:
        yield fake, client, cfg


def export(env, ids=(1000, 1002), **options):
    _, client, cfg = env
    return rev.export_batch(client, cfg, None, mock=True, limit=100, ids=ids, **options)


def edit(batch):
    for row in batch.items:
        row.new_translation = {1000: r"嗨，\N[1]！欢迎来农场。", 1002: "作物成熟了。"}[row.id]
    return batch


def state(fake, sid):
    return next(row for row in fake.state["strings"] if row["id"] == sid)


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_export_modes_and_reviewed_opt_in(env):
    fake, _, _ = env
    state(fake, 1001)["stage"] = 2
    state(fake, 1002)["stage"] = 3
    state(fake, 1003).update(stage=9, translation="锁定")
    state(fake, 1004).update(stage=-1, translation="隐藏")
    state(fake, 1005).update(stage=1, translation=" \t")
    batch = export(env, ids=(), file_id=101)
    assert [r.id for r in batch.items] == [1000, 1001, 1002]
    assert [r.base_stage for r in batch.items] == [1, 2, 3]
    assert all(r.file_name == "www/data/Map001.json" and not r.changed for r in batch.items)
    assert [r.id for r in export(env, ids=(), stage=3, query="CROPS").items] == [1002]
    assert [r.id for r in export(env, ids=(), queries=[{"key": "m3", "file_id": 101}]).items] == [1002]
    with pytest.raises(ValueError, match="唯一"):
        export(env, ids=(), queries=[{"key": "missing"}])
    for sid in (1003, 1004, 1005, 1006, 1010):
        with pytest.raises(ValueError, match="不符合"):
            export(env, ids=[sid])
    assert export(env, ids=[1010], allow_reviewed=True).items[0].base_stage == 5
    with pytest.raises(ValueError, match="allow-reviewed"):
        export(env, ids=(), stage=5)
    assert len(export(env, ids=(), stage=5, allow_reviewed=True).items) == 3


@pytest.mark.parametrize("field,value", [
    ("id", 1), ("file_id", 1), ("file_name", "renamed.json"), ("key", "other"),
    ("original", "Other"), ("context", "Other"), ("base_translation", "基线已改"), ("base_stage", 3),
])
def test_immutable_metadata(env, tmp_path, field, value):
    _, client, cfg = env
    batch = export(env).model_dump()
    batch["items"][0][field] = value
    path = tmp_path / "batch.json"
    write_json(path, batch)
    with pytest.raises(ValueError, match="批次快照"):
        rev.read_batch(path, cfg, client.project_id, True)


@pytest.mark.parametrize("stage", [0, -1, 9, 4, "1", True, 1.0])
def test_strict_target_stages(env, tmp_path, stage):
    _, client, cfg = env
    batch = export(env).model_dump()
    batch["items"][0]["target_stage"] = stage
    path = tmp_path / "batch.json"
    write_json(path, batch)
    with pytest.raises(ValueError, match="字段非法"):
        rev.read_batch(path, cfg, client.project_id, True)


def test_validate_unchanged_blank_stage_only_and_qa(env):
    _, _, cfg = env
    batch = export(env)
    first, second = batch.items
    second.new_translation = "  "
    report = rev.validate_batch(batch, cfg)
    assert not report["ok"] and report["unchanged"] == [1000] and report["invalid"] == 1
    second.new_translation = second.base_translation
    second.target_stage = 3
    first.new_translation = "你好，欢迎到农场。"
    assert rev.validate_batch(batch, cfg)["invalid"] == 1
    report = rev.validate_batch(batch, cfg, allow_stage_upgrade=True)
    assert not report["ok"] and report["blocked"] == 1 and report["passed"] == 1
    first.new_translation = first.base_translation
    assert rev.validate_batch(batch, cfg, allow_stage_upgrade=True)["ok"]


def test_validation_uses_exported_terms(env):
    fake, _, cfg = env
    cfg.review.block_on = "warn"
    fake.state["terms"].append({"id": 2, "term": "Health Potion", "translation": "生命药水",
                                "pos": "noun", "variants": []})
    batch = export(env, ids=[1010], allow_reviewed=True)
    assert any(t.term == "Health Potion" and t.translation == "生命药水" for t in batch.terms)
    fake.state["terms"].clear()
    batch.items[0].new_translation = "花 50 金币买一瓶回血剂。"
    report = rev.validate_batch(batch, cfg)
    assert not report["ok"] and report["blocked"] == 1


@pytest.mark.parametrize("change,expected", [
    ("missing", "missing"), ("key", "identity_changed"), ("file", "identity_changed"),
    ("file_name", "identity_changed"), ("original", "source_changed"), ("context", "source_changed"),
    ("stage", "translation_or_stage_changed"), ("translation", "translation_or_stage_changed"),
    ("desired", "desired_without_checkpoint"), ("pending", "pending_review"),
])
def test_initial_conflict_prevents_all_writes(env, monkeypatch, change, expected):
    fake, client, cfg = env
    batch = edit(export(env))
    row = state(fake, 1002)
    with Store(cfg.state_location / "agent.db") as store:
        if change == "missing":
            fake.state["strings"].remove(row)
        elif change == "file":
            row["fileId"] = 102
        elif change == "file_name":
            fake.state["files"][0]["name"] = "renamed.json"
        elif change == "stage":
            row["stage"] = 2
        elif change == "desired":
            row["translation"] = batch.items[1].new_translation
        elif change == "pending":
            store.blocked_upsert(project=0, string_id=1002, original="source",
                                 translation="草案", reason="需复核")
        else:
            row[change] = "changed"
        monkeypatch.setattr(client, "batch_edit_strings", lambda *a, **k: pytest.fail("unexpected write"))
        result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert not result["ok"] and result["written"] == []
        assert {"id": 1002, "reason": expected} in result["conflicts"]
        assert not (cfg.state_location / "revisions").exists()


def test_dry_run_creates_no_state(env):
    fake, client, cfg = env
    batch = edit(export(env))
    result = rev.apply_batch(batch, client, cfg, None,
                             open_store=lambda: pytest.fail("unexpected store open"))
    assert result["ok"] and result["ready"] == [1000, 1002]
    assert not cfg.state_location.exists()
    assert state(fake, 1002)["translation"] == batch.items[1].base_translation


def test_write_readback_ledger_tm_audit_and_replay(env, monkeypatch):
    fake, client, cfg = env
    batch = edit(export(env))
    batch.items[0].reason = "token=do-not-include-this-secret"
    original = client.batch_edit_strings
    edits, progress = [], []

    def submit(items, *, idempotent):
        assert idempotent is False
        edits.extend(items)
        original(items, idempotent=idempotent)
        raise httpx.ReadError("response lost")

    def sync(ids):
        progress.extend(ids)
        return {"synced": len(ids)}

    monkeypatch.setattr(client, "batch_edit_strings", submit)
    monkeypatch.setattr(client, "sync_file_progress", sync)
    with Store(cfg.state_location / "agent.db") as store:
        result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert result["ok"] and result["written"] == [1000, 1002] and result["warnings"]
        for row in batch.items:
            assert state(fake, row.id)["translation"] == row.new_translation
            assert store.ledger_done("revise", str(row.id), "edit", project=client.project_id)
            tm = store.db.execute("SELECT target FROM tm WHERE source=?", (row.original,)).fetchone()
            assert tm["target"] == row.new_translation
        replay = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert replay["ok"] and replay["already_applied"] == [1000, 1002]
        assert replay["written"] == replay["recovered"] == []
        assert len(edits) == 2 and progress == [101]
        batch.items[0].new_translation = r"早安，\N[1]！欢迎来到农场。"
        with pytest.raises(ValueError, match="原有修订"):
            rev.apply_batch(batch, client, cfg, store, dry_run=False)
    log = (cfg.state_location / "revisions" / (batch.batch_id + ".jsonl")).read_text(encoding="utf-8")
    for row in batch.items:
        assert row.new_translation not in log and row.original not in log
    assert "secret" not in log
    events = rev.audit(cfg.state_location, batch_id=batch.batch_id, limit=2)
    assert [event["id"] for event in events] == [1002, 1000]
    assert {event["outcome"] for event in events} == {"written"}


def test_resume_partial_write_using_checkpoint(env, monkeypatch):
    _, client, cfg = env
    batch = edit(export(env))
    get_string, original = client.get_string, client.batch_edit_strings
    attempts = []
    response_lost = False

    def partial(items, *, idempotent):
        nonlocal response_lost
        attempts.append([row["id"] for row in items])
        if len(attempts) == 1:
            original(items[:1], idempotent=idempotent)
            response_lost = True
            raise httpx.ReadError("lost")
        original(items, idempotent=idempotent)

    def fetch(sid):
        if response_lost and sid == 1000:
            raise httpx.ConnectError("offline")
        return get_string(sid)

    monkeypatch.setattr(client, "batch_edit_strings", partial)
    monkeypatch.setattr(client, "get_string", fetch)
    path = cfg.state_location / "agent.db"
    with Store(path) as store:
        failed = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert not failed["ok"] and failed["unconfirmed"] == [1000, 1002]
        assert not store.ledger_done("revise", "1000", "edit")
    response_lost = False
    with Store(path) as store:
        preview = rev.apply_batch(batch, client, cfg, store)
        assert preview["ok"] and preview["recoverable"] == [1000] and preview["ready"] == [1002]
        result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert result["ok"] and result["recovered"] == [1000] and result["written"] == [1002]
    assert attempts == [[1000, 1002], [1002]]


def test_local_record_failure_recovers_without_resending(env, monkeypatch):
    _, client, cfg = env
    batch = edit(export(env, ids=[1002]))
    with Store(cfg.state_location / "agent.db") as store:
        with monkeypatch.context() as broken:
            def fail(*args, **kwargs):
                raise sqlite3.OperationalError("cannot record")

            broken.setattr(store, "ledger_mark", fail)
            result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
            assert not result["ok"] and result["unconfirmed"] == [1002]
        monkeypatch.setattr(client, "batch_edit_strings", lambda *a, **kw: pytest.fail("unexpected retry"))
        rebuilt = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert rebuilt["ok"] and rebuilt["recovered"] == [1002]


def test_torn_audit_tail_recovers_without_changing_on_read(env, monkeypatch):
    _, client, cfg = env
    batch = edit(export(env, ids=[1002]))
    audit_path = cfg.state_location / "revisions" / (batch.batch_id + ".jsonl")
    log = rev._log

    def interrupted_log(stream, batch, rows, outcome):
        if outcome == "written":
            stream.write(b'{"timestamp_ns":')
            stream.flush()
            raise OSError("append interrupted")
        log(stream, batch, rows, outcome)

    with Store(cfg.state_location / "agent.db") as store:
        with monkeypatch.context() as broken:
            broken.setattr(rev, "_log", interrupted_log)
            result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert not result["ok"]
        original = audit_path.read_bytes()
        assert original.endswith(b'{"timestamp_ns":')
        assert [event["outcome"] for event in rev.audit(cfg.state_location)] == ["intent"]
        assert audit_path.read_bytes() == original
        monkeypatch.setattr(client, "batch_edit_strings", lambda *a, **kw: pytest.fail("unexpected retry"))
        result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert result["ok"] and result["recovered"] == [1002]
        assert [event["outcome"] for event in rev.audit(cfg.state_location)] == ["recovered", "intent"]


def test_reported_count_cannot_confirm_write(env, monkeypatch):
    _, client, cfg = env
    batch = edit(export(env, ids=[1002]))
    monkeypatch.setattr(client, "batch_edit_strings", lambda *a, **kw: {"reported": 1})
    with Store(cfg.state_location / "agent.db") as store:
        result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert not result["ok"] and result["unconfirmed"] == [1002] and not result["written"]
        assert not store.ledger_done("revise", "1002", "edit")


def test_permission_denial_cannot_be_used_as_recovery_provenance(env, monkeypatch):
    fake, client, cfg = env
    batch = edit(export(env, ids=[1002]))

    def deny(*args, **kwargs):
        raise ParaTranzError(403, "secret-response-data", "/strings")

    monkeypatch.setattr(client, "batch_edit_strings", deny)
    with Store(cfg.state_location / "agent.db") as store:
        result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert not result["ok"] and not result["unconfirmed"] and "HTTP 403" in result["error"]
        assert "secret-response-data" not in result["error"]
        state(fake, 1002)["translation"] = batch.items[0].new_translation
        preview = rev.apply_batch(batch, client, cfg, store)
        assert preview["conflicts"] == [{"id": 1002, "reason": "desired_without_checkpoint"}]


def test_concurrent_pending_queue_insert_stops_write(env, monkeypatch):
    _, client, cfg = env
    batch = edit(export(env, ids=[1002]))
    db = cfg.state_location / "agent.db"
    log = rev._log

    def enqueue(stream, batch, rows, outcome):
        log(stream, batch, rows, outcome)
        if outcome == "intent":
            with Store(db) as other:
                other.blocked_upsert(project=batch.project_id, string_id=1002,
                                     original="source", translation="草案", reason="需复核")

    monkeypatch.setattr(rev, "_log", enqueue)
    monkeypatch.setattr(client, "batch_edit_strings", lambda *a, **kw: pytest.fail("unexpected write"))
    with Store(db) as store:
        result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
        assert not result["ok"] and result["conflicts"] == [{"id": 1002, "reason": "pending_review"}]


def test_second_writer_cannot_lock_same_batch(env):
    _, _, cfg = env
    batch = export(env)
    with (
        rev._audit_writer(cfg.state_location, batch.batch_id),
        pytest.raises(OSError),
        rev._audit_writer(cfg.state_location, batch.batch_id),
    ):
        pytest.fail("unexpected concurrent lock")


def test_later_chunk_is_rechecked(env, monkeypatch):
    fake, client, cfg = env
    batch = edit(export(env))
    original = client.batch_edit_strings
    calls = []

    def write(items, *, idempotent):
        calls.extend(row["id"] for row in items)
        state(fake, 1002)["translation"] = "别人已修改"
        return original(items, idempotent=idempotent)

    monkeypatch.setattr(rev, "CHUNK", 1)
    monkeypatch.setattr(client, "batch_edit_strings", write)
    with Store(cfg.state_location / "agent.db") as store:
        result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
    assert not result["ok"] and result["written"] == [1000] and calls == [1000]
    assert result["conflicts"] == [{"id": 1002, "reason": "translation_or_stage_changed"}]
    assert state(fake, 1002)["translation"] == "别人已修改"


def test_audit_absent_and_invalid_id_are_read_only(tmp_path):
    missing = tmp_path / "missing"
    assert rev.audit(missing) == []
    assert rev.audit(missing, batch_id="a" * 64) == []
    with pytest.raises(ValueError, match="batch_id"):
        rev.audit(missing, batch_id="../outside")
    assert not missing.exists()


def make_link(path: Path, dest: Path, *, directory: bool):
    if os.name == "nt" and directory:
        cmd = shutil.which("cmd.exe")
        assert cmd
        subprocess.run([cmd, "/d", "/c", "mklink", "/J", str(path), str(dest)],
                       check=True, capture_output=True)
    else:
        try:
            path.symlink_to(dest, target_is_directory=directory)
        except OSError as exc:
            pytest.skip(f"symlink unavailable: {exc}")


def test_audit_rejects_linked_directory_before_write(env, tmp_path, monkeypatch):
    _, client, cfg = env
    batch = edit(export(env))
    outside = tmp_path / "outside"
    outside.mkdir()
    cfg.state_location.mkdir()
    make_link(cfg.state_location / "revisions", outside, directory=True)
    monkeypatch.setattr(client, "batch_edit_strings", lambda *a, **kw: pytest.fail("unexpected write"))
    with pytest.raises(ValueError, match="联接"):
        rev.apply_batch(batch, client, cfg, None, dry_run=False)
    with pytest.raises(ValueError, match="联接"):
        rev.audit(cfg.state_location)
    assert list(outside.iterdir()) == []


def test_audit_rejects_linked_log(env, tmp_path):
    _, _, cfg = env
    root = cfg.state_location / "revisions"
    root.mkdir(parents=True)
    outside = tmp_path / "outside.jsonl"
    outside.write_text("do not read", encoding="utf-8")
    bid = "a" * 64
    make_link(root / (bid + ".jsonl"), outside, directory=False)
    with pytest.raises(ValueError, match="链接"):
        rev.audit(cfg.state_location, batch_id=bid)


def test_audit_rejects_hard_linked_log(env, tmp_path):
    _, _, cfg = env
    root = cfg.state_location / "revisions"
    root.mkdir(parents=True)
    outside = tmp_path / "outside.jsonl"
    outside.write_text("do not read", encoding="utf-8")
    bid = "a" * 64
    os.link(outside, root / (bid + ".jsonl"))
    with pytest.raises(ValueError, match="硬链接"):
        rev.audit(cfg.state_location, batch_id=bid)


def test_cli_export_validate_apply_audit(tmp_path, monkeypatch):
    cfg = tmp_path / "agent.yml"
    cfg.write_text("state_dir: example-state\n", encoding="utf-8")
    runner = CliRunner()

    def call(*args, code=0):
        result = runner.invoke(revise_app, [*args, "--config", str(cfg), "--mock", "--json"])
        assert result.exit_code == code, (result.output, result.exception)
        return json.loads(result.output)

    out = tmp_path / "revision.json"
    call("export-batch", "--id", "1002", "--out", str(out))
    assert not out.exists()
    call("export-batch", "--id", "1002", "--out", str(out), "--yes")
    assert not call("export-batch", "--id", "1002", "--out", str(out), "--yes", code=2)["ok"]
    exported = json.loads(out.read_text(encoding="utf-8"))
    exported["items"][0]["new_translation"] = "作物成熟了。"
    write_json(out, exported)
    with monkeypatch.context() as offline:
        offline.setattr(FakeParaTranz, "client", lambda *a, **k: pytest.fail("offline command used client"))
        assert call("validate-batch", str(out))["passed"] == 1
        assert call("audit")["events"] == []
    assert call("apply-batch", str(out))["ready"] == [1002]
    assert not (tmp_path / "example-state").exists()
    assert call("apply-batch", str(out), "--yes")["written"] == [1002]
    assert call("apply-batch", str(out), "--yes")["already_applied"] == [1002]
    assert call("audit", "--batch-id", exported["batch_id"], "--limit", "1")["events"][0]["id"] == 1002


def test_mounted_ptz_revise_roundtrip(tmp_path):
    """验证 revise_app 已挂载到根入口 ptz revise 并跑通导出、校验、预览/应用与审计。"""
    from paratranz_agent.cli import app as root_app

    cfg = tmp_path / "agent.yml"
    cfg.write_text("state_dir: mounted-state\n", encoding="utf-8")
    runner = CliRunner()
    out = tmp_path / "rev.json"

    def ptz(*args, code=0):
        res = runner.invoke(root_app, ["revise", *args, "--config", str(cfg), "--mock", "--json"])
        assert res.exit_code == code, (res.output, res.exception)
        return json.loads(res.output)

    assert ptz("audit")["events"] == []
    assert not (tmp_path / "mounted-state").exists()
    ptz("export-batch", "--id", "1002", "--out", str(out), "--yes")
    batch = json.loads(out.read_text(encoding="utf-8"))
    batch["items"][0]["new_translation"] = "作物已经可以收获了。"
    batch["items"][0]["reason"] = "润色"
    write_json(out, batch)
    assert ptz("validate-batch", str(out))["passed"] == 1
    assert ptz("apply-batch", str(out))["ready"] == [1002]
    assert ptz("apply-batch", str(out), "--yes")["written"] == [1002]
    events = ptz("audit", "--batch-id", batch["batch_id"])["events"]
    assert events and events[0]["id"] == 1002 and any(e.get("id") == 1002 for e in events)


def test_export_batch_scope_reads_all_pages_when_middle_page_drops_pagecount(env, monkeypatch):
    """审计回归：首页声明 3 页且无 rowCount、第 2 页有数据但缺失 pageCount 时，严格分页须继续读完第 3 页。"""
    _, client, cfg = env
    items_by_page = {
        1: [client.get_string(1000)],
        2: [client.get_string(1001)],
        3: [client.get_string(1002)],
    }

    def middle_missing_meta(page: int = 1, page_size: int = 500, **kwargs):
        if page == 1:
            return items_by_page[1], {"page": 1, "pageCount": 3}
        if page == 2:
            return items_by_page[2], {}
        return items_by_page[3], {"page": 3, "pageCount": 3}

    monkeypatch.setattr(client, "_strings_page", middle_missing_meta)
    batch = rev.export_batch(client, cfg, None, mock=True, limit=10, stage=1)
    assert [it.id for it in batch.items] == [1000, 1001, 1002]
    assert batch.truncated is False

    def page3_empty(page: int = 1, page_size: int = 500, **kwargs):
        if page == 1:
            return items_by_page[1], {"page": 1, "pageCount": 3}
        if page == 2:
            return items_by_page[2], {}
        return [], {}

    monkeypatch.setattr(client, "_strings_page", page3_empty)
    with pytest.raises(ValueError, match="提前结束"):
        rev.export_batch(client, cfg, None, mock=True, limit=10, stage=1)


def test_audit_orders_later_event_first_on_tied_timestamp_ns(env, monkeypatch):
    """Windows py3.11 粗粒度时钟下同毫秒连续写入的两条审计事件，audit 仍按最新追加优先。"""
    _, client, cfg = env
    batch = edit(export(env))
    monkeypatch.setattr(rev.time, "time_ns", lambda: 1_700_000_000_000_000_000)
    with Store(cfg.state_location / "agent.db") as store:
        result = rev.apply_batch(batch, client, cfg, store, dry_run=False)
    assert result["ok"] and result["written"] == [1000, 1002]
    events = rev.audit(cfg.state_location, batch_id=batch.batch_id, limit=2)
    assert [event["id"] for event in events] == [1002, 1000]


