"""Integration contracts for the mounted headless CLI, using local fixtures only."""
from __future__ import annotations

import json
import re
from functools import partial
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from paratranz_agent import cli_context
from paratranz_agent.cli import app
from paratranz_agent.client import ParaTranzClient
from paratranz_agent.fake import FakeParaTranz
from paratranz_agent.server import writeback_store
from paratranz_agent.store import Store

PROJECT = 6896  # Built-in mock fixture
SECRET = "fixture-credential-do-not-echo"
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "state"
    monkeypatch.setenv("PTZ_STATE_DIR", str(state))
    monkeypatch.setenv("PTZ_PROJECT_ID", str(PROJECT))
    monkeypatch.setenv("PTZ_API_TOKEN", SECRET)
    config = tmp_path / "agent.yaml"
    config.write_text(json.dumps({
        "api": {"base_url": "https://fixture.invalid/api"},
        "project": {"id": PROJECT},
        "state_dir": str(state),
    }), encoding="utf-8")

    def deny_network(*args, **kwargs):
        pytest.fail("A CLI contract test attempted to use the network")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny_network)
    return config, state


def _run(*args, config=None):
    options = ["--config", str(config)] if config is not None else []
    return CliRunner().invoke(app, [*args, *options, "--json"])


def _result(*args, code=0, config=None):
    result = _run(*args, config=config)
    assert SECRET not in result.output
    assert result.exit_code == code, (result.output, result.exception)
    assert not result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is (code == 0)
    return payload


@pytest.mark.parametrize("args", [
    ("lookup-strings", "--mock"),
    ("lookup-strings", "--mock", "--id", "0"),
    ("strings", "--mock", "--local-hours", "1"),
    ("strings", "--mock", "--local-only", "--stage", "999"),
    ("blocked", "list", "--kind", "unknown"),
    ("blocked", "approve", "1", "--stage", "0", "--mock"),
    ("extraction-show", "../outside"),
    ("extractions-clean", "--id", "fixture", "--failed-only", "--yes"),
    ("writeback-clean", "--orphans", "--scope", "unknown", "--yes"),
    ("writeback-clean", "--id", "fixture", "--orphans", "--yes"),
])
def test_input_errors_have_json_and_do_not_create_state(workspace, args):
    config, state = workspace
    assert _result(*args, config=config, code=2)["error"]
    assert not state.exists()


@pytest.mark.parametrize("hours", ["0", "8761"])
def test_typer_rejects_local_hours_outside_range(workspace, hours):
    config, state = workspace
    result = _run("strings", "--local-only", "--local-hours", hours, "--mock", config=config)
    assert result.exit_code == 2
    plain_stderr = _ANSI_RE.sub("", result.stderr)
    assert "--local-hours" in plain_stderr
    assert SECRET not in plain_stderr
    assert not result.stdout
    assert not state.exists()


@pytest.mark.parametrize("queries", [
    [{"id": True}],
    [{"id": 1000, SECRET: "unknown field"}],
    [{"id": 1000}] * 501,
])
def test_lookup_input_rejects_invalid_manifest_without_echoing_credentials(workspace, queries):
    config, state = workspace
    manifest = config.with_name("queries.json")
    source = json.dumps({"queries": queries}).encode("utf-8")
    manifest.write_bytes(source)
    assert _result("lookup-strings", "--input", str(manifest), "--mock",
                   config=config, code=2)["error"]
    assert manifest.read_bytes() == source
    assert not state.exists()


def test_unmatched_lookup_and_absent_local_ledger_are_successful_empty_reads(workspace):
    config, state = workspace
    lookup = _result("lookup-strings", "--key", "no-such-fixture", "--mock", config=config)
    assert lookup["not_found"] == lookup["total_queries"] == 1
    assert lookup["matched"] == lookup["ambiguous"] == 0
    for hours in ("1", "8760"):
        local = _result("strings", "--local-only", "--local-hours", hours, "--mock", config=config)
        assert local["local_only"] is True
        assert local["database_exists"] is False
        assert local["items"] == []
    assert not state.exists()


@pytest.mark.parametrize("command", ["lookup-strings", "strings"])
def test_platform_failure_is_not_an_empty_result_and_redacts_diagnostics(
    workspace, monkeypatch, command,
):
    config, state = workspace
    requests = []

    def forbidden(request):
        requests.append(request)
        return httpx.Response(403, json={"message": f"fixture denied {SECRET}"})

    monkeypatch.setattr(cli_context, "ParaTranzClient", partial(
        ParaTranzClient, transport=httpx.MockTransport(forbidden),
    ))
    db = state / "agent.db"
    if command == "strings":
        with Store(db) as store:
            store.ledger_mark("translate", "1000", "write", "ok", project=PROJECT, file_id=101)
        args = ("--local-only", "--file-id", "101")
    else:
        args = ("--key", "m1")
    before = db.read_bytes() if db.is_file() else None
    failure = _result(command, *args, config=config, code=1)
    assert "403" in failure["error"]
    assert "fixture denied" in failure["error"]
    assert "items" not in failure and "not_found" not in failure
    assert requests and all(request.method == "GET" for request in requests)
    if before is None:
        assert not state.exists()
    else:
        # SQLite may create WAL bookkeeping files when opening an existing database read-only.
        assert db.read_bytes() == before


