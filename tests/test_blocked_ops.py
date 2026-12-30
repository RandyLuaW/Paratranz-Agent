"""Shared approval and local queue tests without Web dependencies."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import typer
from typer.testing import CliRunner

from paratranz_agent.cli_blocked import blocked_app
from paratranz_agent.client import BatchWrite, ParaTranzClient, ParaTranzError
from paratranz_agent.fake import FakeParaTranz
from paratranz_agent.pipelines.blocked_ops import approve_blocked, discard_blocked, edit_blocked, list_blocked
from paratranz_agent.store import Store


@pytest.fixture
def queue(tmp_path):
    fake = FakeParaTranz()
    with fake.client() as client, Store(tmp_path / "agent.db") as store:
        yield client, store, fake


def _entry(store, client, sid=1003, *, translation="早上好，农夫。", project=None, **overrides):
    item = client.get_string(sid)
    data = {
        "project": client.project_id if project is None else project, "string_id": sid,
        "file_id": item.file_id, "key_name": item.key, "original": item.original,
        "translation": translation, "reason": "manual",
    }
    data.update(overrides)
    store.blocked_upsert(**data)
    return next(r["id"] for r in store.blocked_list(project=data["project"])["items"] if r["string_id"] == sid)


def test_approval_preview_then_confirm_updates_queue_tm_ledger_and_progress(queue, monkeypatch):
    client, store, _ = queue
    row_id = _entry(store, client)
    project = client.project_id
    assert list_blocked(store, project=project)["items"][0]["qa_ok"]
    touched = []
    monkeypatch.setattr(client, "sync_file_progress", lambda fids: touched.extend(fids) or {})
    preview = approve_blocked(store, client, [row_id, row_id], project=project)
    assert preview["ok"] and preview["would_write"] == 1
    assert not touched and client.get_string(1003).stage == 0
    assert store.blocked_get_by_ids([row_id])[0]["status"] == "pending"

    done = approve_blocked(store, client, [row_id], project=project, dry_run=False)
    assert done["ok"] and done["approved_ids"] == [row_id]
    assert done["confirmed_string_ids"] == [1003]
    assert touched == [101] and client.get_string(1003).stage == 1
    assert store.blocked_get_by_ids([row_id])[0]["status"] == "approved"
    assert store.tm_exact(client.get_string(1003).original, project=project) == "早上好，农夫。"
    assert any(r["action"] == "write" for r in store.ledger_for_item(1003, project=project))
    retry = approve_blocked(store, client, [row_id], project=project, force=True, dry_run=False)
    assert not retry["ok"] and retry["conflicts"][0]["reason"] == "not_pending"


@pytest.mark.parametrize(("sid", "overrides", "reason"), [
    (1000, {}, "translation_or_stage_changed"),
    (1003, {"original": "A different source."}, "source_changed"),
    (1003, {"key_name": "x"}, "key_changed"),
    (1003, {"key_name": ""}, "key_changed"),
    (1003, {"file_id": 0}, "file_changed"),
    (1003, {"file_id": 102}, "file_changed"),
    (1003, {"project": 999}, "missing"),
    (1003, {"project": 0}, "missing"),
])
def test_force_never_bypasses_identity_or_existing_translation(queue, monkeypatch, sid, overrides, reason):
    client, store, _ = queue
    row_id = _entry(store, client, sid, **overrides)
    monkeypatch.setattr(client, "batch_edit_strings", lambda *_a, **_kw: pytest.fail("unexpected write"))
    result = approve_blocked(store, client, [row_id], project=client.project_id, force=True, dry_run=False)
    assert not result["ok"] and result["conflicts"][0]["reason"] == reason
    assert store.blocked_get_by_ids([row_id])[0]["status"] == "pending"


def test_changed_stage_or_nonempty_translation_and_deleted_string_are_conflicts(queue):
    client, store, fake = queue
    ids = [_entry(store, client, sid) for sid in (1003, 1004, 1005)]
    by_id = {r["id"]: r for r in fake.state["strings"]}
    by_id[1003]["translation"] = " "
    by_id[1004]["stage"] = 2
    fake.state["strings"].remove(by_id[1005])
    report = approve_blocked(store, client, ids, project=client.project_id)
    assert [r["reason"] for r in report["conflicts"]] == [
        "translation_or_stage_changed", "translation_or_stage_changed", "string_missing",
    ]


def test_key_prefix_only_when_platform_key_exceeds_storage_limit(queue):
    client, store, fake = queue
    item = next(r for r in fake.state["strings"] if r["id"] == 1003)
    key = "键" * 200
    item["key"] = key + "-suffix"
    rid = _entry(store, client)
    assert approve_blocked(store, client, [rid], project=client.project_id)["would_write"] == 1
    item["key"] = key[1:] + "改"
    assert approve_blocked(store, client, [rid], project=client.project_id)["conflicts"][0]["reason"] == "key_changed"


def test_writeback_checks_full_key_when_queue_key_is_truncated(queue, monkeypatch):
    client, store, fake = queue
    project = client.project_id
    item = next(r for r in fake.state["strings"] if r["id"] == 1003)
    prefix = "键" * 200
    item["key"] = prefix + "-before"
    rid = _entry(store, client)
    assert store.blocked_get_by_ids([rid])[0]["key_name"] == prefix
    write = client.batch_edit_strings

    def change_key(payload, *, idempotent):
        response = write(payload, idempotent=idempotent)
        item["key"] = prefix + "-after"
        return response

    monkeypatch.setattr(client, "batch_edit_strings", change_key)
    result = approve_blocked(store, client, [rid], project=project, dry_run=False)
    assert client.get_string(1003).stage == 1
    assert not result["ok"] and result["confirmed_string_ids"] == []
    assert result["unconfirmed"] == [{"id": rid, "string_id": 1003, "reason": "write_unconfirmed"}]
    assert store.blocked_get_by_ids([rid])[0]["status"] == "pending"
    assert not store.ledger_for_item(1003, project=project)


def test_qa_force_and_local_edit_discard(queue):
    client, store, fake = queue
    item = next(r for r in fake.state["strings"] if r["id"] == 1003)
    item["original"] = "Niki sees <<his>> car."
    store.term_upsert("Niki", "尼奇", note="人名", project=client.project_id)
    rid = _entry(store, client, translation="尼基看见车。")
    listing = list_blocked(store, project=client.project_id)["items"][0]
    assert not listing["qa_ok"] and listing["qa_issues"]
    assert "is_link_false_positive" in listing and "is_guard_natural_omission" in listing
    blocked = approve_blocked(store, client, [rid], project=client.project_id)
    assert not blocked["ok"] and blocked["skipped_qa"][0]["id"] == rid
    assert approve_blocked(store, client, [rid], project=client.project_id, force=True)["would_write"] == 1
    preview = edit_blocked(store, rid, "尼奇看见<<his>>车。", project=client.project_id, dry_run=True)
    assert preview["item"]["qa_ok"] and store.blocked_get_by_ids([rid])[0]["translation"] == "尼基看见车。"
    assert edit_blocked(store, rid, "尼奇看见<<his>>车。", project=client.project_id)["item"]["qa_ok"]
    assert discard_blocked(store, [rid], project=client.project_id)["would_discard"] == 1
    assert discard_blocked(store, [rid], project=client.project_id, dry_run=False)["discarded"] == 1
    assert not edit_blocked(store, rid, "另一版", project=client.project_id)["ok"]
    assert client.get_string(1003).stage == 0


def test_mutation_during_preread_is_not_written(queue, monkeypatch):
    client, store, _ = queue
    rid = _entry(store, client)
    read = client.get_string

    def concurrent_edit(sid):
        with Store(store.path) as other:
            other.blocked_update_translation(rid, "来自另一个进程。")
        return read(sid)

    monkeypatch.setattr(client, "get_string", concurrent_edit)
    monkeypatch.setattr(client, "batch_edit_strings", lambda *_a, **_kw: pytest.fail("unexpected write"))
    result = approve_blocked(store, client, [rid], project=client.project_id, dry_run=False)
    assert not result["ok"] and result["conflicts"][0]["reason"] == "queue_changed"


def test_concurrent_discard_after_send_does_not_lose_confirmed_platform_outcome(queue, monkeypatch):
    client, store, _ = queue
    rid = _entry(store, client)
    write = client.batch_edit_strings

    def changed(payload, *, idempotent):
        result = write(payload, idempotent=idempotent)
        with Store(store.path) as other:
            discard_blocked(other, [rid], project=client.project_id, dry_run=False)
        return result

    monkeypatch.setattr(client, "batch_edit_strings", changed)
    result = approve_blocked(store, client, [rid], project=client.project_id, dry_run=False)
    assert not result["ok"] and result["approved"] == 0 and result["confirmed_string_ids"] == [1003]
    assert result["conflicts"][0]["reason"] == "queue_changed_after_write"
    assert store.blocked_get_by_ids([rid])[0]["status"] == "discarded"


def test_valid_row_can_write_when_conflicting_rows_are_left_unmodified(queue):
    client, store, _ = queue
    live = _entry(store, client)
    conflict = _entry(store, client, 1000)
    result = approve_blocked(store, client, [conflict, live], project=client.project_id,
                             stage=2, dry_run=False)
    assert not result["ok"] and result["approved_ids"] == [live] and result["confirmed_string_ids"] == [1003]
    assert result["conflicts"][0]["id"] == conflict
    assert client.get_string(1000).stage == 1 and client.get_string(1003).stage == 2
    assert store.tm_exact(client.get_string(1003).original, project=client.project_id) is None


@pytest.mark.parametrize("ack", ["reported", "ids", "timeout"])
def test_writeback_verifies_each_target_even_with_full_ack_or_lost_response(queue, monkeypatch, ack):
    client, store, _ = queue
    r1, r2 = (_entry(store, client, sid) for sid in (1003, 1004))
    write = client.batch_edit_strings
    touched = []

    def partial(payload, *, idempotent):
        assert not idempotent
        write(payload[:1], idempotent=idempotent)
        if ack == "timeout":
            raise ParaTranzError(0, "response lost", "/strings")
        return BatchWrite([1003, 1004] if ack == "ids" else [], reported=2)

    monkeypatch.setattr(client, "batch_edit_strings", partial)
    monkeypatch.setattr(client, "sync_file_progress", lambda ids: touched.extend(ids) or {})
    result = approve_blocked(store, client, [r1, r2], project=client.project_id, dry_run=False)
    assert not result["ok"] and result["approved_ids"] == [r1] and result["confirmed_string_ids"] == [1003]
    assert result["unconfirmed"] == [{"id": r2, "string_id": 1004, "reason": "write_unconfirmed"}]
    assert {r["status"] for r in store.blocked_get_by_ids([r1, r2])} == {"approved", "pending"}
    assert touched == [101] and not store.ledger_for_item(1004, project=client.project_id)


def test_incomplete_identity_rejected_without_platform_write(queue, monkeypatch):
    client, store, _ = queue
    rid = _entry(store, client)
    item = client.get_string(1003)
    missing_stage = type(item).model_validate(item.model_dump(exclude={"stage"}))
    monkeypatch.setattr(client, "get_string", lambda sid: missing_stage)
    result = approve_blocked(store, client, [rid], project=client.project_id, force=True)
    assert result["conflicts"][0]["reason"] == "incomplete_platform_row"


def _cli_config(tmp: Path, project_id=6896) -> Path:
    cfg = tmp / "agent.yaml"
    cfg.write_text(f"project:\n  id: {project_id}\nstate_dir: {(tmp / 'state').as_posix()}\n", encoding="utf-8")
    return cfg


def _invoke(cfg, *args, mock=True):
    app = typer.Typer()
    app.add_typer(blocked_app, name="blocked")
    result = CliRunner().invoke(app, ["blocked", *args, "--config", str(cfg), "--json"] + (["--mock"] if mock else []))
    return result.exit_code, json.loads(result.stdout)


def test_cli_preview_write_then_discard_and_exit_status(tmp_path, monkeypatch):
    monkeypatch.delenv("PTZ_STATE_DIR", raising=False)
    cfg = _cli_config(tmp_path)
    path = tmp_path / "state" / "agent.db"
    assert _invoke(cfg, "list")[1]["database_exists"] is False and not path.exists()
    assert _invoke(cfg, "approve", "1")[0] == 1 and not path.exists()
    with FakeParaTranz().client() as client, Store(path) as store:
        row = _entry(store, client)
        discard = _entry(store, client, 1004)
    assert _invoke(cfg, "edit", str(row), "--translation", "农夫你好。")[1]["dry_run"]
    assert _invoke(cfg, "edit", str(row), "--translation", "农夫你好。", "--yes")[1]["item"]["translation"] == "农夫你好。"
    assert _invoke(cfg, "approve", str(row))[1]["would_write"] == 1
    assert _invoke(cfg, "approve", str(row), "--yes")[1]["approved"] == 1
    assert _invoke(cfg, "approve", str(row), "--yes")[0] == 1
    assert _invoke(cfg, "discard", str(discard))[1]["would_discard"] == 1
    assert _invoke(cfg, "discard", str(discard), "--yes")[1]["discarded"] == 1
    assert _invoke(cfg, "approve", str(row), "--stage", "7")[0] == 2


def test_cli_platform_error_is_redacted(tmp_path, monkeypatch):
    monkeypatch.delenv("PTZ_STATE_DIR", raising=False)
    monkeypatch.setenv("PTZ_API_TOKEN", "fake-credential-to-redact")
    cfg = _cli_config(tmp_path)
    with FakeParaTranz().client() as fake_client, Store(tmp_path / "state" / "agent.db") as store:
        row = _entry(store, fake_client)

    def failed(self: ParaTranzClient, sid):
        request = httpx.Request("GET", "https://example.invalid")
        raise httpx.ReadError("fake-credential-to-redact", request=request)

    monkeypatch.setattr(ParaTranzClient, "get_string", failed)
    status, data = _invoke(cfg, "approve", str(row), mock=False)
    assert status == 1 and not data["ok"] and "fake-credential-to-redact" not in data["error"]


def test_mounted_ptz_blocked_and_review_subcommand(tmp_path, monkeypatch):
    from paratranz_agent.cli import app as root_app
    from paratranz_agent.pipelines.blocked_review import BlockedReviewPipeline, BlockedReviewStats

    monkeypatch.delenv("PTZ_STATE_DIR", raising=False)
    cfg = _cli_config(tmp_path)
    db_path = tmp_path / "state" / "agent.db"

    # 无库时 ptz blocked review 不创建 agent.db 并返回空统计
    r0 = CliRunner().invoke(root_app, ["blocked", "review", "--config", str(cfg), "--mock", "--json"])
    assert r0.exit_code == 0, r0.output
    d0 = json.loads(r0.output)
    assert d0["ok"] is True and d0["database_exists"] is False and d0["fetched"] == 0
    assert not db_path.exists()

    # 有库时挂载的 ptz blocked list & review 正常执行并遵守失败退出码
    with FakeParaTranz().client() as client, Store(db_path) as store:
        _entry(store, client, 1003)

    r_list = CliRunner().invoke(root_app, ["blocked", "list", "--config", str(cfg), "--mock", "--json"])
    assert r_list.exit_code == 0, r_list.output
    assert json.loads(r_list.output)["items"][0]["qa_ok"] is True

    monkeypatch.setattr(
        BlockedReviewPipeline,
        "run",
        lambda self, **kw: BlockedReviewStats(fetched=1, approved=1, would_write=1, dry_run=True),
    )
    r_ok = CliRunner().invoke(root_app, ["blocked", "review", "--config", str(cfg), "--mock", "--json"])
    assert r_ok.exit_code == 0, r_ok.output
    assert json.loads(r_ok.output)["ok"] is True

    monkeypatch.setattr(
        BlockedReviewPipeline,
        "run",
        lambda self, **kw: BlockedReviewStats(fetched=1, failed=1, errors=["boom"], dry_run=True),
    )
    r_err = CliRunner().invoke(root_app, ["blocked", "review", "--config", str(cfg), "--mock", "--json"])
    assert r_err.exit_code == 1, r_err.output
    assert json.loads(r_err.output)["ok"] is False


def test_cli_blocked_review_strict_commit_blocks_overwrite_and_unconfirmed_write(tmp_path, monkeypatch):
    """审计回归：ptz blocked review --yes 走真实 BlockedReviewPipeline 时，不得覆写已译词条且不得靠 reported 推定写入。"""
    from paratranz_agent.cli import app as root_app
    from paratranz_agent.cli_context import Ctx

    monkeypatch.delenv("PTZ_STATE_DIR", raising=False)
    cfg = _cli_config(tmp_path)
    db_path = tmp_path / "state" / "agent.db"

    fake = FakeParaTranz()
    with fake.client() as seed_client, Store(db_path) as store:
        # 1000 为已译词条（stage=1，含 \N[1] 占位符），候选译文须保留占位符以通过安全护栏并命中 _commit_writes 写前校验
        translated_row = _entry(store, seed_client, 1000, translation="你好，\\N[1]！欢迎来到农场（改）。")
        blank_row = _entry(store, seed_client, 1003, translation="早上好，农夫。")
    orig_1000_tr = next(r["translation"] for r in fake.state["strings"] if r["id"] == 1000)

    class _ApproveAllLLM:
        json_warnings: list[str] = []

        def chat(self, messages, **_kwargs):
            # 从 user prompt 抽取全部待复核行 ID 并统一判 approve
            import re

            ids = [int(m) for m in re.findall(r'"id":\s*(\d+)', messages[-1]["content"])]
            return json.dumps({
                "items": [{"id": rid, "decision": "approve", "note": "ok"} for rid in ids]
            }, ensure_ascii=False)

    monkeypatch.setattr(Ctx, "llm", property(lambda self: _ApproveAllLLM()))

    # 1) 对已译词条 1000：blocked review --yes 必须拒写，不能调 batch_edit_strings，退出码 1
    calls = []
    client_1 = fake.client()
    monkeypatch.setattr(client_1, "batch_edit_strings", lambda *a, **kw: calls.append(a) or pytest.fail("must not overwrite"))
    monkeypatch.setattr(Ctx, "client", property(lambda self: client_1))
    r1 = CliRunner().invoke(
        root_app,
        ["blocked", "review", "--id", str(translated_row), "--yes", "--config", str(cfg), "--mock", "--json"],
    )
    assert r1.exit_code == 1, r1.output
    d1 = json.loads(r1.output)
    assert d1["ok"] is False and d1["written"] == 0 and d1["failed"] == 1
    assert not calls
    assert next(r["translation"] for r in fake.state["strings"] if r["id"] == 1000) == orig_1000_tr
    with Store(db_path) as store:
        assert store.blocked_get_by_ids([translated_row])[0]["status"] == "pending"

    # 2) 对空白词条 1003：batch_edit_strings 仅返回 reported=1 但平台未落库 -> 回读未确认，不得标 approved/写账本
    client_2 = fake.client()
    monkeypatch.setattr(client_2, "batch_edit_strings", lambda payload, **_kw: BatchWrite([], reported=len(payload)))
    monkeypatch.setattr(Ctx, "client", property(lambda self: client_2))
    r2 = CliRunner().invoke(
        root_app,
        ["blocked", "review", "--id", str(blank_row), "--yes", "--config", str(cfg), "--mock", "--json"],
    )
    assert r2.exit_code == 1, r2.output
    d2 = json.loads(r2.output)
    assert d2["ok"] is False and d2["written"] == 0 and d2["failed"] == 1
    with Store(db_path) as store:
        assert store.blocked_get_by_ids([blank_row])[0]["status"] == "pending"
        assert not store.ledger_for_item(1003, project=6896)

    # 3) 对空白词条 1003：真实写入成功并通过写后回读确认 -> ok=True, written=1, 状态转 approved
    client_3 = fake.client()
    monkeypatch.setattr(Ctx, "client", property(lambda self: client_3))
    r3 = CliRunner().invoke(
        root_app,
        ["blocked", "review", "--id", str(blank_row), "--yes", "--config", str(cfg), "--mock", "--json"],
    )
    assert r3.exit_code == 0, r3.output
    d3 = json.loads(r3.output)
    assert d3["ok"] is True and d3["written"] == 1 and d3["failed"] == 0
    assert client_3.get_string(1003).stage == 1
    with Store(db_path) as store:
        assert store.blocked_get_by_ids([blank_row])[0]["status"] == "approved"
        assert any(r["action"] == "write" for r in store.ledger_for_item(1003, project=6896))


def test_cli_blocked_review_concurrent_discard_during_preread_and_after_write(tmp_path, monkeypatch):
    """并发审计回归：两独立 SQLite 连接复现写前预读期间丢弃与写后回读前丢弃，不得误写平台或覆写 discarded。"""
    import re

    from paratranz_agent.cli import app as root_app
    from paratranz_agent.cli_context import Ctx

    monkeypatch.delenv("PTZ_STATE_DIR", raising=False)
    cfg = _cli_config(tmp_path)
    db_path = tmp_path / "state" / "agent.db"

    fake = FakeParaTranz()
    with fake.client() as seed_client, Store(db_path) as store:
        row_preread = _entry(store, seed_client, 1003, translation="早上好，农夫。")
        row_after = _entry(store, seed_client, 1004, translation="这里的河水很深。")

    class _ApproveAllLLM:
        json_warnings: list[str] = []

        def chat(self, messages, **_kwargs):
            ids = [int(m) for m in re.findall(r'"id":\s*(\d+)', messages[-1]["content"])]
            return json.dumps({
                "items": [{"id": rid, "decision": "approve", "note": "ok"} for rid in ids]
            }, ensure_ascii=False)

    monkeypatch.setattr(Ctx, "llm", property(lambda self: _ApproveAllLLM()))

    # 1) 平台预读期间，独立 SQLite 连接丢弃该记录 -> 绝不能发出平台写入，退出码 1，ok=False，保留 discarded
    client_1 = fake.client()
    orig_get_1 = client_1.get_string

    def discard_during_preread(sid):
        if sid == 1003:
            with Store(db_path) as other:
                discard_blocked(other, [row_preread], project=6896, dry_run=False)
        return orig_get_1(sid)

    monkeypatch.setattr(client_1, "get_string", discard_during_preread)
    monkeypatch.setattr(client_1, "batch_edit_strings", lambda *a, **kw: pytest.fail("must not write after discard"))
    monkeypatch.setattr(Ctx, "client", property(lambda self: client_1))
    r1 = CliRunner().invoke(
        root_app,
        ["blocked", "review", "--id", str(row_preread), "--yes", "--config", str(cfg), "--mock", "--json"],
    )
    assert r1.exit_code == 1, r1.output
    d1 = json.loads(r1.output)
    assert d1["ok"] is False and d1["written"] == 0 and d1["failed"] == 1
    assert d1["conflicts"] == [{"id": row_preread, "string_id": 1003, "reason": "queue_changed"}]
    assert orig_get_1(1003).stage == 0 and orig_get_1(1003).translation == ""
    with Store(db_path) as store:
        assert store.blocked_get_by_ids([row_preread])[0]["status"] == "discarded"

    # 2) 平台写入后、回读确认前，独立 SQLite 连接丢弃该记录 -> 保留 discarded，报告冲突且 ok=False，退出码 1
    client_2 = fake.client()
    orig_write_2 = client_2.batch_edit_strings

    def discard_after_write(payload, **kw):
        resp = orig_write_2(payload, **kw)
        with Store(db_path) as other:
            discard_blocked(other, [row_after], project=6896, dry_run=False)
        return resp

    monkeypatch.setattr(client_2, "batch_edit_strings", discard_after_write)
    monkeypatch.setattr(Ctx, "client", property(lambda self: client_2))
    r2 = CliRunner().invoke(
        root_app,
        ["blocked", "review", "--id", str(row_after), "--yes", "--config", str(cfg), "--mock", "--json"],
    )
    assert r2.exit_code == 1, r2.output
    d2 = json.loads(r2.output)
    assert d2["ok"] is False and d2["written"] == 1 and d2["failed"] == 1
    assert d2["conflicts"] == [{"id": row_after, "string_id": 1004, "reason": "queue_changed_after_write"}]
    assert client_2.get_string(1004).stage == 1
    with Store(db_path) as store:
        assert store.blocked_get_by_ids([row_after])[0]["status"] == "discarded"
        assert any(r["action"] == "write" for r in store.ledger_for_item(1004, project=6896))


def test_cli_blocked_review_manual_decision_reports_concurrent_discard_conflict(tmp_path, monkeypatch):
    """补充回归：模型判为 manual 时，若记录已被其他连接并发丢弃，须保留 discarded 并上报 queue_changed 冲突。"""
    import re

    from paratranz_agent.cli import app as root_app
    from paratranz_agent.cli_context import Ctx

    monkeypatch.delenv("PTZ_STATE_DIR", raising=False)
    cfg = _cli_config(tmp_path)
    db_path = tmp_path / "state" / "agent.db"

    fake = FakeParaTranz()
    with fake.client() as seed_client, Store(db_path) as store:
        row_manual = _entry(store, seed_client, 1005, translation="你想买种子吗？")

    class _ManualWithConcurrentDiscardLLM:
        json_warnings: list[str] = []

        def chat(self, messages, **_kwargs):
            ids = [int(m) for m in re.findall(r'"id":\s*(\d+)', messages[-1]["content"])]
            with Store(db_path) as other:
                discard_blocked(other, [row_manual], project=6896, dry_run=False)
            return json.dumps({
                "items": [{"id": rid, "decision": "manual", "note": "需人工核对"} for rid in ids]
            }, ensure_ascii=False)

    client_m = fake.client()
    monkeypatch.setattr(Ctx, "llm", property(lambda self: _ManualWithConcurrentDiscardLLM()))
    monkeypatch.setattr(Ctx, "client", property(lambda self: client_m))
    res = CliRunner().invoke(
        root_app,
        ["blocked", "review", "--id", str(row_manual), "--yes", "--config", str(cfg), "--mock", "--json"],
    )
    assert res.exit_code == 1, res.output
    data = json.loads(res.output)
    assert data["ok"] is False and data["manual"] == 1 and data["failed"] == 1 and data["written"] == 0
    assert data["conflicts"] == [{"id": row_manual, "string_id": 1005, "reason": "queue_changed"}]
    with Store(db_path) as store:
        assert store.blocked_get_by_ids([row_manual])[0]["status"] == "discarded"




