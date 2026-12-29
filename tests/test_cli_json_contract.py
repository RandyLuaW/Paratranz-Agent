"""旧 CLI 命令 `--json` 契约（ok / 退出码 / 异常兜底 / 脱敏）与 `ptz extractions` 回归。"""
from __future__ import annotations

import builtins
import json
import sqlite3

import pytest
import typer
from typer.testing import CliRunner

from paratranz_agent.cli import app
from paratranz_agent.client import ParaTranzClient, ParaTranzError
from paratranz_agent.models import ProjectInfo
from paratranz_agent.pipelines.glossary import GlossaryPipeline
from paratranz_agent.pipelines.plan import PlanPipeline
from paratranz_agent.pipelines.review import ReviewPipeline, ReviewStats
from paratranz_agent.pipelines.styleguide import StyleGuidePipeline

runner = CliRunner()
SECRET = "ptz_secret_token_1234567890"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("PTZ_STATE_DIR", "PTZ_API_TOKEN", "PARATRANZ_TOKEN", "OPENAI_API_KEY",
                 "PTZ_LLM_API_KEY", "PTZ_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "agent.yaml"
    path.write_text(
        "project:\n  id: 6896\n  name: Demo\n"
        "api:\n  base_url: http://127.0.0.1:9/api\n"
        "glossary:\n  llm_propose: false\n"
        f"state_dir: {(tmp_path / 'state').as_posix()}\n",
        encoding="utf-8",
    )
    return path


def cli(*args, code=0):
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == code, (result.stdout, result.stderr, result.exception)
    return json.loads(result.stdout)


# --------------------------------------------------------------- ptz extractions
def test_extractions_lists_records_and_validates_limit(cfg, tmp_path):
    state = tmp_path / "state" / "extractions"
    for jid, entries in (("20260101-000001", 2), ("20260102-000002", 5)):
        job = state / jid
        job.mkdir(parents=True)
        (job / "meta.json").write_text(
            json.dumps({"job_id": jid, "extractor_id": "generic-json", "status": "done",
                        "entries": entries}),
            encoding="utf-8",
        )
    (state / "broken").mkdir()  # 无 meta.json 的目录应跳过

    data = cli("extractions", "--config", str(cfg))
    assert data["ok"] is True
    assert [row["job_id"] for row in data["extractions"]] == ["20260102-000002", "20260101-000001"]
    assert {"job_id", "extractor_id", "status", "entries", "storage_bytes"} <= set(data["extractions"][0])

    limited = cli("extractions", "--config", str(cfg), "--limit", "1")
    assert [row["job_id"] for row in limited["extractions"]] == ["20260102-000002"]

    for bad in ("0", "501"):
        result = runner.invoke(app, ["extractions", "--config", str(cfg), "--limit", bad, "--json"])
        assert result.exit_code == 2, (result.stdout, result.stderr)

    missing = cli("extractions", "--config", "missing.yaml", code=2)
    assert missing["ok"] is False and "配置" in missing["error"]


def test_extractions_empty_state_is_ok(cfg):
    data = cli("extractions", "--config", str(cfg))
    assert data == {"ok": True, "extractions": []}


def test_writeback_help_points_to_extractions():
    result = runner.invoke(app, ["writeback", "--help"])
    assert result.exit_code == 0
    text = " ".join(result.output.split())
    assert "ptz extractions" in text
    assert "ptz status" not in text


# ------------------------------------------------------- 成功 JSON 补 ok 字段
def test_legacy_success_json_includes_ok(cfg):
    status = cli("status", "--config", str(cfg), "--mock")
    assert status["ok"] is True
    assert {"project", "files", "total", "progress", "stages", "tasks", "terms",
            "local_tm", "ledger"} <= set(status)

    plan = cli("plan", "--config", str(cfg), "--mock")
    assert plan["ok"] is True and {"planned", "created", "dry_run"} <= set(plan)

    glossary = cli("glossary", "--config", str(cfg), "--mock")
    assert glossary["ok"] is True and {"candidates", "dry_run", "submitted"} <= set(glossary)

    style = cli("styleguide", "--config", str(cfg), "--mock", "--no-llm")
    assert style["ok"] is True and {"dry_run", "action", "characters"} <= set(style)

    tm = cli("sync-tm", "--config", str(cfg), "--mock", "--dry-run")
    assert tm["ok"] is True and {"fetched", "would_store", "stored", "tm_total", "dry_run"} <= set(tm)


def test_review_ok_flag_follows_stats_errors(cfg, monkeypatch):
    good_stats = ReviewStats(fetched=3, passed=2, disputed=1, dry_run=True)
    monkeypatch.setattr(ReviewPipeline, "run", lambda self, **kwargs: good_stats)
    good = cli("review", "--config", str(cfg), "--mock")
    assert good["ok"] is True and good["qa_blocked"] == 0 and good["passed"] == 2

    for bad_stats in (
        ReviewStats(fetched=3, failed_batches=1, errors=["llm batch failed"], dry_run=True),
        ReviewStats(fetched=3, failed_batches=0, errors=["single error"], dry_run=True),
    ):
        monkeypatch.setattr(ReviewPipeline, "run", lambda self, _s=bad_stats, **kwargs: _s)
        bad = cli("review", "--config", str(cfg), "--mock", code=1)
        assert bad["ok"] is False and bad["qa_blocked"] == 0


def test_self_patch_list_diff_include_ok(tmp_path, monkeypatch):
    from paratranz_agent.server.hub import self_patch as sp

    snap = {"pkg_root": "pkg", "restart_required": False, "restart_files": [],
            "active_count": 0, "patches": []}
    monkeypatch.setattr(sp.SelfPatchManager, "status_snapshot", lambda self: snap)
    monkeypatch.setattr(sp.SelfPatchManager, "get_patch_diff", lambda self, patch_id: "+line\n")

    state = str(tmp_path / "sp")
    listed = cli("self-patch", "list", "--state-dir", state)
    assert listed["ok"] is True and listed["active_count"] == 0

    diff = cli("self-patch", "diff", "p1", "--state-dir", state)
    assert diff["ok"] is True and diff["patch_id"] == "p1" and diff["diff"] == "+line\n"


def test_self_patch_errors_are_json_exit2_and_redacted(tmp_path, monkeypatch):
    from paratranz_agent.server.hub import self_patch as sp

    state = str(tmp_path / "sp")
    missing = cli("self-patch", "diff", "--state-dir", state, code=2)
    assert missing["ok"] is False and "patch_id" in missing["error"]

    unknown = cli("self-patch", "bogus", "--state-dir", state, code=2)
    assert unknown["ok"] is False and "未知操作" in unknown["error"]

    def broken(self):
        raise RuntimeError("upstream Bearer abcdefghijklmnop failed")

    monkeypatch.setattr(sp.SelfPatchManager, "status_snapshot", broken)
    failed = cli("self-patch", "list", "--state-dir", state, code=1)
    assert failed["ok"] is False
    assert "abcdefghijklmnop" not in failed["error"] and "REDACTED" in failed["error"]

    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name.endswith("server.hub.self_patch"):
            raise ModuleNotFoundError("No module named 'fastapi'", name="fastapi")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    no_web = cli("self-patch", "list", "--state-dir", state, code=2)
    assert no_web["ok"] is False and "Web" in no_web["error"]


# ------------------------------------------------- 异常兜底、脱敏与退出码统一
def test_status_and_project_version_errors_are_json_and_redacted(cfg, monkeypatch):
    monkeypatch.setenv("PTZ_API_TOKEN", SECRET)

    def fail(self):
        raise ParaTranzError(500, f"upstream failed {SECRET}", "/projects/6896")

    monkeypatch.setattr(ParaTranzClient, "get_project", fail)
    for args in (("status", "--config", str(cfg)), ("project-version", "--config", str(cfg))):
        result = runner.invoke(app, [*args, "--json"])
        assert result.exit_code == 1, (result.stdout, result.stderr, result.exception)
        assert SECRET not in result.stdout and SECRET not in result.stderr
        payload = json.loads(result.stdout)
        assert payload["ok"] is False and "upstream failed" in payload["error"]
        assert "****" in payload["error"]


def test_pipeline_errors_are_json_and_redacted(cfg, monkeypatch):
    monkeypatch.setenv("PTZ_API_TOKEN", SECRET)

    def boom(*args, **kwargs):
        raise RuntimeError(f"pipeline exploded {SECRET}")

    for pipeline, attr, args in (
        (PlanPipeline, "build_plan", ("plan", "--config", str(cfg), "--mock")),
        (ReviewPipeline, "run", ("review", "--config", str(cfg), "--mock")),
        (GlossaryPipeline, "build", ("glossary", "--config", str(cfg), "--mock")),
        (StyleGuidePipeline, "build", ("styleguide", "--config", str(cfg), "--mock", "--no-llm")),
    ):
        monkeypatch.setattr(pipeline, attr, boom)
        result = runner.invoke(app, [*args, "--json"])
        assert result.exit_code == 1, (args, result.stdout, result.stderr, result.exception)
        assert SECRET not in result.stdout and SECRET not in result.stderr
        payload = json.loads(result.stdout)
        assert payload["ok"] is False and "pipeline exploded" in payload["error"]


def test_sync_tm_error_is_json_on_stdout_and_stderr_on_plain(cfg, monkeypatch):
    monkeypatch.setenv("PTZ_API_TOKEN", SECRET)
    from paratranz_agent.pipelines import tm_sync

    def boom(*args, **kwargs):
        raise RuntimeError(f"tm sync exploded {SECRET}")

    monkeypatch.setattr(tm_sync, "sync_tm_from_platform", boom)
    result = runner.invoke(app, ["sync-tm", "--config", str(cfg), "--mock", "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr, result.exception)
    payload = json.loads(result.stdout)
    assert payload == {"ok": False, "error": payload["error"]}
    assert "tm sync exploded" in payload["error"] and SECRET not in result.stdout

    plain = runner.invoke(app, ["sync-tm", "--config", str(cfg), "--mock"])
    assert plain.exit_code == 1
    assert "同步 TM 失败" in plain.stderr and "同步 TM 失败" not in plain.stdout


def test_sync_tm_value_error_exits_2(cfg):
    data = cli("sync-tm", "--config", str(cfg), "--mock", "--min-stage", "7", code=2)
    assert data["ok"] is False and "min_stage" in data["error"]


def test_plan_value_error_exits_2(cfg, monkeypatch):
    def bad(*args, **kwargs):
        raise ValueError("bad plan input")

    monkeypatch.setattr(PlanPipeline, "build_plan", bad)
    data = cli("plan", "--config", str(cfg), "--mock", code=2)
    assert data["ok"] is False and "bad plan input" in data["error"]


def test_doctor_members_error_is_redacted(cfg, monkeypatch):
    monkeypatch.setenv("PTZ_API_TOKEN", SECRET)
    monkeypatch.setattr(
        ParaTranzClient, "get_project",
        lambda self: ProjectInfo(id=6896, name="Demo", source="en", dest="zh-CN", extra={"task": True}),
    )

    def fail_members(self):
        raise RuntimeError(f"members forbidden token={SECRET}")

    monkeypatch.setattr(ParaTranzClient, "list_members", fail_members)
    result = runner.invoke(app, ["doctor", "--config", str(cfg), "--json"])
    assert result.exit_code == 1, (result.stdout, result.stderr, result.exception)
    assert SECRET not in result.stdout and SECRET not in result.stderr
    payload = json.loads(result.stdout)
    members = next(c for c in payload["checks"] if c["name"] == "members")
    assert members["ok"] is False and "****" in members["detail"]


def test_writeback_and_run_handle_sqlite_errors(cfg, monkeypatch):
    monkeypatch.setenv("PTZ_API_TOKEN", SECRET)
    from paratranz_agent import writeback as wb

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError(f"database locked token={SECRET}")

    monkeypatch.setattr(wb, "run_writeback", locked)
    wb_data = cli("writeback", "jid", "--config", str(cfg), "--mock", code=2)
    assert wb_data["ok"] is False and wb_data["extraction_id"] == "jid"
    assert SECRET not in wb_data["error"] and "****" in wb_data["error"]

    monkeypatch.setattr(PlanPipeline, "build_plan", locked)
    run_data = cli("run", "--config", str(cfg), "--mock", "--skip", "translate,review,glossary,styleguide", code=1)
    assert run_data["ok"] is False and "database locked" in run_data["error"]
    assert SECRET not in run_data["error"]


def test_typer_exit_is_not_swallowed(cfg, monkeypatch):
    def stop(*args, **kwargs):
        raise typer.Exit(3)

    monkeypatch.setattr(PlanPipeline, "build_plan", stop)
    plan = runner.invoke(app, ["plan", "--config", str(cfg), "--mock", "--json"])
    assert plan.exit_code == 3 and plan.stdout == ""

    run = runner.invoke(app, ["run", "--config", str(cfg), "--mock", "--json",
                              "--skip", "translate,review,glossary,styleguide"])
    assert run.exit_code == 3 and run.stdout == ""


def test_sync_extraction_dry_run_failure_exits_1(cfg, monkeypatch):
    from paratranz_agent.server import extraction

    def fake_sync(*args, **kwargs):
        return {"ok": False, "failed_files": 1, "failed_count": 1, "totals": {"files_create": 0}}

    monkeypatch.setattr(extraction, "execute_version_sync", fake_sync)
    data = cli("sync-extraction", "jid", "--config", str(cfg), "--mock", code=1)
    assert data["ok"] is False and data["failed_count"] == 1