"""Exercise shared settings through the CLI with fake platform and provider transport."""
import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from fake_llm import FakeLLM
from paratranz_agent.cli import app
from paratranz_agent.pipelines.translate import TranslatePipeline
from paratranz_agent.project_memory import ProjectMemory


@pytest.fixture
def shared(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "shared state 项目"
    state.mkdir()
    monkeypatch.setenv("PTZ_STATE_DIR", str(state))
    monkeypatch.setenv("PTZ_PROJECT_ID", "99999")
    monkeypatch.setenv("PTZ_LLM_MODEL", "legacy-env-model")
    monkeypatch.setenv("PTZ_LLM_BASE", "https://legacy-env.invalid/v1")
    config = state / "settings.json"
    config.write_text(json.dumps({
        "project_id": 123,
        "token": "test-platform-token",
        "per_run_limit": 1,
        "dry_run": False,
        "prompts": {"prefix": "项目提示词标记"},
        "routing": {"default": "primary::default-model", "by_tool": {"translate": "primary::test-mt"},
                    "fallback": ["backup::test-backup"]},
        "providers": [
            {"id": "primary", "api_key": "test-primary-key", "base_url": "https://provider.invalid/v1",
             "headers": {"X-Test": "test-extra-secret"}, "max_retries": 0,
             "models": [{"id": "default-model"}, {"id": "test-mt"}]},
            {"id": "backup", "api_key": "test-backup-key", "base_url": "https://backup.invalid/v1",
             "max_retries": 0, "models": [{"id": "test-backup"}]},
        ],
    }), encoding="utf-8-sig")
    return config


@pytest.fixture
def provider(monkeypatch):
    requests = []
    failures = set()
    client = httpx.Client

    def reply(request):
        body = json.loads(request.content)
        requests.append((request, body))
        if body["model"] in failures:
            return httpx.Response(403, text="provider rejected test-extra-secret")
        content = FakeLLM().chat(body["messages"])
        return httpx.Response(200, json={
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 60},
        })

    def client_with_transport(*args, **kwargs):
        if str(kwargs.get("base_url", "")) in {"https://provider.invalid/v1", "https://backup.invalid/v1"}:
            kwargs["transport"] = httpx.MockTransport(reply)
        else:
            assert isinstance(kwargs.get("transport"), httpx.MockTransport), "unexpected network client"
        return client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", client_with_transport)
    return requests, failures


def invoke(*args, code=0, mock=True):
    result = CliRunner().invoke(app, [*args, "--json", *(["--mock"] if mock else [])])
    assert result.exit_code == code, (result.stdout, result.exception)
    data = json.loads(result.stdout)
    assert data["ok"] == (code == 0)
    return data


def test_project_memory_uses_readonly_shared_config(shared, provider):
    original = shared.read_bytes()
    result = invoke("project-memory", mock=False)
    assert result["project_id"] == 123
    directory = shared.parent / "projects" / "123"
    assert Path(result["memory"]) == directory / "PROJECT_MEMORY.md"
    notes = Path(result["notes"])
    notes.write_text("人工交接说明", encoding="utf-8")
    assert invoke("project-memory", "--config", str(shared), mock=False) == result
    assert notes.read_text(encoding="utf-8") == "人工交接说明"
    assert not provider[0]
    assert not (shared.parent / "agent.db").exists()
    assert shared.read_bytes() == original


def test_invalid_shared_config_does_not_fall_back_or_recover(shared):
    shared.with_suffix(".json.bak").write_bytes(shared.read_bytes())
    Path("config").mkdir()
    Path("config/agent.yaml").write_text("project: {id: 123}", encoding="utf-8")
    shared.write_text("{", encoding="utf-8")
    invoke("project-memory", code=2, mock=False)
    assert shared.read_text(encoding="utf-8") == "{"
    assert not (shared.parent / "projects").exists()
    assert invoke("project-memory", "--config", "config/agent.yaml", mock=False)["project_id"] == 99999


