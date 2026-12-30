"""Step C-1 回归测试：提取/回写离线运维命令与 `ptz doctor` 全槽位路由体检。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from paratranz_agent.cli import app
from paratranz_agent.server import writeback_store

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
