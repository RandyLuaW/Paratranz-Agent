"""Harness 可在只装基础依赖的环境运行这些测试。"""
import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from paratranz_agent.cli import app


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("PTZ_STATE_DIR", "PTZ_API_TOKEN", "PARATRANZ_TOKEN", "OPENAI_API_KEY",
                 "PTZ_LLM_API_KEY", "PTZ_PROJECT_ID"):
        monkeypatch.delenv(name, raising=False)
    Path("config").mkdir()
    Path("config/agent.yaml").write_text("state_dir: ../state\n", encoding="utf-8")
    root = Path("原始 游戏")
    for folder, text in (("a", "Open"), ("b", "Close")):
        menu = root / folder / "menu.json"
        menu.parent.mkdir(parents=True)
        menu.write_text(json.dumps({"label": text, "action": "go"}), encoding="utf-8")
    Path("rules.json").write_text('{"include_patterns":["label"]}', encoding="utf-8")
    return ["extract", "generic-json", str(root), "--opt", "rules=rules.json",
            "--opt", "key_format=pointer"]


def cli(*args, code=0):
    result = CliRunner().invoke(app, [*args, "--json"])
    assert result.exit_code == code, (result.output, result.exception)
    return json.loads(result.stdout)


def test_web_dependencies_are_lazy():
    script = """
import sys
from paratranz_agent.cli import app
from paratranz_agent.server.extraction import execute_version_sync
from paratranz_agent.writeback import run_writeback
assert not {'fastapi', 'starlette', 'uvicorn', 'paratranz_agent.server.app'} & sys.modules.keys()
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_preview_and_consent(project):
    listing = cli("extractors")
    assert "generic-json" in {item["id"] for item in listing["extractors"]}
    assert cli(*project)["dry_run"]
    assert cli(*project, "--accept-risk")["dry_run"]
    assert "--accept-risk" in cli(*project, "--yes", code=2)["error"]
    assert not cli(*project, "--opt", "rules=rules.json", code=2)["ok"]
    assert not cli(*project, "--opt", "invalid", code=2)["ok"]
    assert not Path("state").exists()


def test_roundtrip(project):
    result = cli(*project, "--yes", "--accept-risk")
    jid = result["extraction_id"]
    assert result["stats"]["total"] == 2
    assert cli("validate-extraction", jid)["stats"]["unique_keys"] == 2
    sync = ["sync-extraction", jid, "--path", "example", "--mock"]
    plan = cli(*sync)
    assert plan["dry_run"] and plan["totals"]["files_create"] == 2
    assert cli(*sync, "--yes")["applied"]["files_created"] == 2
    platform = Path("state/fake_platform.json")
    data = json.loads(platform.read_text(encoding="utf-8"))
    for row in data["strings"]:
        if row["key"] == "a/menu.json::/label":
            row.update(translation="打开", stage=2)
        elif row["key"] == "b/menu.json::/label":
            row.update(translation="关闭", stage=3)
    platform.write_text(json.dumps(data), encoding="utf-8")
    write = ["writeback", jid, "--mock", "--out-dir", "成品"]
    preview = cli(*write)
    assert preview["ok"] and preview["dry_run"] and not Path("成品").exists()
    report = cli(*write, "--yes")
    assert report["ok"] and report["written"] == 1
    assert json.loads(Path("成品/a/menu.json").read_text("utf-8"))["label"] == "Open"
    assert json.loads(Path("成品/b/menu.json").read_text("utf-8")) == {"label": "关闭", "action": "go"}
    assert "Close" in Path("原始 游戏/b/menu.json").read_text("utf-8")


@pytest.mark.parametrize("fault", ["empty", "repeated", "short"])
def test_writeback_rejects_incomplete_concurrent_pages(project, monkeypatch, fault):
    from paratranz_agent.client import ParaTranzClient
    from paratranz_agent.models import StringItem

    jid = cli(*project, "--yes", "--accept-risk")["extraction_id"]

    def page(self, *, page, **kwargs):
        row = StringItem(id=1, key="a/menu.json::/label", original="Open", translation="打开", stage=3)
        if page == 1 or fault == "repeated":
            rows = [row]
        elif fault == "short":
            rows = [row.model_copy(update={"id": 2, "key": "other.json::/label"})]
        else:
            rows = []
        return rows, {"page": page, "pageCount": 2, "rowCount": 3}

    monkeypatch.setattr(ParaTranzClient, "page_strings", page)
    report = cli("writeback", jid, "--mock", "--out-dir", "成品", "--yes", code=2)
    assert not report["ok"] and "结果不完整" in report["error"]
    assert not Path("成品").exists()


def test_writeback_report_failure_exits_nonzero(project, monkeypatch):
    from paratranz_agent import writeback
    from paratranz_agent.writeback.pipeline import WritebackReport

    def fail(**kwargs):
        return WritebackReport(job_id="test", failed_files=1, errors=["文件写入失败"])

    monkeypatch.setattr(writeback, "run_writeback", fail)
    report = cli("writeback", "test", "--mock", "--yes", code=1)
    assert not report["ok"] and report["failed_files"] == 1


def test_incomplete_record_cannot_sync_or_write(project):
    jid = cli(*project, "--yes", "--accept-risk")["extraction_id"]
    src = Path("state/extractions") / jid / "entries.jsonl"
    first = src.read_text("utf-8").splitlines()[0] + "\n"
    src.write_text(first * 2, encoding="utf-8")
    assert cli("validate-extraction", jid, code=1)["errors"][0]["rule"] == "dup_key"
    for content in (first, first + "invalid\n"):
        src.write_text(content, encoding="utf-8")
        assert not cli("validate-extraction", jid, code=2)["ok"]
        assert not cli("sync-extraction", jid, "--mock", code=1)["ok"]
        assert not cli("writeback", jid, "--mock", code=2)["ok"]


def test_state_cannot_pollute_game(project, monkeypatch):
    monkeypatch.setenv("PTZ_STATE_DIR", str(Path("原始 游戏/state").resolve()))
    assert not cli(*project, "--yes", "--accept-risk", code=2)["ok"]
    assert not Path("原始 游戏/state").exists()


def test_machine_readable_config_errors(project):
    for cmd in ("validate-extraction", "sync-extraction", "writeback"):
        assert not cli(cmd, "missing", "--config", "missing.yaml", code=2)["ok"]
    for cmd in ("sync-extraction", "writeback"):
        assert not cli(cmd, "missing", code=2)["ok"]