def test_shared_translation_preview_and_write(shared, provider):
    requests, _ = provider
    args = ("translate", "--file", "www/quest")
    preview = invoke(*args)
    assert preview["limit"] == 1 and preview["project_id"] == 6896
    assert preview["dry_run"] and preview["would_write"] == 1 and preview["written"] == 0
    assert preview["terms_status"] == "ok"
    assert preview["model_route"] == "primary::test-mt → backup::test-backup"
    assert preview["usage"]["calls"] == 1 and preview["usage"]["tokens"] == 180
    assert requests[0][1]["model"] == "test-mt"
    assert requests[0][0].headers["X-Test"] == "test-extra-secret"
    assert any("项目提示词标记" in m["content"] for m in requests[0][1]["messages"])
    state = shared.parent / "mock"
    memory = Path(preview["memory"])
    assert memory.parent == state / "projects" / "6896"
    platform = state / "fake_platform.json"
    assert not any(call.startswith("PUT ") for call in json.loads(platform.read_bytes())["calls"])
    notes = memory.with_name("NOTES.md")
    notes.write_text("保留手工说明", encoding="utf-8")

    committed = invoke(*args, "--limit", "2", "--yes")
    assert not committed["dry_run"] and committed["limit"] == 2 and committed["written"] == 2
    assert committed["usage"]["tokens"] == 180
    assert {x["job"] for x in invoke("history", "--pipeline", "translate")["items"]} == {committed["job_id"]}
    snapshot = memory.read_text(encoding="utf-8")
    assert committed["job_id"] in snapshot and preview["job_id"] not in snapshot
    assert notes.read_text(encoding="utf-8") == "保留手工说明"
    for raw in ("test-primary-key", "test-extra-secret", "test-platform-token"):
        assert raw not in snapshot and raw not in json.dumps(committed)


def test_translation_budget_stop_and_fallback_accounting(shared, provider):
    requests, failures = provider
    failures.add("test-mt")
    result = invoke("translate")
    assert [body["model"] for _, body in requests] == ["test-mt", "test-backup"]
    usage = invoke("usage")["summary"]
    assert any(row["model"] == "test-backup" and row["tokens"] == 180 for row in usage["by_model"])
    log = next((shared.parent / "mock" / "logs").glob("agent-*.log")).read_text(encoding="utf-8")
    assert f"model [{result['job_id']}]" in log and "test-extra-secret" not in log
    platform = shared.parent / "mock" / "fake_platform.json"
    before = platform.read_bytes()

    data = json.loads(shared.read_text(encoding="utf-8-sig"))
    data["budget"] = {"daily": {"max_tokens": 180, "action": "stop"}}
    shared.write_text(json.dumps(data), encoding="utf-8")
    stopped = invoke("translate", "--yes", code=1)
    assert stopped["error_kind"] == "BudgetExceeded" and stopped["usage"]["calls"] == 0
    assert len(requests) == 2 and platform.read_bytes() == before


def test_bad_explicit_route_does_not_use_fallback(shared, provider):
    data = json.loads(shared.read_text(encoding="utf-8-sig"))
    data["routing"]["by_tool"]["translate"] = "primary::missing-model"
    shared.write_text(json.dumps(data), encoding="utf-8")
    failure = invoke("translate", "--yes", code=1)
    assert failure["error_kind"] == "LLMNotConfigured"
    assert "primary::missing-model" in failure["error"]
    assert not provider[0]


def test_translation_checks_budget_between_batches(shared, provider):
    data = json.loads(shared.read_text(encoding="utf-8-sig"))
    data["batch_size"] = 1
    data["providers"][0]["concurrency"] = 1
    data["budget"] = {"per_job": {"max_tokens": 180, "action": "stop"}}
    shared.write_text(json.dumps(data), encoding="utf-8")
    result = invoke("translate", "--limit", "3", code=1)
    assert result["budget_stopped"] and result["error_kind"] == "BudgetExceeded"
    assert len(provider[0]) == 1 and result["usage"]["tokens"] == 180
    assert result["written"] == 0


def test_handoff_failure_preserves_committed_count(shared, provider, monkeypatch):
    record = ProjectMemory.record

    def fail_on_finish(self, task=None):
        if task and task.get("stats", {}).get("written"):
            raise OSError("test handoff update failure")
        record(self, task)

    monkeypatch.setattr(ProjectMemory, "record", fail_on_finish)
    result = invoke("translate", "--yes", code=1)
    assert result["written"] == 1 and result["error_kind"] == "HandoffWriteFailed"
    assert result["handoff_updated"] is False
    assert "运行中或已中断" in Path(result["memory"]).read_text(encoding="utf-8")
    assert invoke("history", "--pipeline", "translate")["items"][0]["job"] == result["job_id"]


def test_watch_stops_after_translation_interrupt(shared, provider, monkeypatch):
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    def unexpected_sleep(*args, **kwargs):
        pytest.fail("watch continued after Ctrl+C")

    monkeypatch.setattr(TranslatePipeline, "run", interrupt)
    monkeypatch.setattr("time.sleep", unexpected_sleep)
    cli = CliRunner().invoke(app, ["watch", "--mock", "--json"])
    assert cli.exit_code == 0, (cli.stdout, cli.exception)
    summary = json.loads(cli.stdout)["round"]["actions"]["translate"]
    assert not summary["ok"] and summary["error_kind"] == "KeyboardInterrupt"
    assert "待检查" in Path(summary["memory"]).read_text(encoding="utf-8")
