"""Agent 中台动态上下文窗口（联动 ModelCfg.context_window + 实测 prompt_tokens）、
单轮步数放宽（默认 80 / 支持 0 不限）与重复死循环熔断器回归测试。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from fastapi.testclient import TestClient

from paratranz_agent.config import LLMCfg
from paratranz_agent.llm import BaseLLM, OpenAICompatLLM, ToolCall, ToolTurn
from paratranz_agent.server.app import create_app
from paratranz_agent.server.hub.context import (
    ARTIFACT_THRESHOLD_CHARS,
    KEEP_RECENT_TOOL_RESULTS,
    build_context_window,
    infer_model_context_window,
)


class _ScriptedUsageLLM(BaseLLM):
    """支持预设 prompt_tokens 与多步工具调用的测试模型。"""

    name = "scripted-usage"

    def __init__(self, turns: list[ToolTurn]) -> None:
        super().__init__()
        self._turns = list(turns)
        self.calls = 0

    def chat(self, messages: Sequence[dict], **kw: Any) -> str:
        return "ok"

    def chat_tools(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        **kw: Any,
    ) -> ToolTurn:
        self.calls += 1
        if self._turns:
            return self._turns.pop(0)
        return ToolTurn(content="全部完成。", tool_calls=[], protocol="native")


def test_infer_model_context_window_and_expanded_defaults() -> None:
    # 放宽后的工具输出与微压缩常量
    assert ARTIFACT_THRESHOLD_CHARS >= 24_000
    assert KEEP_RECENT_TOOL_RESULTS >= 10

    # 用户显式配置 context_window 永远最高优先级
    assert infer_model_context_window("deepseek-chat", 1_000_000) == (1_000_000, "model_cfg")
    assert infer_model_context_window("custom-model", 262_144) == (262_144, "model_cfg")

    # 显式后缀优先于家族默认
    assert infer_model_context_window("qwen4-35b-a3b-1m", 0) == (1_000_000, "inferred")
    assert infer_model_context_window("my-model-256k", 0) == (256_000, "inferred")

    # 常见主流模型家族基线
    assert infer_model_context_window("gemini-2.5-pro", 0) == (1_000_000, "inferred")
    assert infer_model_context_window("gpt-4.1", 0) == (1_000_000, "inferred")
    assert infer_model_context_window("gpt-5", 0) == (400_000, "inferred")
    assert infer_model_context_window("claude-sonnet-4-5", 0) == (200_000, "inferred")
    assert infer_model_context_window("deepseek-reasoner", 0) == (128_000, "inferred")

    # 未知模型回落 128K 现代默认基线
    assert infer_model_context_window("mystery-llm", 0) == (128_000, "default")


def test_hub_dynamic_context_window_tracks_model_switch_and_measured_tokens(
    tmp_path: Path, monkeypatch
) -> None:
    """中台动态消费 ModelCfg.context_window（如 1M），切模型即时刷新窗口，并优先采用实测 prompt_tokens。"""
    app = create_app(state_dir=tmp_path / "state", mock=True)
    llm = _ScriptedUsageLLM([
        ToolTurn(
            content="已完成第一轮分析。",
            tool_calls=[],
            protocol="native",
            prompt_tokens=18_500,
            completion_tokens=420,
            cached_tokens=8000,
        )
    ])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda *a, **kw: llm)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        c.post(
            "/api/providers",
            json={"id": "p1", "name": "源1", "base_url": "http://127.0.0.1:9911/v1", "api_key": "sk-test-1234"},
        )
        c.post("/api/providers/p1/models", json={"id": "ds-128k", "context_window": 128_000, "enabled": True})
        c.post("/api/providers/p1/models", json={"id": "big-1m", "context_window": 1_000_000, "enabled": True})
        c.put("/api/routing", json={"default": "p1::ds-128k"})

        sid = c.post("/api/hub/sessions", json={"title": "窗口联动"}).json()["session"]["id"]

        # 初始按 ds-128k 的 128K 窗口计算（软预算 75% = 96K）
        det1 = c.get(f"/api/hub/sessions/{sid}").json()
        assert det1["context"]["context_window_tokens"] == 128_000
        assert det1["context"]["window_source"] == "model_cfg"
        assert det1["context"]["soft_budget_tokens"] == 96_000

        # 快速切换到 1M 模型：PATCH 立即返回刷新后的 1M 上下文预算（软预算 750K）
        sw = c.patch(f"/api/hub/sessions/{sid}", json={"model_ref": "p1::big-1m"})
        assert sw.status_code == 200
        ctx_1m = sw.json()["context"]
        assert ctx_1m["context_window_tokens"] == 1_000_000
        assert ctx_1m["soft_budget_tokens"] == 750_000

        # 发一轮消息：写入真实 prompt_tokens=18500，后续遥测优先展示实测 token
        r = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "检查项目状态", "sync": True})
        assert r.status_code == 200
        ctx_after = c.get(f"/api/hub/sessions/{sid}/context").json()["context"]
        assert ctx_after["tokens_measured"] is True
        assert ctx_after["measured_prompt_tokens"] == 18_500
        assert ctx_after["display_tokens"] >= 18_500

        # 验证压缩后旧的 last_usage 不再误复用
        comp = c.post(f"/api/hub/sessions/{sid}/compact").json()
        assert comp["compacted"] is True
        assert comp["context"]["tokens_measured"] is False
        assert comp["context"]["display_tokens"] == comp["context"]["est_tokens"]


def test_hub_max_steps_default_unlimited_and_validation(tmp_path: Path, monkeypatch) -> None:
    """默认 80 步；设置页允许 0（不限）与 2~300，拒绝 1 与 301；设为 0 时可连跑 >24 步不打断。"""
    app = create_app(state_dir=tmp_path / "state", mock=True)

    # 构造 28 步不重复的工具调用（参数每次递增，不会触发死循环熔断），第 29 步结束
    turns = [
        ToolTurn(
            content="",
            tool_calls=[ToolCall(id=f"c_{i}", name="list_jobs", arguments={"limit": i})],
        )
        for i in range(1, 29)
    ] + [ToolTurn(content="28 步长链条全部顺利完成。", tool_calls=[])]
    llm = _ScriptedUsageLLM(turns)
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda *a, **kw: llm)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        info = c.get("/api/hub/info").json()
        assert info["max_steps"] == 80

        # 校验边界：1 与 301 被拒，0 与 200 通过
        assert c.put("/api/settings", json={"hub_max_steps": 1}).status_code == 400
        assert c.put("/api/settings", json={"hub_max_steps": 301}).status_code == 422
        assert c.put("/api/settings", json={"hub_max_steps": 200}).status_code == 200
        assert c.put("/api/settings", json={"hub_max_steps": 0}).status_code == 200
        assert c.get("/api/hub/info").json()["max_steps"] == 0

        sid = c.post("/api/hub/sessions", json={"title": "不限步数测试"}).json()["session"]["id"]
        res = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "跑满 28 步", "sync": True})
        assert res.status_code == 200
        assert llm.calls == 29
        assert "28 步长链条全部顺利完成" in res.json()["messages"][-1]["content"]


def test_hub_doom_loop_breaker_stops_repeated_failures_and_repeats(tmp_path: Path, monkeypatch) -> None:
    """死循环熔断器：连续 3 步相同参数工具失败立刻熔断，连续 4 步相同无进展调用也熔断。"""
    app = create_app(state_dir=tmp_path / "state", mock=True)

    # 场景 1：连续调用不存在的工具（均失败），第 3 步必须熔断，绝不跑到 80 步
    fail_turns = [
        ToolTurn(
            content="",
            tool_calls=[ToolCall(id=f"f_{i}", name="nonexistent_tool", arguments={"x": 1})],
        )
        for i in range(10)
    ]
    llm_fail = _ScriptedUsageLLM(fail_turns)
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda *a, **kw: llm_fail)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        c.put("/api/settings", json={"hub_max_steps": 0})
        sid = c.post("/api/hub/sessions", json={"title": "失败死循环"}).json()["session"]["id"]
        r1 = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "测试熔断", "sync": True})
        assert r1.status_code == 200
        assert llm_fail.calls == 3
        last1 = r1.json()["messages"][-1]
        assert last1["meta"].get("doom_loop") is True
        assert last1["meta"].get("exclude_from_llm") is True
        assert "检测到重复循环" in last1["content"]

        # 场景 2：连续 4 步调用成功但参数完全一致的无进展重复，第 4 步熔断
        repeat_turns = [
            ToolTurn(
                content="",
                tool_calls=[ToolCall(id=f"r_{i}", name="list_jobs", arguments={"limit": 5})],
            )
            for i in range(10)
        ]
        llm_rep = _ScriptedUsageLLM(repeat_turns)
        monkeypatch.setattr(app.state.ctx, "llm_for", lambda *a, **kw: llm_rep)
        sid2 = c.post("/api/hub/sessions", json={"title": "无进展死循环"}).json()["session"]["id"]
        r2 = c.post(f"/api/hub/sessions/{sid2}/messages", json={"text": "测试无进展熔断", "sync": True})
        assert r2.status_code == 200
        assert llm_rep.calls == 4
        assert r2.json()["messages"][-1]["meta"].get("doom_loop") is True


def test_openai_compat_populates_tool_turn_usage_via_tls(monkeypatch) -> None:
    """OpenAICompatLLM._post_message 的实测 usage 经线程局部存储安全写入 ToolTurn。"""
    llm = OpenAICompatLLM(LLMCfg(base_url="http://127.0.0.1:9999/v1", model="m1", api_key="sk-test"))

    def _fake_post(body: dict[str, Any], *, allow_tools_fallback: bool = False, allow_effort_fallback: bool = False) -> dict[str, Any]:
        llm._tls.last_usage = (4200, 180, 1000)
        return {"role": "assistant", "content": "ok"}

    monkeypatch.setattr(llm, "_post_message", _fake_post)
    tools = [{"type": "function", "function": {"name": "list_jobs", "description": "x", "parameters": {"type": "object", "properties": {}}}}]
    turn = llm.chat_tools([{"role": "user", "content": "hi"}], tools)
    assert turn.prompt_tokens == 4200
    assert turn.completion_tokens == 180
    assert turn.cached_tokens == 1000
    llm.close()

    # build_context_window 校验显式 1M 窗口不会在 100K 字符时触发自动压缩
    built = build_context_window(
        sess={"id": "s", "summary": "", "extra": {}},
        raw_msgs=[
            {"id": 1, "role": "user", "content": "A" * 50_000, "tool_calls": [], "meta": {}},
            {"id": 2, "role": "assistant", "content": "ok", "tool_calls": [], "meta": {}},
            {"id": 3, "role": "user", "content": "B" * 50_000, "tool_calls": [], "meta": {}},
        ],
        system_prompt="SYS",
        context_window_tokens=1_000_000,
        window_source="model_cfg",
    )
    assert built.stats.context_window_tokens == 1_000_000
    assert built.stats.soft_budget_tokens == 750_000
    assert built.stats.needs_auto_compact is False


def test_web_sandbox_and_quota_exhausted_auto_fallback_and_json_guard(monkeypatch) -> None:
    """网页逆向云端沙箱（/home/bard、Workspace）与上游工具额度耗尽均自动切 JSON 协议；JSON 模式仍泄露则标 malformed。"""
    import json

    from paratranz_agent.llm import _chat_tools_via_json, _detect_upstream_tool_anomaly

    sandbox_reply = (
        "```python?code_reference&code_event_index=1\nimport os\n```\n"
        "```text?code_stdout&code_event_index=1\nExists: False\nCWD: /home/bard\n```\n"
        "首先，您需要连接至 Workspace，以打开该扩展。"
    )
    quota_reply = (
        "当前调度运行时的可用工具调用次数已耗尽（剩余 0 次，本次系统未下发可用的工具声明），"
        "因此本轮无法直接执行 local_read_file。"
    )
    assert "云端沙箱" in _detect_upstream_tool_anomaly(sandbox_reply)
    assert "额度" in _detect_upstream_tool_anomaly(quota_reply)
    assert _detect_upstream_tool_anomaly("已完成当前汉化进度巡检，共有 4609 个文件。") == ""

    # 1) 原生路径命中云端沙箱 -> 自动切换 json_fallback 并带防云沙箱约束重试
    llm = OpenAICompatLLM(LLMCfg(base_url="http://127.0.0.1:9999/v1", model="web-relay", api_key="sk-test"))
    seen_bodies: list[dict[str, Any]] = []

    def _fake_post(body: dict[str, Any], *, allow_tools_fallback: bool = False, allow_effort_fallback: bool = False) -> dict[str, Any]:
        seen_bodies.append(body)
        if "tools" in body:
            return {"role": "assistant", "content": sandbox_reply}
        return {
            "role": "assistant",
            "content": json.dumps({
                "reply": "用本机工具读取 README",
                "tool_calls": [{"name": "local_read_file", "arguments": {"path": "C:/test/README.md"}}],
            }, ensure_ascii=False),
        }

    monkeypatch.setattr(llm, "_post_message", _fake_post)
    tools = [{"type": "function", "function": {"name": "local_read_file", "description": "r", "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]
    turn = llm.chat_tools([{"role": "system", "content": "sys"}, {"role": "user", "content": "读文件"}], tools)
    assert len(seen_bodies) == 2
    assert turn.protocol == "json_fallback"
    assert llm.tools_mode == "json_fallback"
    assert len(turn.tool_calls) == 1 and turn.tool_calls[0].name == "local_read_file"
    # JSON 协议系统提示词必须包含防云沙箱约束
    assert "/home/bard" in seen_bodies[1]["messages"][0]["content"]
    assert "Workspace" in seen_bodies[1]["messages"][0]["content"]
    llm.close()

    # 2) 原生路径命中「工具调用额度已耗尽」也自动切 json_fallback
    llm2 = OpenAICompatLLM(LLMCfg(base_url="http://127.0.0.1:9999/v1", model="pool-relay", api_key="sk-test"))
    calls_cnt = {"n": 0}

    def _fake_post2(body: dict[str, Any], *, allow_tools_fallback: bool = False, allow_effort_fallback: bool = False) -> dict[str, Any]:
        calls_cnt["n"] += 1
        if "tools" in body:
            return {"role": "assistant", "content": quota_reply}
        return {"role": "assistant", "content": json.dumps({"reply": "已改走 JSON 协议", "tool_calls": [{"name": "local_read_file", "arguments": {"path": "a.md"}}]}, ensure_ascii=False)}

    monkeypatch.setattr(llm2, "_post_message", _fake_post2)
    turn2 = llm2.chat_tools([{"role": "user", "content": "继续"}], tools)
    assert calls_cnt["n"] == 2 and turn2.protocol == "json_fallback" and len(turn2.tool_calls) == 1
    llm2.close()

    # 3) JSON 降级模式下仍返回云沙箱/额度耗尽 -> 标 malformed=True 交给引擎自愈拦截，绝不落库垃圾
    class _StubbornSandboxLLM(BaseLLM):
        def chat(self, messages: Sequence[dict], **kw: Any) -> str:
            return sandbox_reply

    bad_turn = _chat_tools_via_json(_StubbornSandboxLLM(), [{"role": "user", "content": "读文件"}], tools)
    assert bad_turn.malformed is True
    assert "云端沙箱" in bad_turn.malformed_reason


def test_upstream_context_truncation_warning_lifecycle(tmp_path: Path, monkeypatch) -> None:
    """上游实测 prompt_tokens 骤降（如 42,932 → 11,745）时触发告警且不污染 last_usage；恢复或切模型自动消警。"""
    from paratranz_agent.server.hub.engine import detect_upstream_context_truncation

    # 精确复现真机 18:31:15 -> 18:31:31 断崖场景
    w = detect_upstream_context_truncation(
        reported_prompt_tokens=11_745,
        expected_est_tokens=50_000,
        sent_chars=160_000,
        compacted_until_id=0,
        prev_usage={"prompt_tokens": 42_932, "sent_chars": 130_000, "compacted_until_id": 0},
        model="default::relay-model",
    )
    assert w is not None
    assert w["kind"] == "context_truncated"
    assert "42,932" in w["message"] and "11,745" in w["message"]

    # 端到端：第 1 轮正常 42,000 tok -> 第 2 轮骤降到 11,000 tok 亮告警且保留原 last_usage -> 第 3 轮恢复正常自动消警
    app = create_app(state_dir=tmp_path / "state", mock=True)
    llm = _ScriptedUsageLLM([
        ToolTurn(content="第 1 轮正常完成。", tool_calls=[], prompt_tokens=42_000, completion_tokens=200),
        ToolTurn(content="第 2 轮疑似截断。", tool_calls=[], prompt_tokens=11_000, completion_tokens=150),
        ToolTurn(content="第 3 轮恢复正常。", tool_calls=[], prompt_tokens=44_000, completion_tokens=180),
    ])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda *a, **kw: llm)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        c.post("/api/providers", json={"id": "p1", "name": "源", "base_url": "http://127.0.0.1:9911/v1", "api_key": "sk-test-1234"})
        c.post("/api/providers/p1/models", json={"id": "m1", "enabled": True})
        c.post("/api/providers/p1/models", json={"id": "m2", "enabled": True})
        c.put("/api/routing", json={"default": "p1::m1"})

        sid = c.post("/api/hub/sessions", json={"title": "上游截断检测"}).json()["session"]["id"]

        # 第 1 轮正常
        c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "第一轮：" + ("说明" * 500), "sync": True})
        s1 = c.get(f"/api/hub/sessions/{sid}").json()["session"]
        assert not s1["extra"].get("upstream_warning")
        assert s1["extra"]["last_usage"]["prompt_tokens"] == 42_000

        # 第 2 轮骤降 -> 亮告警，且 last_usage 保持 42,000 不被假低值覆盖
        c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "第二轮：继续", "sync": True})
        s2 = c.get(f"/api/hub/sessions/{sid}").json()["session"]
        warn = s2["extra"].get("upstream_warning")
        assert isinstance(warn, dict) and warn["reported_prompt_tokens"] == 11_000
        assert s2["extra"]["last_usage"]["prompt_tokens"] == 42_000

        # 第 3 轮恢复正常 -> 自动消警
        c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "第三轮：确认恢复", "sync": True})
        s3 = c.get(f"/api/hub/sessions/{sid}").json()["session"]
        assert not s3["extra"].get("upstream_warning")
        assert s3["extra"]["last_usage"]["prompt_tokens"] == 44_000

        # 验证切换会话模型也会清空告警与旧用量
        app.state.hub.hub_store.update_session(sid, extra={"upstream_warning": warn})
        sw = c.patch(f"/api/hub/sessions/{sid}", json={"model_ref": "p1::m2"})
        assert sw.status_code == 200
        assert not sw.json()["session"]["extra"].get("upstream_warning")
        assert not sw.json()["session"]["extra"].get("last_usage")
