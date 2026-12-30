"""Step C-1 回归测试：提取/回写离线运维命令与 `ptz doctor` 全槽位路由体检。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from paratranz_agent.cli import app
from paratranz_agent.client import ParaTranzClient
from paratranz_agent.models import FileItem, ProjectInfo, Stage, StringItem
from paratranz_agent.pipelines.review import ReviewPipeline, ReviewStats
from paratranz_agent.server import writeback_store
from paratranz_agent.writeback.pipeline import WritebackReport

runner = CliRunner()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("PTZ_STATE_DIR", "PTZ_API_TOKEN", "PARATRANZ_TOKEN", "OPENAI_API_KEY",
                 "PTZ_LLM_API_KEY", "PTZ_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "agent.yaml"
    path.write_text(
        "project:\n  id: 6896\n  name: Demo\n"
        f"state_dir: {(tmp_path / 'state').as_posix()}\n",
        encoding="utf-8",
    )
    return path


def cli(*args, code=0):
    result = runner.invoke(app, [*args, "--json"])
    assert result.exit_code == code, (result.stdout, result.stderr, result.exception)
    return json.loads(result.stdout)


def _seed_extraction(state: Path, jid: str, *, status: str = "done", entries: int = 2) -> Path:
    d = state / "extractions" / jid
    d.mkdir(parents=True, exist_ok=True)
    meta = {
        "job_id": jid,
        "extractor_id": "generic-json",
        "game_dir": "D:/demo_game",
        "status": status,
        "entries": entries,
        "duration_ms": 18,
    }
    (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    (d / "entries.jsonl").write_text(
        "".join(json.dumps({"key": f"a.json::/{i}", "original": f"Line {i}"}) + "\n"
                for i in range(entries)),
        encoding="utf-8",
    )
    (d / "run.log").write_text("ok\n", encoding="utf-8")
    return d


def _seed_writeback(
    state: Path,
    jid: str,
    *,
    backups: tuple[str, ...] = (),
    report: dict | None = None,
) -> Path:
    rep = report or {
        "job_id": jid,
        "extractor_id": "generic-json",
        "mode": "mirror",
        "dry_run": False,
        "written": 7,
        "errors": [],
        "details": [{"kind": "skipped", "key": "a::/1"}],
        "issues_full": [{"kind": "placeholder", "key": "a::/1"}],
    }
    writeback_store.save_last(state, jid, rep)
    writeback_store.save_issues(state, jid, [{"kind": "placeholder", "key": "a::/1"}])
    writeback_store.save_analysis(state, jid, {"summary": "test analysis", "actions": []})
    root = state / "writeback" / jid
    for bname in backups:
        bdir = root / bname
        (bdir / "data").mkdir(parents=True, exist_ok=True)
        (bdir / "data" / "scene.json").write_text("{\"a\": \"hello\"}" * 20, encoding="utf-8")
    return root


# ---------------------------------------------------------- extraction-show
def test_extraction_show_meta_writeback_storage_and_last_report(cfg, tmp_path):
    state = tmp_path / "state"
    jid1 = "20261213-100001-aaaa11"
    jid2 = "20261213-100002-bbbb22"
    _seed_extraction(state, jid1, entries=5)
    _seed_extraction(state, jid2, entries=2)
    secret = "sk-report-secret-1234567890"
    _seed_writeback(
        state, jid1,
        backups=("backup-20261213-100100-111111",),
        report={
            "job_id": jid1, "mode": "mirror", "dry_run": False, "written": 9,
            "errors": [f"boom token={secret}"],
            "details": [{"kind": "skipped"}],
            "issues_full": [{"kind": "placeholder"}],
        },
    )

    data = cli("extraction-show", jid1, "--config", str(cfg))
    assert data["ok"] is True and data["extraction_id"] == jid1
    assert data["meta"]["extractor_id"] == "generic-json"
    assert data["meta"]["entries"] == 5 and data["meta"]["status"] == "done"
    storage = data["writeback_storage"]
    assert storage["extraction_id"] == jid1 and storage["backup_count"] == 1
    assert storage["total_bytes"] > storage["report_bytes"] > 0
    last = data["last_report"]
    assert last["saved_at"] > 0
    assert last["report"]["written"] == 9 and last["report"]["mode"] == "mirror"
    assert last["report"]["details_total"] == 1 and "details" not in last["report"]
    assert secret not in json.dumps(data, ensure_ascii=False)
    assert "REDACTED" in last["report"]["errors"][0]

    no_wb = cli("extraction-show", jid2, "--config", str(cfg))
    assert no_wb["ok"] is True
    assert no_wb["writeback_storage"] is None and no_wb["last_report"] is None

    missing = cli("extraction-show", "20261213-999999-missing", "--config", str(cfg), code=2)
    assert missing["ok"] is False and "不存在" in missing["error"]
    invalid = cli("extraction-show", "../bad", "--config", str(cfg), code=2)
    assert invalid["ok"] is False

    plain = runner.invoke(app, ["extraction-show", jid1, "--config", str(cfg)])
    assert plain.exit_code == 0 and jid1 in plain.stdout and "回写存储" in plain.stdout

    fresh_cfg = tmp_path / "fresh.yaml"
    fresh_state = tmp_path / "fresh_state"
    fresh_cfg.write_text(
        f"project:\n  id: 6896\nstate_dir: {fresh_state.as_posix()}\n", encoding="utf-8"
    )
    fresh = runner.invoke(app, ["extraction-show", jid1, "--config", str(fresh_cfg), "--json"])
    assert fresh.exit_code == 2 and not fresh_state.exists()


# -------------------------------------------------------- extractions-clean
def test_extractions_clean_preview_validation_and_yes(cfg, tmp_path):
    state = tmp_path / "state"
    done = "20261213-100003-done01"
    fail1 = "20261213-100001-fail01"
    fail2 = "20261213-100002-fail02"
    fail_nwb = "20261213-100004-fail04"
    _seed_extraction(state, done, status="done", entries=3)
    _seed_extraction(state, fail1, status="failed", entries=0)
    _seed_extraction(state, fail2, status="failed", entries=0)
    _seed_extraction(state, fail_nwb, status="failed", entries=0)
    _seed_writeback(state, fail1, backups=("backup-20261213-100100-111111",))
    _seed_writeback(state, fail_nwb, backups=("backup-20261213-100200-222222",))

    preview = cli("extractions-clean", "--failed-only", "--config", str(cfg))
    assert preview["ok"] is True and preview["dry_run"] is True
    assert preview["with_writeback"] is True and preview["failed_only"] is True
    assert {row["job_id"] for row in preview["to_delete"]} == {fail1, fail2, fail_nwb}
    assert preview["to_delete_count"] == 3 and preview["not_found"] == []
    assert preview["writeback_freed_bytes"] > 0
    assert preview["freed_bytes"] == sum(row["freed_bytes"] for row in preview["to_delete"])
    assert (state / "extractions" / fail1).is_dir() and (state / "writeback" / fail1).is_dir()

    preview_nwb = cli("extractions-clean", "--failed-only", "--no-with-writeback", "--config", str(cfg))
    assert preview_nwb["ok"] is True and preview_nwb["with_writeback"] is False
    assert preview_nwb["writeback_freed_bytes"] == 0
    assert preview_nwb["freed_bytes"] == sum(row["extraction_bytes"] for row in preview_nwb["to_delete"])

    explicit = cli("extractions-clean", "--id", fail1, "--id", "missing-id", "--config", str(cfg))
    assert explicit["ok"] is True and explicit["not_found"] == ["missing-id"]
    assert [row["job_id"] for row in explicit["to_delete"]] == [fail1]

    for bad_args in (
        ("extractions-clean", "--config", str(cfg)),
        ("extractions-clean", "--failed-only", "--id", fail1, "--config", str(cfg)),
        ("extractions-clean", "--id", "../bad", "--config", str(cfg)),
    ):
        bad = cli(*bad_args, code=2)
        assert bad["ok"] is False

    done_yes = cli("extractions-clean", "--id", fail1, "--id", "missing-id", "--config", str(cfg), "--yes")
    assert done_yes["ok"] is True and done_yes["dry_run"] is False
    assert done_yes["deleted"] == [fail1] and done_yes["deleted_count"] == 1
    assert done_yes["not_found"] == ["missing-id"] and done_yes["freed_bytes"] > 0
    assert not (state / "extractions" / fail1).exists()
    assert not (state / "writeback" / fail1).exists()
    assert (state / "extractions" / done).is_dir()

    nwb_yes = cli("extractions-clean", "--id", fail_nwb, "--no-with-writeback", "--config", str(cfg), "--yes")
    assert nwb_yes["ok"] is True and nwb_yes["deleted"] == [fail_nwb]
    assert not (state / "extractions" / fail_nwb).exists()
    assert (state / "writeback" / fail_nwb).is_dir()

    failed_yes = cli("extractions-clean", "--failed-only", "--config", str(cfg), "--yes")
    assert failed_yes["ok"] is True
    assert failed_yes["deleted"] == [fail2] and failed_yes["deleted_count"] == 1
    assert (state / "extractions" / done).is_dir()
    assert not (state / "extractions" / fail2).exists()

    empty = cli("extractions-clean", "--failed-only", "--config", str(cfg), "--yes")
    assert empty["ok"] is True and empty["deleted_count"] == 0


# ----------------------------------------------------------- writeback-clean
def test_writeback_clean_preview_scopes_and_yes(cfg, tmp_path):
    state = tmp_path / "state"
    keep = "20261213-110001-keep01"
    orphan = "20261213-110002-orph02"
    _seed_extraction(state, keep, entries=3)
    _seed_writeback(state, keep, backups=("backup-20261213-110100-111111",))
    _seed_writeback(state, orphan, backups=("backup-20261213-110200-222222",))

    snap = writeback_store.list_writeback_storage(state)
    by_id = {item["extraction_id"]: item for item in snap["items"]}
    keep_item = by_id[keep]

    preview = cli("writeback-clean", "--id", keep, "--config", str(cfg))
    assert preview["ok"] is True and preview["dry_run"] is True
    assert preview["scope"] == "all" and preview["to_clean_count"] == 1
    row = preview["to_clean"][0]
    assert row["extraction_id"] == keep and row["extraction_exists"] is True
    assert row["freed_bytes"] == keep_item["total_bytes"]
    assert row["removed_reports"] == 3 and row["removed_backups"] == 1
    assert preview["freed_bytes"] == keep_item["total_bytes"]
    assert (state / "writeback" / keep).is_dir()

    reports = cli("writeback-clean", "--id", keep, "--scope", "reports", "--config", str(cfg))
    assert reports["freed_bytes"] == keep_item["report_bytes"]
    assert reports["removed_reports"] == 3 and reports["removed_backups"] == 0

    backups = cli("writeback-clean", "--id", keep, "--scope", "backups", "--config", str(cfg))
    assert backups["freed_bytes"] == keep_item["backup_bytes"]
    assert backups["removed_backups"] == 1 and backups["removed_reports"] == 0

    orphan_preview = cli("writeback-clean", "--orphans", "--config", str(cfg))
    assert orphan_preview["ok"] is True and orphan_preview["orphans"] is True
    assert [row["extraction_id"] for row in orphan_preview["to_clean"]] == [orphan]
    assert orphan_preview["to_clean"][0]["extraction_exists"] is False
    assert orphan_preview["to_clean"][0]["freed_bytes"] > 0
    assert (state / "writeback" / orphan).is_dir()

    missing = cli("writeback-clean", "--id", "missing-id", "--config", str(cfg))
    assert missing["ok"] is True and missing["to_clean_count"] == 0 and missing["not_found"] == ["missing-id"]

    for bad_args in (
        ("writeback-clean", "--config", str(cfg)),
        ("writeback-clean", "--orphans", "--id", keep, "--config", str(cfg)),
        ("writeback-clean", "--id", keep, "--scope", "bogus", "--config", str(cfg)),
        ("writeback-clean", "--id", "../bad", "--config", str(cfg)),
    ):
        bad = cli(*bad_args, code=2)
        assert bad["ok"] is False

    rep_yes = cli("writeback-clean", "--id", keep, "--scope", "reports", "--config", str(cfg), "--yes")
    assert rep_yes["ok"] is True and rep_yes["dry_run"] is False
    assert rep_yes["cleaned"] == [keep] and rep_yes["cleaned_count"] == 1
    assert rep_yes["removed_reports"] == 3 and rep_yes["removed_backups"] == 0
    assert not (state / "writeback" / keep / "last.json").exists()
    assert (state / "writeback" / keep / "backup-20261213-110100-111111").is_dir()

    backup_yes = cli("writeback-clean", "--id", keep, "--scope", "backups", "--config", str(cfg), "--yes")
    assert backup_yes["ok"] is True and backup_yes["cleaned"] == [keep]
    assert backup_yes["removed_backups"] == 1
    assert not (state / "writeback" / keep / "backup-20261213-110100-111111").exists()

    orphan_yes = cli("writeback-clean", "--orphans", "--config", str(cfg), "--yes")
    assert orphan_yes["ok"] is True and orphan_yes["cleaned"] == [orphan]
    assert not (state / "writeback" / orphan).exists()
    assert (state / "extractions" / keep).is_dir()


# -------------------------------------------------------- doctor 全槽位路由
def _write_settings(path: Path, *, providers: list[dict], routing: dict) -> None:
    path.write_text(
        json.dumps({
            "project_id": 6896,
            "token": "ptz_settings_token_1234567890",
            "base_url": "http://127.0.0.1:9/api",
            "providers": providers,
            "routing": routing,
        }, ensure_ascii=False),
        encoding="utf-8",
    )


def test_doctor_routes_shared_settings_valid_and_redacted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("PTZ_STATE_DIR", "PTZ_API_TOKEN", "PARATRANZ_TOKEN", "OPENAI_API_KEY",
                 "PTZ_LLM_API_KEY", "PTZ_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    secret = "sk-route-secret-1234567890"
    backup_secret = "sk-backup-secret-0987654321"
    settings = tmp_path / "settings.json"
    _write_settings(
        settings,
        providers=[
            {"id": "p1", "base_url": "http://127.0.0.1:9/v1", "api_key": secret,
             "models": [{"id": secret}]},
            {"id": "p2", "base_url": "http://127.0.0.1:9/v1", "api_key": backup_secret,
             "models": [{"id": "m2"}]},
        ],
        routing={"default": f"p1::{secret}", "fallback": ["p2::m2"], "by_tool": {}},
    )
    data = cli("doctor", "--config", str(settings), "--mock")
    assert data["ok"] is True
    assert [row["slot"] for row in data["routes"]] == [
        "translate", "review", "blocked_review", "glossary", "styleguide",
    ]
    for route in data["routes"]:
        assert route["ok"] is True and route["reason"] == "ok"
        assert len(route["chain"]) == 2 and route["chain"][1] == "p2::m2"
        assert secret not in json.dumps(route, ensure_ascii=False)
        assert any("*" in link for link in route["chain"])
    assert secret not in json.dumps(data, ensure_ascii=False)
    assert backup_secret not in json.dumps(data, ensure_ascii=False)

    plain = runner.invoke(app, ["doctor", "--config", str(settings), "--mock"])
    assert plain.exit_code == 0
    assert "模型路由" in plain.stdout and "translate" in plain.stdout
    assert secret not in plain.stdout and backup_secret not in plain.stdout


def test_doctor_routes_invalid_slot_marks_failure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("PTZ_STATE_DIR", "PTZ_API_TOKEN", "PARATRANZ_TOKEN", "OPENAI_API_KEY",
                 "PTZ_LLM_API_KEY", "PTZ_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    secret = "sk-route-secret-1234567890"
    settings = tmp_path / "settings.json"
    _write_settings(
        settings,
        providers=[{"id": "p1", "base_url": "http://127.0.0.1:9/v1", "api_key": secret,
                    "models": [{"id": "m1"}]}],
        routing={"default": "p1::m1", "by_tool": {"review": "p1::missing"}},
    )
    data = cli("doctor", "--config", str(settings), "--mock", code=1)
    assert data["ok"] is False
    routes = {row["slot"]: row for row in data["routes"]}
    assert routes["translate"]["ok"] is True and routes["translate"]["reason"] == "ok"
    review = routes["review"]
    assert review["ok"] is False and review["reason"] == "missing"
    assert review["chain"] == [] and review["problem"]
    assert secret not in json.dumps(data, ensure_ascii=False)


def test_doctor_yaml_does_not_add_routes(cfg):
    result = runner.invoke(app, ["doctor", "--config", str(cfg), "--mock", "--json"])
    payload = json.loads(result.stdout)
    assert "routes" not in payload
    assert any(check["name"] == "llm" for check in payload["checks"])


def _make_dir_link(link_path: Path, target_dir: Path) -> None:
    """在 Windows 上创建真实 Directory Junction，在 POSIX 上创建目录符号链接。"""
    import os
    import subprocess
    import sys

    link_path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
    else:
        os.symlink(target_dir, link_path, target_is_directory=True)


def test_extractions_clean_failed_only_refuses_tampered_meta_job_id(cfg, tmp_path):
    """审计回归：meta.json 里篡改的 job_id 不能借 --failed-only 删除其他已完成记录。"""
    state = tmp_path / "state"
    done_id = "20261213-120001-done01"
    tampered_dir = "20261213-120002-fakefail"
    _seed_extraction(state, done_id, status="done", entries=3)
    d = _seed_extraction(state, tampered_dir, status="failed", entries=0)
    meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
    meta["job_id"] = done_id
    (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    preview = cli("extractions-clean", "--failed-only", "--config", str(cfg), code=1)
    assert preview["ok"] is False
    assert preview["to_delete"] == []
    assert any(e["job_id"] == tampered_dir for e in preview["errors"])

    res = cli("extractions-clean", "--failed-only", "--config", str(cfg), "--yes", code=1)
    assert res["ok"] is False
    assert res["deleted"] == []
    assert any(e["job_id"] == tampered_dir for e in res["errors"])
    assert (state / "extractions" / done_id / "meta.json").is_file()
    assert (state / "extractions" / tampered_dir / "meta.json").is_file()


def test_clean_commands_refuse_directory_junction_and_preserve_outside_files(cfg, tmp_path):
    """审计回归：清理提取记录与回写存储时拒绝跟随 Windows 目录联接/符号链接，不得删除 state 外文件。"""
    state = tmp_path / "state"
    outside = tmp_path / "outside_victim"
    outside.mkdir(parents=True)
    sentinel = outside / "keep.txt"
    sentinel.write_text("do-not-delete", encoding="utf-8")

    # 1) extractions/<jid> 本身为目录联接
    ext_junc_id = "20261213-130001-junc01"
    _make_dir_link(state / "extractions" / ext_junc_id, outside)
    r_prev = cli("extractions-clean", "--id", ext_junc_id, "--config", str(cfg), code=1)
    assert r_prev["ok"] is False and r_prev["errors"]
    r_yes = cli("extractions-clean", "--id", ext_junc_id, "--config", str(cfg), "--yes", code=1)
    assert r_yes["ok"] is False and r_yes["deleted"] == []
    r_fail = cli("extractions-clean", "--failed-only", "--config", str(cfg), "--yes", code=1)
    assert r_fail["ok"] is False and r_fail["deleted"] == []
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete"

    # 2) extractions/<jid>/nested 嵌套目录联接
    nested_id = "20261213-130002-nest02"
    _seed_extraction(state, nested_id, status="failed", entries=0)
    _make_dir_link(state / "extractions" / nested_id / "nested", outside)
    r_nest_prev = cli("extractions-clean", "--id", nested_id, "--config", str(cfg), code=1)
    assert r_nest_prev["ok"] is False and r_nest_prev["errors"]
    r_nest_yes = cli("extractions-clean", "--id", nested_id, "--config", str(cfg), "--yes", code=1)
    assert r_nest_yes["ok"] is False and r_nest_yes["deleted"] == []
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete"

    # 3) writeback/<jid> 本身为目录联接
    wb_junc_id = "20261213-130003-wbjunc"
    _make_dir_link(state / "writeback" / wb_junc_id, outside)
    assert cli("writeback-clean", "--id", wb_junc_id, "--config", str(cfg), code=2)["ok"] is False
    assert cli("writeback-clean", "--id", wb_junc_id, "--config", str(cfg), "--yes", code=2)["ok"] is False
    assert cli("writeback-clean", "--orphans", "--config", str(cfg), code=2)["ok"] is False
    assert cli("writeback-clean", "--orphans", "--config", str(cfg), "--yes", code=2)["ok"] is False
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete"

    # 4) writeback/<jid>/backup-* 为目录联接（--scope backups 预览与执行均须拒绝）
    wb_bak_id = "20261213-130004-wbbak"
    _seed_writeback(state, wb_bak_id)
    _make_dir_link(state / "writeback" / wb_bak_id / "backup-20261213-130100-111111", outside)
    assert cli("writeback-clean", "--id", wb_bak_id, "--scope", "backups", "--config", str(cfg), code=2)["ok"] is False
    assert cli("writeback-clean", "--id", wb_bak_id, "--scope", "backups", "--config", str(cfg), "--yes", code=2)["ok"] is False
    assert sentinel.read_text(encoding="utf-8") == "do-not-delete"


# ------------------------------------------------- doctor 非阻断与 review 文件范围
def test_doctor_task_feature_is_nonblocking_warn(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("PTZ_STATE_DIR", "PTZ_API_TOKEN", "PARATRANZ_TOKEN", "OPENAI_API_KEY",
                 "PTZ_LLM_API_KEY", "PTZ_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    secret = "sk-route-secret-1234567890"
    settings = tmp_path / "settings.json"
    _write_settings(
        settings,
        providers=[{"id": "p1", "base_url": "http://127.0.0.1:9/v1", "api_key": secret,
                    "models": [{"id": "m1"}]}],
        routing={"default": "p1::m1", "by_tool": {}},
    )
    monkeypatch.setattr(
        ParaTranzClient,
        "get_project",
        lambda self: ProjectInfo(
            id=6896, name="Demo", source="en", dest="zh-CN", extra={"task": False}
        ),
    )
    monkeypatch.setattr(ParaTranzClient, "list_members", lambda self: [])

    data = cli("doctor", "--config", str(settings))
    assert data["ok"] is True
    checks = {row["name"]: row for row in data["checks"]}
    assert checks["task_feature"]["ok"] is False
    assert checks["task_feature"]["blocking"] is False
    assert all(isinstance(row["blocking"], bool) for row in data["checks"])
    assert checks["api"]["ok"] is True and checks["api"]["blocking"] is True

    plain = runner.invoke(app, ["doctor", "--config", str(settings)])
    assert plain.exit_code == 0, (plain.stdout, plain.stderr, plain.exception)
    assert "WARN" in plain.stdout and "task_feature" in plain.stdout


def test_review_file_scope_parses_filters_and_handles_unmatched(cfg, monkeypatch):
    captured: dict = {}

    def fake_run(self, **kwargs):
        captured.update(kwargs)
        return ReviewStats(dry_run=kwargs.get("dry_run", False), fetched=1, passed=1)

    monkeypatch.setattr(ReviewPipeline, "run", fake_run)
    data = cli(
        "review", "--config", str(cfg), "--mock",
        "--file", "data/menu.json,other",
        "--file", "data/sub",
    )
    assert data["ok"] is True
    assert captured["files"] == ["data/menu.json", "other", "data/sub"]
    assert captured["task"] is None

    captured.clear()
    empty = cli("review", "--config", str(cfg), "--mock", "--file", "", code=2)
    assert empty["ok"] is False and "error" in empty
    assert captured == {}

    monkeypatch.setattr(
        ReviewPipeline, "run",
        lambda self, **kwargs: ReviewStats(dry_run=True, files_unmatched=1),
    )
    unmatched = cli("review", "--config", str(cfg), "--mock", "--file", "missing.json", code=1)
    assert unmatched["ok"] is False
    assert unmatched["files_unmatched"] == 1
    assert "error" in unmatched and unmatched["error"]


def test_review_collect_file_scope_matches_before_fetch_and_intersects_task():
    from types import SimpleNamespace

    class FakeClient:
        def __init__(self):
            self.calls: list[dict] = []
            self.file_calls = 0

        def list_files(self):
            self.file_calls += 1
            return [
                FileItem(id=10, name="Data/Menu.json"),
                FileItem(id=11, name="Data/Sub/quest.json"),
                FileItem(id=12, name="other.txt"),
            ]

        def iter_strings(self, **kwargs):
            self.calls.append(kwargs)
            if kwargs.get("file") == [10]:
                yield StringItem(
                    id=1, original="Open", translation="打开", stage=Stage.TRANSLATED, fileId=10
                )
                yield StringItem(
                    id=2, original="Close", translation="关闭", stage=Stage.TRANSLATED, fileId=10
                )
            elif kwargs.get("file") == [11]:
                yield StringItem(
                    id=3, original="Quest", translation="任务", stage=Stage.TRANSLATED, fileId=11
                )

    client = FakeClient()
    pipe = ReviewPipeline(client, SimpleNamespace(), None, None)
    stats = ReviewStats()
    rows = pipe._collect(task=7, limit=1, files=["data\\menu.json"], stats=stats)
    assert [row.id for row in rows] == [1]
    assert stats.files_unmatched == 0
    assert client.file_calls == 1
    assert client.calls[0]["task"] == 7
    assert client.calls[0]["file"] == [10]
    assert client.calls[0]["stage"] == Stage.TRANSLATED

    prefix_client = FakeClient()
    prefix_pipe = ReviewPipeline(prefix_client, SimpleNamespace(), None, None)
    prefix_rows = prefix_pipe._collect(files=["DATA/SUB"], stats=ReviewStats())
    assert [row.id for row in prefix_rows] == [3]
    assert prefix_client.calls[0]["file"] == [11]

    missing_client = FakeClient()
    missing_pipe = ReviewPipeline(missing_client, SimpleNamespace(), None, None)
    missing_stats = ReviewStats()
    assert missing_pipe._collect(files=["no-such-file"], stats=missing_stats) == []
    assert missing_stats.files_unmatched == 1
    assert missing_client.calls == []

    all_client = FakeClient()
    all_pipe = ReviewPipeline(all_client, SimpleNamespace(), None, None)
    assert all_pipe._collect(files=None, stats=ReviewStats()) == []
    assert all_client.file_calls == 0
    assert all_client.calls[0]["file"] is None


# ----------------------------------------------------------- writeback 报告落盘
def _fake_writeback_report(jid: str, **kwargs) -> WritebackReport:
    secret = "sk-writeback-secret-1234567890"
    return WritebackReport(
        job_id=jid,
        mode="mirror",
        out_dir=str(kwargs.get("out_dir") or ""),
        dry_run=bool(kwargs.get("dry_run", True)),
        min_stage=int(kwargs.get("min_stage", 3)),
        pulled=2,
        written=1,
        files=1,
        errors=kwargs.get("errors") if "errors" in kwargs else [],
        details=(
            [{"kind": "skipped", "key": "a::/1", "reason": f"boom token={secret}"}]
            if kwargs.get("with_details") else []
        ),
        issues_full=(
            [{"kind": "placeholder", "key": "a::/1", "reason": f"secret {secret}"}]
            if kwargs.get("with_details") else []
        ),
    )


def test_writeback_cli_saves_redacted_report_only_on_yes(cfg, tmp_path, monkeypatch):
    from paratranz_agent import writeback as writeback_mod

    state = tmp_path / "state"
    jid = "20261230-140001-wb0001"
    secret = "sk-writeback-secret-1234567890"
    calls: list[dict] = []

    def fake_writeback(**kwargs):
        calls.append(kwargs)
        if kwargs.get("dry_run"):
            return _fake_writeback_report(jid, **kwargs)
        return _fake_writeback_report(
            jid, **kwargs, errors=[f"写入失败 token={secret}"], with_details=True
        )

    monkeypatch.setattr(writeback_mod, "run_writeback", fake_writeback)

    preview = cli(
        "writeback", jid, "--config", str(cfg), "--mock",
        "--out-dir", str(tmp_path / "out"), "--dry-run",
    )
    assert preview["ok"] is True and preview["dry_run"] is True
    assert "report_saved" not in preview
    assert not (state / "writeback" / jid / "last.json").exists()
    assert calls[-1]["dry_run"] is True

    executed = cli(
        "writeback", jid, "--config", str(cfg), "--mock",
        "--out-dir", str(tmp_path / "out"), "--yes", code=1,
    )
    assert executed["ok"] is False
    assert executed["report_saved"] is True
    assert "report_save_error" not in executed
    assert secret not in json.dumps(executed, ensure_ascii=False)
    assert secret not in (state / "writeback" / jid / "last.json").read_text(encoding="utf-8")
    assert not (state / "writeback" / jid / "issues.json").exists()
    saved = writeback_store.load_last(state, jid)
    assert saved is not None
    assert "issues" not in saved
    saved_report = saved["report"]
    assert saved_report["written"] == 1 and saved_report["dry_run"] is False
    assert saved_report["min_stage"] == 3
    assert "ok" not in saved_report and "report_saved" not in saved_report
    assert "REDACTED" in saved_report["errors"][0]
    assert "REDACTED" in saved_report["details"][0]["reason"]
    issues = writeback_store.load_issues(state, jid)
    assert issues and "REDACTED" in issues[0]["reason"]
    snap_wrap, snap_issues = writeback_store.load_run(state, jid)
    assert snap_wrap == saved and snap_issues == issues

    plain = runner.invoke(
        app, ["writeback", jid, "--config", str(cfg), "--mock",
              "--out-dir", str(tmp_path / "out"), "--yes"]
    )
    assert plain.exit_code == 1
    combined = plain.stdout + plain.stderr
    assert secret not in combined and "REDACTED" in combined


def test_writeback_cli_report_save_failure_does_not_overturn_success(cfg, tmp_path, monkeypatch):
    from paratranz_agent import writeback as writeback_mod

    jid = "20261230-140002-wb0002"
    secret = "sk-save-secret-1234567890"

    def fake_writeback(**kwargs):
        return _fake_writeback_report(jid, **kwargs)

    def fail_save(*_args, **_kwargs):
        raise OSError(f"磁盘不可写 token={secret}")

    monkeypatch.setattr(writeback_mod, "run_writeback", fake_writeback)
    monkeypatch.setattr(writeback_store, "save_last", fail_save)

    data = cli(
        "writeback", jid, "--config", str(cfg), "--mock",
        "--out-dir", str(tmp_path / "out"), "--yes",
    )
    assert data["ok"] is True
    assert data["report_saved"] is False
    assert "report_save_error" in data
    assert "磁盘不可写" in data["report_save_error"]
    assert secret not in json.dumps(data, ensure_ascii=False)
    assert not (tmp_path / "state" / "writeback" / jid / "last.json").exists()


def test_writeback_store_atomic_writes_and_rejects_directory_links(tmp_path):
    state = tmp_path / "state"
    jid = "20261230-140003-wb0003"
    writeback_store.save_last(state, jid, {"job_id": jid, "written": 1})
    writeback_store.save_issues(state, jid, [{"kind": "x", "reason": "one"}])
    writeback_store.save_analysis(state, jid, {"summary": "v1"})
    writeback_store.save_last(state, jid, {"job_id": jid, "written": 2})
    writeback_store.save_analysis(state, jid, {"summary": "v2"})
    root = state / "writeback" / jid
    assert sorted(p.name for p in root.iterdir()) == ["analysis.json", "issues.json", "last.json"]
    assert writeback_store.load_last(state, jid)["report"]["written"] == 2
    assert writeback_store.load_issues(state, jid) == [{"kind": "x", "reason": "one"}]
    assert writeback_store.load_analysis(state, jid)["analysis"]["summary"] == "v2"

    outside = tmp_path / "outside"
    outside.mkdir(parents=True)
    import shutil

    shutil.rmtree(root)
    _make_dir_link(root, outside)
    with pytest.raises(ValueError):
        writeback_store.save_last(state, jid, {"job_id": jid, "written": 3})
    with pytest.raises(ValueError):
        writeback_store.save_issues(state, jid, [{"kind": "x"}])
    with pytest.raises(ValueError):
        writeback_store.save_analysis(state, jid, {"summary": "v3"})
    assert not (outside / "last.json").exists()
    assert not (outside / "issues.json").exists()
    assert not (outside / "analysis.json").exists()


def test_review_file_scope_ignores_out_of_scope_rows_returned_first(tmp_path):
    """审计回归：服务端忽略 file 过滤先返回越界词条时，--limit 1 只能计入并写回范围内词条。"""
    from paratranz_agent.client import BatchWrite
    from paratranz_agent.config import AgentConfig
    from paratranz_agent.llm import BaseLLM
    from paratranz_agent.models import FileItem, Stage, StringItem
    from paratranz_agent.pipelines.review import ReviewPipeline
    from paratranz_agent.store import Store

    class LeakyFileClient:
        project_id = 6896

        def __init__(self):
            self.stages = {100: Stage.TRANSLATED, 101: Stage.TRANSLATED}
            self.writes: list[tuple[list[int], int]] = []

        def list_files(self):
            return [
                FileItem(id=10, name="www/data/Map001.json"),
                FileItem(id=20, name="www/data/Other.json"),
            ]

        def iter_strings(self, **kwargs):
            # 模拟服务端忽略 file= 过滤，且把越界文件(20)的词条排在目标文件(10)之前。
            yield StringItem(
                id=100, original="Outside line.", translation="越界句。",
                stage=self.stages[100], fileId=20,
            )
            yield StringItem(
                id=101, original="Target line.", translation="目标句。",
                stage=self.stages[101], fileId=10,
            )

        def set_stage(self, ids, stage):
            batch = [int(i) for i in ids]
            self.writes.append((batch, int(stage)))
            for sid in batch:
                self.stages[sid] = int(stage)
            return BatchWrite(batch, reported=len(batch))

        def sync_file_progress(self, _ids):
            return {"synced": 0}

    class AlwaysPassLLM(BaseLLM):
        name = "pass-stub"

        def available(self):
            return True

        def chat(self, messages, **_kwargs):
            payload = json.loads(messages[-1]["content"])
            return json.dumps({
                "items": [
                    {"id": it["id"], "verdict": "pass", "reason": "ok"}
                    for it in payload["items"]
                ]
            })

    client = LeakyFileClient()
    cfg = AgentConfig.model_validate({"state_dir": str(tmp_path / "state"), "project": {"id": 6896}})
    with Store(tmp_path / "state" / "agent.db") as store:
        pipe = ReviewPipeline(client, cfg, store, AlwaysPassLLM())
        stats = pipe.run(files=["www/data/Map001.json"], limit=1, dry_run=False)

    assert stats.fetched == 1
    assert stats.passed == 1
    assert stats.written == 1
    assert client.stages[100] == Stage.TRANSLATED  # 越界词条未被修改
    assert client.stages[101] == Stage.CHECKED     # 目标词条升至阶段 3
    assert client.writes == [([101], int(Stage.CHECKED))]


def test_writeback_snapshot_atomic_under_concurrency_and_failure(
    cfg, tmp_path, monkeypatch
):
    """审计回归：单次原子快照发布在并发读写与失败时不出现 A 报告配 B 清单或误删已发布快照。"""
    import threading
    from types import SimpleNamespace
    from paratranz_agent import writeback as writeback_mod

    state = tmp_path / "state"
    jid = "20261230-140004-wb0004"

    # 1) 第 1 轮成功原子落盘；第 2 轮写入失败时，第 1 轮报告与清单均完整保留且不丢失
    r1 = _fake_writeback_report(jid, dry_run=False, with_details=True)
    r1.written = 1
    r1.issues_full = [{"kind": "placeholder", "key": "a::/old", "reason": "old-run"}]
    monkeypatch.setattr(writeback_mod, "run_writeback", lambda **_kw: r1)
    first = cli("writeback", jid, "--config", str(cfg), "--mock", "--out-dir", str(tmp_path / "o1"), "--yes")
    assert first["ok"] is True and first["report_saved"] is True
    last1, issues1 = writeback_store.load_run(state, jid)
    assert last1 is not None and last1.get("run_id") and issues1 == r1.issues_full

    r2 = _fake_writeback_report(jid, dry_run=False, with_details=True)
    r2.written = 2
    r2.issues_full = [{"kind": "placeholder", "key": "a::/new", "reason": "new-run"}]
    monkeypatch.setattr(writeback_mod, "run_writeback", lambda **_kw: r2)
    monkeypatch.setattr(
        writeback_store, "_write_json_atomic",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("磁盘已满")),
    )
    failed = cli("writeback", jid, "--config", str(cfg), "--mock", "--out-dir", str(tmp_path / "o2"), "--yes")
    assert failed["ok"] is True and failed["report_saved"] is False
    after_last, after_issues = writeback_store.load_run(state, jid)
    assert after_last["report"]["written"] == 1
    assert after_issues == r1.issues_full

    # 2) 恢复原子写后，双写线程 + 读线程并发交错：每次 load_run 必为同一轮一致快照
    monkeypatch.undo()
    stop = threading.Event()
    errors: list[str] = []

    def writer(tag: str, written: int):
        for i in range(25):
            try:
                writeback_store.save_run(
                    state, jid,
                    {"job_id": jid, "written": written, "tag": tag, "seq": i},
                    [{"kind": "placeholder", "key": f"{tag}::/{i}", "reason": f"{tag}-{i}"}],
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(f"writer-{tag}: {exc!r}")

    def reader():
        while not stop.is_set():
            wrap, rows = writeback_store.load_run(state, jid)
            if wrap is None:
                errors.append("reader saw None after initial publish")
                return
            rep = wrap["report"]
            if rep.get("tag") in ("A", "B"):
                if len(rows) != 1 or not rows[0]["key"].startswith(f"{rep['tag']}::/{rep['seq']}"):
                    errors.append(f"mismatched snapshot: rep={rep} rows={rows}")
                    return

    t_a = threading.Thread(target=writer, args=("A", 11))
    t_b = threading.Thread(target=writer, args=("B", 22))
    t_r = threading.Thread(target=reader)
    t_r.start()
    t_a.start()
    t_b.start()
    t_a.join()
    t_b.join()
    stop.set()
    t_r.join()
    assert not errors, errors

    # 3) analyze_writeback 单次读取同快照：读快照后若有新写入到达，不会把 A 报告和 B 清单混进同一次分析
    from paratranz_agent.server import writeback_agent

    ext_dir = state / "extractions" / jid
    ext_dir.mkdir(parents=True, exist_ok=True)
    (ext_dir / "meta.json").write_text(
        json.dumps({"job_id": jid, "game_dir": str(tmp_path / "game")}), encoding="utf-8"
    )
    writeback_store.save_run(
        state, jid,
        {"job_id": jid, "game_dir": str(tmp_path / "game"), "written": 1, "skipped_placeholder": 1,
         "details": [{"kind": "placeholder", "key": "a::/1", "reason": "from-A"}]},
        [{"kind": "placeholder", "key": "a::/1", "reason": "from-A"}],
    )
    captured: list[list[dict]] = []

    def interleaved_load_entries(*_a, **_kw):
        # 模拟分析已读完 A 快照后，另一进程并发发布 B 快照
        writeback_store.save_run(
            state, jid,
            {"job_id": jid, "game_dir": str(tmp_path / "game"), "written": 2, "skipped_placeholder": 1,
             "details": [{"kind": "placeholder", "key": "b::/2", "reason": "from-B"}]},
            [{"kind": "placeholder", "key": "b::/2", "reason": "from-B"}],
        )
        return []

    class CaptureLLM:
        def available(self):
            return True

        def chat(self, messages, **_kwargs):
            captured.append(messages)
            return json.dumps({
                "summary": "ok", "root_causes": [], "actions": [],
            })

    monkeypatch.setattr(writeback_agent, "load_entries", interleaved_load_entries)
    res = writeback_agent.analyze_writeback(
        state_dir=state, extraction_id=jid, llm=CaptureLLM(),
    )
    assert res["summary"] == "ok" and captured
    prompt_blob = json.dumps(captured[0], ensure_ascii=False)
    assert "from-A" in prompt_blob and "from-B" not in prompt_blob
    # 分析期间已并发发布 B 快照，故针对 A 保存的 analysis.json 绑定 A 的 run_id，
    # 读取端必须拒绝过期分析，且旧方案直接提交执行也会被 run_id 拦截。
    assert writeback_store.load_analysis(state, jid) is None

    # 针对当前最新 B 快照重新分析并生成带 run_id 的方案，随后再发布 C 快照使 B 方案过期
    monkeypatch.setattr(writeback_agent, "load_entries", lambda *_a, **_kw: [])

    class ActionLLM:
        def available(self):
            return True

        def chat(self, _messages, **_kwargs):
            return json.dumps({
                "summary": "rerun",
                "root_causes": [],
                "actions": [{
                    "id": "act-b",
                    "type": "rerun_writeback",
                    "title": "重跑回写",
                    "params": {"dry_run": True},
                }],
            })

    res_b = writeback_agent.analyze_writeback(
        state_dir=state, extraction_id=jid, llm=ActionLLM(),
    )
    saved_b = writeback_store.load_analysis(state, jid)
    assert saved_b is not None and saved_b.get("run_id") == res_b.get("run_id")
    stale_action = res_b["actions"][0]
    assert stale_action.get("run_id") == res_b.get("run_id")

    writeback_store.save_run(
        state, jid,
        {"job_id": jid, "game_dir": str(tmp_path / "game"), "written": 3},
        [],
    )
    assert writeback_store.load_analysis(state, jid) is None
    with pytest.raises(ValueError, match="旧版回写快照"):
        writeback_agent.apply_writeback_action(
            ctx=SimpleNamespace(state_dir=state),
            extraction_id=jid,
            action=stale_action,
            confirm=True,
        )
