from __future__ import annotations

import json

import pytest
import typer
from typer.testing import CliRunner

from paratranz_agent.cli_settings import settings_app
from paratranz_agent.server.settings import RuntimeSettings, SettingsStore


@pytest.fixture
def invoke(monkeypatch, tmp_path):
    for key in ("PTZ_PROJECT_ID", "PTZ_API_TOKEN", "PARATRANZ_TOKEN", "PTZ_LLM_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PTZ_STATE_DIR", str(tmp_path / "state"))
    root = typer.Typer()
    root.add_typer(settings_app, name="settings")

    def run(*args):
        return CliRunner().invoke(root, ["settings", *args])

    return run


def test_init_creates_shared_template_without_environment_credentials(invoke, monkeypatch, tmp_path):
    for key in ("PTZ_API_TOKEN", "PARATRANZ_TOKEN", "PTZ_LLM_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, f"fake-value-{key}")
    monkeypatch.setenv("PTZ_PROJECT_ID", "999")
    result = invoke("init", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["ok"] is True
    path = tmp_path / "state" / "settings.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["project_id"] == 0
    assert data["base_url"] == "https://paratranz.cn/api"
    assert data["token"] == data["llm_key"] == ""
    assert all(not provider["api_key"] for provider in data["providers"])
    assert "fake-value-" not in path.read_text(encoding="utf-8") + result.output


def test_init_no_overwrite_and_force_resets_existing_settings(invoke, tmp_path):
    path = tmp_path / "自定义 配置" / "settings.json"
    old = '{"token":"fixture-only", "project_id":51}'
    path.parent.mkdir()
    path.write_text(old, encoding="utf-8")
    result = invoke("init", "--out", str(path), "--json")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["ok"] is False
    assert path.read_text(encoding="utf-8") == old

    result = invoke("init", "--out", str(path), "--project-id", "52", "--base-url",
                    "http://127.0.0.1:8787/api", "--force", "--json")
    assert result.exit_code == 0, result.output
    data = SettingsStore(path, readonly=True).load()
    assert data.project_id == 52
    assert data.base_url == "http://127.0.0.1:8787/api"
    assert not data.token
    assert path.with_suffix(".json.bak").read_text(encoding="utf-8") == old
    assert "fixture-only" not in result.output


@pytest.mark.parametrize("option,value", [
    ("--project-id", "-1"),
    ("--project-id", "not-a-number"),
    ("--base-url", "https://user:fixture-only@example.invalid/api"),
    ("--base-url", "https://example.invalid/api?key=fixture-only"),
])
def test_init_invalid_argument_is_json_and_creates_no_state(invoke, tmp_path, option, value):
    result = invoke("init", option, value, "--json")
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["ok"] is False
    assert "fixture-only" not in result.output
    assert not (tmp_path / "state").exists()


def test_init_write_failure_returns_one(invoke, tmp_path):
    parent = tmp_path / "not-a-directory"
    parent.write_text("", encoding="utf-8")
    result = invoke("init", "--out", str(parent / "settings.json"), "--json")
    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["ok"] is False


def test_show_default_reads_settings_under_ptz_state_dir(invoke):
    created = invoke("init", "--project-id", "72", "--json")
    assert created.exit_code == 0, created.output
    result = invoke("show", "--json")
    assert result.exit_code == 0, result.output
    shown = json.loads(result.stdout)
    assert shown["path"] == json.loads(created.stdout)["path"]
    assert shown["settings"]["project_id"] == 72


@pytest.mark.parametrize("json_mode", [True, False])
def test_show_redacts_credentials_and_leaves_config_unchanged(invoke, tmp_path, json_mode):
    path = tmp_path / "custom.json"
    before = json.dumps({
        "project_id": 51,
        "token": "t0!",
        "llm_key": "legacy-fixture-8888",
        "base_url": "https://fixture-user:fixture-pass@example.invalid/api?auth=query-fixture",
        "providers": [{
            "id": "source", "api_key": "provider-fixture-1111", "note": "copy t0! here",
            "proxy": "socks5://proxy-user:proxy-password@proxy.invalid:1080",
            "headers": {"X-Example": "header-fixture-2222"},
            "models": [{"id": "model", "extra_params": {"access_token": "nested-fixture-3333"}}],
        }],
    })
    path.write_text(before, encoding="utf-8")
    result = invoke("show", "--config", str(path), *(["--json"] if json_mode else []))
    assert result.exit_code == 0, result.output
    output = json.loads(result.stdout)
    assert output["ok"] and output["settings"]["project_id"] == 51
    assert output["settings"]["has_token"] is True
    assert output["settings"]["base_url"] == "https://example.invalid/api"
    assert output["settings"]["providers"][0]["has_key"] is True
    for secret in ("t0!", "8888", "1111", "2222", "3333", "fixture-user", "fixture-pass",
                   "proxy-user", "proxy-password", "query-fixture"):
        assert secret not in result.output
    assert path.read_text(encoding="utf-8") == before
    assert not path.with_suffix(".json.bak").exists()


@pytest.mark.parametrize("contents", [None, '{"token":"fixture-only",', '{"providers":[{"api_key":"fixture-only"}]}'])
def test_show_fails_safely_without_creating_or_restoring(invoke, tmp_path, contents):
    path = tmp_path / "missing-state" / "settings.json"
    if contents is not None:
        path.parent.mkdir()
        path.write_text(contents, encoding="utf-8")
        path.with_suffix(".json.bak").write_text("{}", encoding="utf-8")
    result = invoke("show", "--config", str(path), "--json")
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["ok"] is False
    assert "fixture-only" not in result.output
    if contents is None:
        assert not path.parent.exists()
    else:
        assert path.read_text(encoding="utf-8") == contents


def test_validate_checks_conversion_and_reports_five_routes(invoke, monkeypatch, tmp_path):
    path = tmp_path / "custom.json"
    path.write_text(json.dumps({
        "project_id": 51,
        "providers": [{"id": "source", "api_key": "fixture-auth-value", "models": [{"id": "model"}]}],
        "routing": {"default": "source::model", "by_tool": {"review": "absent::model"}},
    }), encoding="utf-8-sig")
    before = path.read_bytes()
    converted = []
    to_agent_config = RuntimeSettings.to_agent_config

    def check_conversion(self, base_dir):
        converted.append(base_dir)
        return to_agent_config(self, base_dir)

    monkeypatch.setattr(RuntimeSettings, "to_agent_config", check_conversion)
    result = invoke("validate", "--config", str(path), "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["ok"] is True
    assert data["path"] == str(path)
    assert data["project_id"] == 51
    assert data["providers_count"] == 1
    assert [r["slot"] for r in data["routes"]] == ["translate", "review", "blocked_review", "glossary", "styleguide"]
    for route in data["routes"]:
        is_review = route["slot"] == "review"
        assert route["ok"] is not is_review
        assert route["reason"] == ("missing" if is_review else "ok")
        assert route["configured"] == ("absent::model" if is_review else "source::model")
        assert route["resolved"] == (None if is_review else "source::model")
    assert converted == [path.parent]
    assert path.read_bytes() == before
    assert not path.with_suffix(".json.bak").exists()


def test_validate_reads_default_path_without_merging_environment(invoke, monkeypatch):
    created = invoke("init", "--json")
    assert created.exit_code == 0, created.output
    monkeypatch.setenv("PTZ_PROJECT_ID", "99")
    monkeypatch.setenv("PTZ_API_TOKEN", "fixture-platform-secret")
    monkeypatch.setenv("PTZ_LLM_API_KEY", "fixture-model-secret")
    result = invoke("validate", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["project_id"] == data["providers_count"] == 0
    assert all(not route["ok"] and route["reason"] == "none" for route in data["routes"])
    assert "fixture-" not in result.output


@pytest.mark.parametrize("payload", [
    {"unknown-fixture-secret": "fixture-value"},
    {"providers": [{"id": "source", "unknown-fixture-secret": True}]},
    {"providers": [{"id": "source", "models": [{"id": "model", "unknown-fixture-secret": True}]}]},
    {"routing": {"unknown-fixture-secret": True}},
    {"prompts": {"unknown-fixture-secret": True}},
    {"project_id": "fixture-value"},
    {"project_id": "51"},
    {"project_id": True},
    {"project_id": -1},
    {"blocked_mode": "fixture-invalid-mode"},
    {"writeback_min_stage": 2},
    {"routing": {"default_effort": "fixture-invalid-effort"}},
    {"routing": {"effort_by_tool": {"translate": "fixture-invalid-effort"}}},
    {"providers": [{"id": "source", "headers": {"Authorization": ["fixture-value"]}}]},
    ["fixture-value"],
])
def test_validate_rejects_unknown_fields_and_invalid_values(invoke, tmp_path, payload):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = path.read_bytes()
    result = invoke("validate", "--config", str(path), "--json")
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["ok"] is False
    assert "fixture" not in result.output
    assert path.read_bytes() == before


@pytest.mark.parametrize("contents", [
    None,
    '{"token":"fixture-bad-json",',
    '{"token":"fixture-first", "token":"fixture-duplicate"}',
    '{"llm_timeout":NaN}',
    '{"llm_timeout":1e999}',
])
def test_validate_does_not_create_or_restore_files(invoke, tmp_path, contents):
    path = tmp_path / "absent" / "settings.json"
    if contents is not None:
        path.parent.mkdir()
        path.write_text(contents, encoding="utf-8")
        path.with_suffix(".json.bak").write_text("{}", encoding="utf-8")
    result = invoke("validate", "--config", str(path), "--json")
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["ok"] is False
    assert "fixture" not in result.output
    if contents is None:
        assert not path.parent.exists()
    else:
        assert path.read_text(encoding="utf-8") == contents


@pytest.mark.parametrize("json_mode", [True, False])
def test_validate_redacts_successful_summary(invoke, tmp_path, json_mode):
    path = tmp_path / "file-token-fixture" / "settings.json"
    path.parent.mkdir()
    path.write_text(json.dumps({
        "token": "file-token-fixture",
        "providers": [{"id": "provider-key-fixture", "api_key": "provider-key-fixture",
                       "headers": {"X-Example": "h!"}, "models": [{"id": "model-h!"}]}],
        "routing": {"default": "provider-key-fixture::model-h!"},
    }), encoding="utf-8")
    result = invoke("validate", "--config", str(path), *(["--json"] if json_mode else []))
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["ok"] and data["providers_count"] == 1
    assert all(r["ok"] and "***REDACTED***" in r["resolved"] for r in data["routes"])
    for secret in ("file-token-fixture", "provider-key-fixture", "h!"):
        assert secret not in result.output


def test_validate_reports_conversion_failure_without_raw_error(invoke, monkeypatch, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{}", encoding="utf-8")

    def fail_conversion(self, base_dir):
        raise ValueError("fixture-conversion-secret")

    monkeypatch.setattr(RuntimeSettings, "to_agent_config", fail_conversion)
    result = invoke("validate", "--config", str(path), "--json")
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["ok"] is False
    assert "fixture-conversion-secret" not in result.output


@pytest.mark.parametrize("payload", [
    {"base_url": "not a URL"},
    {"base_url": ""},
    {"base_url": "https://user:fixture-pass@example.invalid/api"},
    {"base_url": "https://example.invalid/api?token=fixture-query"},
    {"llm_base_url": "not a URL"},
    {"providers": [{"id": "p1", "base_url": "not a URL", "models": [{"id": "m1"}]}]},
    {"providers": [{"id": "p1", "base_url": "ftp://example.invalid/v1", "models": [{"id": "m1"}]}]},
])
def test_validate_rejects_invalid_base_urls(invoke, tmp_path, payload):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    result = invoke("validate", "--config", str(path), "--json")
    assert result.exit_code == 2, result.output
    assert json.loads(result.stdout)["ok"] is False
    assert "fixture-" not in result.output


def test_mounted_ptz_settings_init_show_validate(tmp_path):
    from typer.testing import CliRunner
    from paratranz_agent.cli import app as root_app

    runner = CliRunner()
    path = tmp_path / "settings.json"
    r1 = runner.invoke(root_app, ["settings", "init", "--out", str(path), "--project-id", "6896", "--json"])
    assert r1.exit_code == 0, r1.output
    assert json.loads(r1.stdout)["ok"] is True

    r2 = runner.invoke(root_app, ["settings", "show", "--config", str(path), "--json"])
    assert r2.exit_code == 0, r2.output
    assert json.loads(r2.stdout)["settings"]["project_id"] == 6896

    r3 = runner.invoke(root_app, ["settings", "validate", "--config", str(path), "--json"])
    assert r3.exit_code == 0, r3.output
    data = json.loads(r3.stdout)
    assert data["ok"] is True and data["project_id"] == 6896 and len(data["routes"]) == 5