def _snapshot(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in directory.rglob("*") if path.is_file()
    }


def test_blocked_list_redacts_note_and_force_cannot_override_platform_state(workspace, monkeypatch):
    config, state = workspace
    db = state / "agent.db"
    with Store(db) as store:
        store.blocked_upsert(
            project=PROJECT, string_id=1000, file_id=101, key_name="m1",
            original=r"Hello, \N[1]! Welcome to the farm.",
            translation=r"欢迎，\N[1]！", reason="fixture",
        )
        entry = store.blocked_list(project=PROJECT)["items"][0]
        store.blocked_set_review(entry["id"], decision="manual", note=f"review {SECRET}",
                                 project=PROJECT)

    listing = _result("blocked", "list", config=config)
    item, = listing["items"]
    assert item["id"] == entry["id"]
    assert item["qa_ok"] is True and item["qa_issues"] == []
    assert "review" in item["review_note"]

    requests = []
    fake = FakeParaTranz()

    def record(request):
        requests.append(request)
        return fake.handler(request)

    with monkeypatch.context() as patch:
        patch.setenv("PTZ_API_TOKEN", "test-token")
        patch.setattr(cli_context, "ParaTranzClient", partial(
            ParaTranzClient, transport=httpx.MockTransport(record),
        ))
        conflict = _result("blocked", "approve", str(entry["id"]), "--force", "--yes",
                           config=config, code=1)
    assert conflict["approved"] == 0
    assert [(row["id"], row["reason"]) for row in conflict["conflicts"]] == [
        (entry["id"], "translation_or_stage_changed"),
    ]
    assert requests and all(request.method == "GET" for request in requests)
    pending = _result("blocked", "list", config=config)
    assert [row["id"] for row in pending["items"]] == [entry["id"]]


def test_extraction_summary_and_cleanup_previews_preserve_existing_files(workspace):
    config, state = workspace
    job = "fixture-job"
    root = state / "extractions" / job
    root.mkdir(parents=True)
    (root / "meta.json").write_text(json.dumps({"job_id": job, "status": "failed"}), encoding="utf-8")
    writeback_store.save_last(state, job, {
        "errors": [f"remote failure {SECRET}"],
        "details": [{"message": "omit diagnostic details from the summary"}],
    })
    before = _snapshot(state)
    shown = _result("extraction-show", job, config=config)
    report = shown["last_report"]["report"]
    assert report["errors_total"] == report["details_total"] == 1
    assert "remote failure" in report["errors"][0] and "details" not in report
    extractions = _result("extractions-clean", "--failed-only", config=config)
    assert extractions["dry_run"] is True
    assert [row["job_id"] for row in extractions["to_delete"]] == [job]
    assert extractions["writeback_freed_bytes"] > 0
    writeback = _result("writeback-clean", "--id", job, "--scope", "reports", config=config)
    assert writeback["dry_run"] is True and writeback["removed_reports"] == 1
    assert _snapshot(state) == before


def test_settings_default_path_round_trip_and_errors(workspace):
    _, state = workspace
    assert _result("settings", "validate", code=2)["error"]
    assert not state.exists()
    _result("settings", "init", "--project-id", str(PROJECT))
    path = state / "settings.json"
    before = _snapshot(state)
    assert not json.loads(before["settings.json"])["token"]
    assert SECRET.encode() not in before["settings.json"]
    assert _result("settings", "init", code=2)["error"]
    view = _result("settings", "show")
    assert view["settings"]["project_id"] == PROJECT
    validation = _result("settings", "validate")
    assert {row["slot"] for row in validation["routes"]} == {
        "translate", "review", "blocked_review", "glossary", "styleguide",
    }
    assert _snapshot(state) == before

    path.write_text(json.dumps({"project_id": PROJECT, "token": SECRET}), encoding="utf-8")
    assert _result("settings", "show")["settings"]["has_token"] is True
    # A configured secret may also appear in an unknown key. Neither may escape validation output.
    path.write_text(json.dumps({"token": SECRET, SECRET: "unknown"}), encoding="utf-8")
    before = _snapshot(state)
    assert _result("settings", "validate", code=2)["error"]
    assert _snapshot(state) == before


def test_settings_init_unwritable_destination_is_operational_error(workspace):
    config, state = workspace
    assert _result("settings", "init", "--out", str(config / "settings.json"), code=1)["error"]
    assert not state.exists()
