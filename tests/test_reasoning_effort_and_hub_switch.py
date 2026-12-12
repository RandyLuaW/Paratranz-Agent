"""思考档位（reasoning_effort）路由配置与 Agent 中台快速切模型/思考档位回归测试。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

import pytest
from fastapi.testclient import TestClient

from paratranz_agent.config import LLMCfg
from paratranz_agent.llm import (
    BaseLLM,
    OpenAICompatLLM,
    ToolCall,
    ToolTurn,
    UnavailableLLM,
    _ReasoningEffortRejected,
)
from paratranz_agent.server.app import create_app
from paratranz_agent.server.settings import SettingsStore, normalize_reasoning_effort


def _seed_two_providers(c: TestClient) -> None:
    c.post(
        "/api/providers",
        json={"id": "p1", "name": "源A", "base_url": "http://127.0.0.1:9901/v1", "api_key": "sk-p1-1234"},
    )
    c.post("/api/providers/p1/models", json={"id": "fast-m", "name": "极速模型", "enabled": True})
    c.post("/api/providers/p1/models", json={"id": "off-m", "name": "停用模型", "enabled": False})
    c.post(
        "/api/providers",
        json={"id": "p2", "name": "源B", "base_url": "http://127.0.0.1:9902/v1", "api_key": "sk-p2-5678"},
    )
    c.post("/api/providers/p2/models", json={"id": "reason-m", "name": "推理模型", "enabled": True})


def test_normalize_reasoning_effort_and_routing_persistence(tmp_path: Path) -> None:
    assert normalize_reasoning_effort("") == ""
    assert normalize_reasoning_effort("default") == ""
    assert normalize_reasoning_effort("OFF") == "none"
    assert normalize_reasoning_effort("XHIGH") == "xhigh"
    with pytest.raises(ValueError, match="不支持的思考档位"):
        normalize_reasoning_effort("turbo")

    app = create_app(state_dir=tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        _seed_two_providers(c)
        r = c.put(
            "/api/routing",
            json={
                "default": "p1::fast-m",
                "default_effort": "low",
                "by_tool": {"agent": "p2::reason-m"},
                "effort_by_tool": {"agent": "high", "translate": "none"},
            },
        )
        assert r.status_code == 200, r.text
        v = r.json()
        assert v["routing"]["default_effort"] == "low"
        assert v["routing"]["effort_by_tool"] == {"agent": "high", "translate": "none"}
        # agent_sub 留空自动继承 agent 的思考档位，review 留空回落 default_effort
        assert v["effective_effort"]["agent"] == "high"
        assert v["effective_effort"]["agent_sub"] == "high"
        assert v["effective_effort"]["translate"] == "none"
        assert v["effective_effort"]["review"] == "low"

        # 局部 PUT 不传 effort 字段时必须保留已有配置（不抹掉）
        r2 = c.put("/api/routing", json={"default": "p1::fast-m"})
        assert r2.status_code == 200
        v2 = r2.json()
        assert v2["routing"]["default_effort"] == "low"
        assert v2["routing"]["effort_by_tool"] == {"agent": "high", "translate": "none"}

        # 显式设空清空
        r3 = c.put("/api/routing", json={"default_effort": "", "effort_by_tool": {}})
        assert r3.status_code == 200
        v3 = r3.json()
        assert v3["routing"]["default_effort"] == ""
        assert v3["routing"]["effort_by_tool"] == {}
        assert v3["effective_effort"]["agent"] == ""

        # 非法档位与非法形状返回 400
        assert c.put("/api/routing", json={"default_effort": "invalid"}).status_code == 400
        assert c.put("/api/routing", json={"effort_by_tool": ["high"]}).status_code == 400
        assert c.put("/api/routing", json={"effort_by_tool": {"agent": "ultra"}}).status_code == 400

    # 重启重新 load settings.json 后 effort 字段不丢失
    st2 = SettingsStore(tmp_path / "state" / "settings.json")
    st2.save_routing({"default_effort": "medium", "effort_by_tool": {"agent": "xhigh"}})
    st3 = SettingsStore(tmp_path / "state" / "settings.json")
    s3 = st3.load()
    assert s3.routing.default_effort == "medium"
    assert s3.routing.effort_by_tool == {"agent": "xhigh"}


def test_openai_compat_reasoning_effort_injection_and_stepdown_fallback(monkeypatch) -> None:
    """OpenAICompatLLM 正确注入 reasoning_effort；网关拒绝 xhigh 时逐级降档 xhigh → high → 不传并留告警。"""
    llm = OpenAICompatLLM(
        LLMCfg(
            base_url="http://127.0.0.1:9999/v1",
            model="o-reason",
            api_key="sk-test",
            reasoning_effort="xhigh",
        )
    )
    seen: list[str | None] = []

    def _fake_post(
        body: dict[str, Any],
        *,
        allow_tools_fallback: bool = False,
        allow_effort_fallback: bool = False,
    ) -> dict[str, Any]:
        eff = body.get("reasoning_effort")
        seen.append(eff)
        if eff == "xhigh":
            assert allow_effort_fallback is True
            raise _ReasoningEffortRejected("HTTP 400: invalid enum value for reasoning_effort")
        if eff == "high" and len(seen) == 2:
            # 第一次降档到 high 成功
            return {"role": "assistant", "content": "ok-high"}
        if eff == "high":
            # 假设后续某次网关再拒绝 high，仍能继续降档到不传
            raise _ReasoningEffortRejected("HTTP 400: reasoning_effort unsupported")
        return {"role": "assistant", "content": "ok-default"}

    monkeypatch.setattr(llm, "_post_message", _fake_post)

    # 第一次调用：xhigh -> high
    out1 = llm.chat([{"role": "user", "content": "hi"}])
    assert out1 == "ok-high"
    assert seen == ["xhigh", "high"]
    assert llm.reasoning_effort_override == "high"
    assert any("reasoning_effort=xhigh" in w and "reasoning_effort=high" in w for w in llm.json_warnings)

    # 第二次调用（走 chat_tools）：直接从学到的 high 起试，被拒后降档到不传
    tools = [
        {
            "type": "function",
            "function": {"name": "get_project_overview", "description": "x", "parameters": {"type": "object", "properties": {}}},
        }
    ]
    turn = llm.chat_tools([{"role": "user", "content": "hi2"}], tools)
    assert turn.content == "ok-default"
    assert seen == ["xhigh", "high", "high", None]
    assert llm.reasoning_effort_override == ""

    # 第三次调用：已学习网关不支持，直接不传 reasoning_effort，不再撞 400
    out3 = llm.chat([{"role": "user", "content": "hi3"}])
    assert out3 == "ok-default"
    assert seen == ["xhigh", "high", "high", None, None]
    llm.close()


def test_app_context_llm_for_cache_isolation_and_strict_ref(tmp_path: Path) -> None:
    """同一模型不同思考档位使用独立缓存槽；会话显式指向停用模型时明确报错绝不静默换模型。"""
    app = create_app(state_dir=tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        _seed_two_providers(c)
        c.put(
            "/api/routing",
            json={
                "default": "p1::fast-m",
                "default_effort": "low",
                "effort_by_tool": {"agent": "high"},
            },
        )
        ctx = app.state.ctx
        llm_low = ctx.llm_for("translate")
        llm_high = ctx.llm_for("agent")
        llm_xhigh = ctx.llm_for("agent", model_ref="p1::fast-m", reasoning_effort="xhigh")
        assert isinstance(llm_low, OpenAICompatLLM)
        assert isinstance(llm_high, OpenAICompatLLM)
        assert isinstance(llm_xhigh, OpenAICompatLLM)
        assert llm_low is not llm_high
        assert llm_high is not llm_xhigh
        assert llm_low.cfg.reasoning_effort == "low"
        assert llm_high.cfg.reasoning_effort == "high"
        assert llm_xhigh.cfg.reasoning_effort == "xhigh"

        # 显式指向停用模型 -> 返回 UnavailableLLM，不静默回退到 fast-m
        bad = ctx.llm_for("agent", model_ref="p1::off-m")
        assert isinstance(bad, UnavailableLLM)
        assert "已停用" in bad.message


def test_hub_quick_model_and_effort_switch_end_to_end(tmp_path: Path, monkeypatch) -> None:
    """中台会话内快速切换模型与思考档位：生效于主 Agent、按规则继承到子 Agent，且落库回显一致。"""
    app = create_app(state_dir=tmp_path / "state", mock=True)
    observed: list[dict[str, Any]] = []

    class _SpyLLM(BaseLLM):
        name = "spy"

        def __init__(self, label: str, turns: list[ToolTurn]) -> None:
            super().__init__()
            self.label = label
            self._turns = list(turns)

        def chat(self, messages: Sequence[dict], **kw: Any) -> str:
            return "ok"

        def chat_tools(self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]], **kw: Any) -> ToolTurn:
            if self._turns:
                return self._turns.pop(0)
            return ToolTurn(content=f"由 {self.label} 回复完成。", tool_calls=[], protocol="native")

    main_llm = _SpyLLM(
        "main",
        [
            ToolTurn(
                content="先派子 Agent 查一下",
                tool_calls=[ToolCall(id="sub1", name="delegate_subagent", arguments={"role": "researcher", "goal": "查状态"})],
            ),
            ToolTurn(content="全部完成。", tool_calls=[]),
        ],
    )
    sub_llm = _SpyLLM("sub", [ToolTurn(content="子 Agent 结论：正常。", tool_calls=[])])

    def _fake_llm_for(task: str = "", *, model_ref: str = "", reasoning_effort: str | None = None) -> BaseLLM:
        observed.append({"task": task, "model_ref": model_ref, "reasoning_effort": reasoning_effort})
        if task == "agent_sub":
            return sub_llm
        return main_llm

    monkeypatch.setattr(app.state.ctx, "llm_for", _fake_llm_for)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        _seed_two_providers(c)
        c.put("/api/routing", json={"default": "p1::fast-m", "default_effort": "low"})

        info = c.get("/api/hub/info").json()
        refs = {m["ref"]: m["usable"] for m in info["available_models"]}
        assert refs["p1::fast-m"] is True
        assert refs["p2::reason-m"] is True
        assert refs["p1::off-m"] is False
        assert info["effective_models"]["agent_effort"] == "low"

        sid = c.post("/api/hub/sessions", json={"title": "快速切换测试"}).json()["session"]["id"]

        # 快速切换到 p2::reason-m + high 思考档位
        p_res = c.patch(
            f"/api/hub/sessions/{sid}",
            json={"model_ref": "p2::reason-m", "reasoning_effort": "high"},
        )
        assert p_res.status_code == 200, p_res.text
        eff = p_res.json()["effective_llm"]
        assert eff["model"] == "p2::reason-m"
        assert eff["effort"] == "high"
        # agent_sub 未显式固定路由时，自动跟随会话切换的模型与思考档位
        assert eff["sub_model"] == "p2::reason-m"
        assert eff["sub_effort"] == "high"

        # 非法 model_ref 与非法 reasoning_effort 均被 400 拒绝
        assert c.patch(f"/api/hub/sessions/{sid}", json={"model_ref": "nope::missing"}).status_code == 400
        assert c.patch(f"/api/hub/sessions/{sid}", json={"reasoning_effort": "extreme"}).status_code == 400

        # 发送消息验证主/子 Agent 均按覆盖模型与思考档位调用，且消息 meta 记录实际模型与思考档位
        send = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "检查并总结", "sync": True})
        assert send.status_code == 200
        assert any(
            x["task"] == "agent" and x["model_ref"] == "p2::reason-m" and x["reasoning_effort"] == "high"
            for x in observed
        )
        assert any(
            x["task"] == "agent_sub" and x["model_ref"] == "p2::reason-m" and x["reasoning_effort"] == "high"
            for x in observed
        )
        last_msg = send.json()["messages"][-1]
        assert last_msg["meta"].get("model") == "p2::reason-m"
        assert last_msg["meta"].get("reasoning_effort") == "high"

        # 显式恢复为空字符串 -> 跟随任务路由（p1::fast-m + low）
        reset = c.patch(f"/api/hub/sessions/{sid}", json={"model_ref": "", "reasoning_effort": ""})
        assert reset.status_code == 200
        eff2 = reset.json()["effective_llm"]
        assert eff2["model"] == "p1::fast-m"
        assert eff2["effort"] == "low"
        assert eff2["model_override"] == ""
        assert eff2["effort_override"] == ""
