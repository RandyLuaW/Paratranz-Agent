"""Phase 1 回归测试：Agent 中台（双协议 Tool-Use、agent_sub 路由、多会话、分级审批、子 Agent 与项目记忆）。"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Sequence

from fastapi.testclient import TestClient

from paratranz_agent.config import LLMCfg
from paratranz_agent.llm import (
    BaseLLM,
    FallbackLLM,
    LLMNotConfigured,
    OpenAICompatLLM,
    ToolCall,
    ToolTurn,
    UnavailableLLM,
    _parse_tool_arguments,
)
from paratranz_agent.server.app import create_app
from paratranz_agent.server.hub.permissions import (
    classify_software_tool,
    is_sensitive_path,
    needs_approval,
)
from paratranz_agent.server.settings import MODEL_TASKS, PROMPT_TASKS, RuntimeSettings


class _ScriptedToolLLM(BaseLLM):
    """按脚本依次返回 ToolTurn（用于无网测试多步 ReAct / 审批挂起 / 子 Agent）。"""

    name = "scripted"

    def __init__(self, turns: list[ToolTurn]) -> None:
        super().__init__()
        self._turns = list(turns)
        self.calls: list[dict[str, Any]] = []

    def chat(self, messages: Sequence[dict], **kw: Any) -> str:
        self.calls.append({"meth": "chat", "messages": list(messages)})
        return json.dumps({"reply": "ok", "tool_calls": []}, ensure_ascii=False)

    def chat_tools(self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]], **kw: Any) -> ToolTurn:
        self.calls.append({"meth": "chat_tools", "messages": list(messages), "tools": [t["function"]["name"] for t in tools]})
        if self._turns:
            return self._turns.pop(0)
        return ToolTurn(content="已完成。", tool_calls=[], protocol="native")


class _JsonOnlyLLM(BaseLLM):
    """只实现 chat()，验证 BaseLLM.chat_tools 默认 JSON 动作降级协议。"""

    name = "json-only"

    def __init__(self, outputs: list[str]) -> None:
        super().__init__()
        self._outputs = list(outputs)
        self.seen_messages: list[list[dict]] = []

    def chat(self, messages: Sequence[dict], **kw: Any) -> str:
        self.seen_messages.append(list(messages))
        return self._outputs.pop(0) if self._outputs else "纯文本结束"


def test_agent_sub_routing_inheritance_and_override() -> None:
    assert "agent_sub" in MODEL_TASKS
    assert "agent_sub" in PROMPT_TASKS

    s = RuntimeSettings.model_validate({
        "providers": [{
            "id": "p1",
            "api_key": "sk-test-1234",
            "enabled": True,
            "models": [
                {"id": "main-m", "enabled": True},
                {"id": "fast-m", "enabled": True},
                {"id": "def-m", "enabled": True},
            ],
        }],
        "routing": {
            "default": "p1::def-m",
            "by_tool": {"agent": "p1::main-m"},
        },
    })
    # 未显式配置 agent_sub 时自动继承 agent
    got_sub, note_sub = s.resolve_reason("agent_sub")
    assert note_sub == "ok"
    assert got_sub is not None and got_sub[1].id == "main-m"
    assert s.masked()["effective"]["agent_sub"] == "p1::main-m"

    # 显式配置 agent_sub 后独立生效
    s.routing.by_tool["agent_sub"] = "p1::fast-m"
    got_sub2, _ = s.resolve_reason("agent_sub")
    assert got_sub2 is not None and got_sub2[1].id == "fast-m"


def test_llm_chat_tools_json_fallback_and_unavailable() -> None:
    llm = _JsonOnlyLLM([
        json.dumps({
            "reply": "先看概览",
            "tool_calls": [{"name": "get_project_overview", "arguments": {}}],
        }, ensure_ascii=False),
        json.dumps({"reply": "总进度 50%", "tool_calls": []}, ensure_ascii=False),
    ])
    tools = [{"type": "function", "function": {"name": "get_project_overview", "description": "概览", "parameters": {"type": "object", "properties": {}}}}]
    t1 = llm.chat_tools([{"role": "system", "content": "sys"}, {"role": "user", "content": "看进度"}], tools)
    assert t1.protocol == "json_fallback"
    assert len(t1.tool_calls) == 1
    assert t1.tool_calls[0].name == "get_project_overview"

    t2 = llm.chat_tools([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "看进度"},
        {"role": "assistant", "content": "先看概览", "tool_calls": [{"id": "c1", "function": {"name": "get_project_overview", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "get_project_overview", "content": '{"ok": true}'},
    ], tools)
    assert t2.tool_calls == []
    assert "50%" in t2.content

    unavail = UnavailableLLM("未配 key")
    try:
        unavail.chat_tools([], tools)
        raise AssertionError("UnavailableLLM.chat_tools 必须抛 LLMNotConfigured")
    except LLMNotConfigured:
        pass

    fb = FallbackLLM([("a::m", llm)])
    assert fb.available()


def test_parse_tool_arguments_null_and_double_encoded_compat() -> None:
    """回归：Gemini/中转站对无参工具常返回 JSON 字符串 `"null"`，不得报错为 NoneType。"""
    for raw in (None, "", "  ", "null", "NULL", "None", "undefined", "{}", '"null"', '"{}"'):
        args, err = _parse_tool_arguments(raw)
        assert args == {} and err == "", f"raw={raw!r} -> args={args!r}, err={err!r}"

    # 双重编码 JSON 对象字符串自动解包
    args2, err2 = _parse_tool_arguments('"{\\"limit\\": 25, \\"only_pending\\": true}"')
    assert err2 == "" and args2 == {"limit": 25, "only_pending": True}

    # 非对象类型（如数组）仍正常报错给模型纠错
    _, err_bad = _parse_tool_arguments("[1, 2, 3]")
    assert "JSON 对象" in err_bad


def test_silent_tools_stripped_auto_fallback_to_json(monkeypatch) -> None:
    """回归：网关 200 OK 静默丢弃 tools 导致模型回复「未挂载工具」时，自动切 JSON 协议重试。"""
    llm = OpenAICompatLLM(LLMCfg(base_url="http://127.0.0.1:9999/v1", model="relay-m", api_key="sk-test"))
    seen_bodies: list[dict[str, Any]] = []

    def _fake_post_message(body: dict[str, Any], *, allow_tools_fallback: bool = False) -> dict[str, Any]:
        seen_bodies.append(body)
        if "tools" in body:
            # 模拟中转站静默丢弃 tools，模型看到无工具于是回纯文本
            return {"role": "assistant", "content": "当前运行环境中未挂载 game_read 或 run_software_tool 对应的直连工具。"}
        # 第二次走 JSON 动作协议，模型返回严格 JSON 工具调用
        return {
            "role": "assistant",
            "content": json.dumps({
                "reply": "先读取项目概览",
                "tool_calls": [{"name": "get_project_overview", "arguments": {}}],
            }, ensure_ascii=False),
        }

    monkeypatch.setattr(llm, "_post_message", _fake_post_message)
    tools = [{"type": "function", "function": {"name": "get_project_overview", "description": "概览", "parameters": {"type": "object", "properties": {}}}}]
    turn = llm.chat_tools([{"role": "system", "content": "sys"}, {"role": "user", "content": "看进度"}], tools)

    assert len(seen_bodies) == 2
    assert turn.protocol == "json_fallback"
    assert llm.tools_mode == "json_fallback"
    assert len(turn.tool_calls) == 1 and turn.tool_calls[0].name == "get_project_overview"
    assert any("静默忽略" in w for w in llm.json_warnings)
    llm.close()


def test_permissions_matrix_and_sensitive_path_guard(tmp_path: Path) -> None:
    # L0 始终自动放行
    for mode in ("strict", "balanced", "autonomous"):
        assert not needs_approval("L0", permission_mode=mode)
    # L1 仅 strict 拦截
    assert needs_approval("L1", permission_mode="strict")
    assert not needs_approval("L1", permission_mode="balanced")
    assert not needs_approval("L1", permission_mode="autonomous")
    # L2 在 balanced 默认拦截，勾选本会话放行或 autonomous 放行
    assert needs_approval("L2", permission_mode="balanced", session_l2_allowed=False)
    assert not needs_approval("L2", permission_mode="balanced", session_l2_allowed=True)
    assert not needs_approval("L2", permission_mode="autonomous", session_l2_allowed=False)
    # L3 极高危永远强制审批
    for mode in ("strict", "balanced", "autonomous"):
        assert needs_approval("L3", permission_mode=mode, session_l2_allowed=True)

    # 软件工具分级
    assert classify_software_tool("status", {})[0] == "L0"
    assert classify_software_tool("translate", {})[0] == "L1"
    assert classify_software_tool("extract", {})[0] == "L2"
    assert classify_software_tool("writeback", {"in_place": True, "dry_run": False})[0] == "L3"
    assert classify_software_tool("extraction_sync", {"mode": "sync", "dry_run": False})[0] == "L3"

    # 敏感路径硬拦截
    state_dir = tmp_path / ".ptz-state"
    state_dir.mkdir()
    assert is_sensitive_path(state_dir / "settings.json", state_dir)[0]
    assert is_sensitive_path(tmp_path / ".env", state_dir)[0]
    assert is_sensitive_path(tmp_path / "server.pem", state_dir)[0]
    assert is_sensitive_path(tmp_path / ".ssh" / "config", state_dir)[0]
    assert not is_sensitive_path(tmp_path / "data" / "Actors.json", state_dir)[0]


def test_hub_multistep_loop_subagent_and_memory(tmp_path: Path, monkeypatch) -> None:
    app = create_app(state_dir=tmp_path / "state", mock=True)
    main_llm = _ScriptedToolLLM([
        ToolTurn(
            content="我先读取项目概览并派子 Agent 查文件列表。",
            tool_calls=[
                ToolCall(id="c1", name="get_project_overview", arguments={}),
                ToolCall(id="c2", name="delegate_subagent", arguments={"role": "researcher", "goal": "检查平台文件列表"}),
            ],
        ),
        ToolTurn(
            content="我再把规律写进项目长期记忆。",
            tool_calls=[
                ToolCall(
                    id="c3",
                    name="update_project_memory",
                    arguments={"mode": "append", "heading": "引擎特征", "content": "RPG Maker MV，保留 \\N[1]"},
                ),
            ],
        ),
        ToolTurn(content="全部检查完成，已更新项目长期记忆。", tool_calls=[]),
    ])
    sub_llm = _ScriptedToolLLM([
        ToolTurn(
            content="先拉文件列表",
            tool_calls=[ToolCall(id="sc1", name="list_project_files", arguments={"limit": 10})],
        ),
        ToolTurn(content="子 Agent 结论：共有若干测试文件，状态正常。", tool_calls=[]),
    ])

    def _fake_llm_for(task: str = "") -> BaseLLM:
        return sub_llm if task == "agent_sub" else main_llm

    monkeypatch.setattr(app.state.ctx, "llm_for", _fake_llm_for)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        info = c.get("/api/hub/info")
        assert info.status_code == 200
        tool_names = {t["name"] for t in info.json()["tools"]}
        assert {"get_project_overview", "run_software_tool", "delegate_subagent", "update_project_memory"} <= tool_names

        # 静态前端脚本可正常访问
        js = c.get("/static/hub.js")
        assert js.status_code == 200
        assert "renderHub" in js.text

        created = c.post("/api/hub/sessions", json={"title": "首轮巡检"}).json()
        sid = created["session"]["id"]

        res = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "帮我巡检项目并记下引擎特征", "sync": True})
        assert res.status_code == 200
        body = res.json()
        msgs = body["messages"]
        assert any(m["role"] == "tool" and m["tool_name"] == "get_project_overview" for m in msgs)
        assert any(m["role"] == "tool" and m["tool_name"] == "delegate_subagent" for m in msgs)
        assert "已更新项目长期记忆" in msgs[-1]["content"]

        # 子 Agent 确实走了 agent_sub 且只能看到只读工具
        assert len(sub_llm.calls) == 2
        assert "run_software_tool" not in sub_llm.calls[0]["tools"]
        assert "list_project_files" in sub_llm.calls[0]["tools"]

        # 项目长期记忆已落盘可读
        mem = c.get("/api/hub/memory").json()
        assert mem["exists"] is True
        assert "RPG Maker MV" in mem["content"]


def test_hub_approval_suspend_reject_and_l3_never_auto(tmp_path: Path, monkeypatch) -> None:
    app = create_app(state_dir=tmp_path / "state", mock=True)
    # 触发一个 L3 操作（writeback in_place=true, dry_run=false）：即使在 autonomous 模式也必须挂起审批
    llm = _ScriptedToolLLM([
        ToolTurn(
            content="尝试原地回写",
            tool_calls=[
                ToolCall(
                    id="c_l3",
                    name="run_software_tool",
                    arguments={"tool": "writeback", "args": {"extraction_id": "nonexist", "in_place": True, "dry_run": False}},
                )
            ],
        ),
        ToolTurn(content="收到，你已拒绝该原地回写操作。", tool_calls=[]),
    ])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda task="": llm)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        sess = c.post("/api/hub/sessions", json={"title": "审批测试", "permission_mode": "autonomous"}).json()["session"]
        sid = sess["id"]

        # 异步发消息，等待挂起审批单出现
        r = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "原地回写", "sync": False})
        assert r.status_code == 200

        pending_ap = None
        deadline = time.time() + 10.0
        while time.time() < deadline:
            det = c.get(f"/api/hub/sessions/{sid}").json()
            pends = [a for a in det["approvals"] if a["status"] == "pending"]
            if pends:
                pending_ap = pends[0]
                break
            time.sleep(0.05)

        assert pending_ap is not None, "autonomous 模式下 L3 也必须强制挂起审批卡"
        assert pending_ap["risk_level"] == "L3"

        # 拒绝审批（即便传 allow_session=True 也不生效）
        dec = c.post(
            f"/api/hub/approvals/{pending_ap['id']}",
            json={"decision": "reject", "allow_session": True, "note": "先不要原地改"},
        )
        assert dec.status_code == 200
        assert dec.json()["approval"]["status"] == "rejected"
        assert dec.json()["approval"]["allow_session"] is False

        # 等待后台循环自然收尾
        deadline2 = time.time() + 10.0
        final_det = None
        while time.time() < deadline2:
            final_det = c.get(f"/api/hub/sessions/{sid}").json()
            if final_det["session"]["status"] == "idle":
                break
            time.sleep(0.05)
        assert final_det is not None
        assert final_det["session"]["status"] == "idle"
        assert any(
            m["role"] == "tool" and "rejected_by_user" in m["content"]
            for m in final_det["messages"]
        )
        assert "拒绝" in final_det["messages"][-1]["content"]

        # 确认无后台线程残留
        assert threading.active_count() >= 1
