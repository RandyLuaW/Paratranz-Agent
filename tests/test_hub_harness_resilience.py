"""Harness 弹性与上下文工程回归测试。

精准覆盖真机踩坑的 6 个核心场景：
1. 单轮超 73K 工具输出（原 48K 悬崖把整个对话清成 []）→ 经 Tier 1 微压缩 + Artifact 卸载，
   第 5 步及追问「请继续执行任务」均完整保留原始目标与历史上下文，绝不发出无 user 消息的请求；
2. 模型泄露残缺 DSML 控制标签（`</｜DSML｜ parameter>\n</｜DSML｜ invoke>`）→ 自动拦截不落库并
   自动纠错重试，重试成功后无缝续跑；全部重试失败则以 `exclude_from_llm=True` 写清晰报错且不污染下一轮；
3. 模型正文泄露完整 `<tool_call>` 或 `<｜DSML｜invoke>` 块 → 自动无损恢复为合法 ToolCall；
4. 中途取消/残缺历史出现悬空 `assistant.tool_calls` → 序列卫生器自动补全缺失 `role=tool` 存根，
   孤立 `role=tool` 自动剔除；
5. Tier 2 滚动摘要压缩（自动 + 手动 API + LLM 不可用时确定性兜底）与 `compacted_until_id` 持久化；
6. 结构化 Task Plan（`update_task_plan`）与 Artifact 回看（`read_tool_artifact`）跨轮次、跨压缩持久生效。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from fastapi.testclient import TestClient

from paratranz_agent.config import LLMCfg
from paratranz_agent.llm import (
    BaseLLM,
    OpenAICompatLLM,
    ToolCall,
    ToolTurn,
    extract_leaked_tool_calls,
    strip_leaked_protocol_markup,
)
from paratranz_agent.server.app import create_app
from paratranz_agent.server.hub.context import (
    ArtifactStore,
    build_context_window,
    micro_compact_tool_content,
    offload_tool_output,
    sanitize_conversation,
)


class _RecordingLLM(BaseLLM):
    """记录每次发给模型的 messages 并按脚本返回响应（支持 chat 与 chat_tools）。"""

    name = "recording"

    def __init__(
        self,
        tool_turns: list[ToolTurn],
        chat_outputs: list[str] | None = None,
    ) -> None:
        super().__init__()
        self._tool_turns = list(tool_turns)
        self._chat_outputs = list(chat_outputs or [])
        self.tool_calls_log: list[dict[str, Any]] = []
        self.chat_calls_log: list[list[dict[str, Any]]] = []

    def chat(self, messages: Sequence[dict], **kw: Any) -> str:
        self.chat_calls_log.append(list(messages))
        if self._chat_outputs:
            return self._chat_outputs.pop(0)
        return (
            "### 1. 用户原始目标与硬约束\n- 填补 DemoGame 汉化缺失部分到 ParaTranz。\n\n"
            "### 2. 已查证的关键事实与文件路径\n- 已读取 README.md 与 HANDOFF_L10N.md，定位到 3 类未提取文本。\n\n"
            "### 3. 已完成的操作与产物\n- 尚无写操作，处于调研阶段。\n\n"
            "### 4. 当前进度与明确下一步\n- 下一步修改 demo-data 提取器并试跑验证。"
        )

    def chat_tools(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        **kw: Any,
    ) -> ToolTurn:
        self.tool_calls_log.append({
            "messages": list(messages),
            "force_json": bool(kw.get("force_json_protocol")),
            "tool_count": len(tools),
        })
        if self._tool_turns:
            return self._tool_turns.pop(0)
        return ToolTurn(content="继续推进已完成。", tool_calls=[], protocol="native")


def test_leaked_dsml_and_tool_call_recovery_and_stripping(monkeypatch) -> None:
    """回归：完整泄露的 <tool_call> / DSML 块可恢复；残缺 `</｜DSML｜ parameter>` 标为 malformed。"""
    # 1) 完整 <tool_call> 恢复
    raw_tc = '我先查一下项目状态\n<tool_call>{"name": "get_project_overview", "arguments": {}}</tool_call>'
    calls, rest = extract_leaked_tool_calls(raw_tc)
    assert len(calls) == 1
    assert calls[0].name == "get_project_overview"
    assert calls[0].arguments == {}
    assert "先查一下" in rest

    # 2) 完整 DSML invoke 恢复（全角竖线 ｜）
    raw_dsml = (
        '<｜DSML｜invoke name="game_read">'
        '<｜DSML｜parameter name="path">"js/main.js"</｜DSML｜parameter>'
        '<｜DSML｜parameter name="max_lines">80</｜DSML｜parameter>'
        '</｜DSML｜invoke>'
    )
    calls2, _ = extract_leaked_tool_calls(raw_dsml)
    assert len(calls2) == 1
    assert calls2[0].name == "game_read"
    assert calls2[0].arguments == {"path": "js/main.js", "max_lines": 80}

    # 3) 真机截图同款残缺标签：剥离后为空，OpenAICompatLLM 必须标记 malformed=True
    broken = "</｜DSML｜ parameter>\n</｜DSML｜ invoke>"
    cleaned, leaked = strip_leaked_protocol_markup(broken)
    assert leaked is True and cleaned == ""

    llm = OpenAICompatLLM(LLMCfg(base_url="http://127.0.0.1:9999/v1", model="ds-test", api_key="sk-test"))
    monkeypatch.setattr(
        llm,
        "_post_message",
        lambda body, *, allow_tools_fallback=False: {"role": "assistant", "content": broken},
    )
    tools = [{"type": "function", "function": {"name": "get_project_overview", "description": "x", "parameters": {"type": "object", "properties": {}}}}]
    turn = llm.chat_tools([{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}], tools)
    assert turn.malformed is True
    assert turn.tool_calls == []
    assert "DSML" in turn.malformed_reason
    llm.close()


def test_reproduce_73k_single_turn_never_drops_context_on_continue() -> None:
    """精确复现真机故障：单轮工具返回累计 > 73K 后，微压缩仍保留原始任务目标，绝不清空为 []。"""
    big_doc_1 = json.dumps({"ok": True, "path": "HANDOFF_L10N.md", "content": "A" * 14_000}, ensure_ascii=False)
    big_doc_2 = json.dumps({"ok": True, "path": "i18n_audit_report.txt", "content": "B" * 12_000}, ensure_ascii=False)
    big_tree = json.dumps({"ok": True, "game_dir": "D:/demo-game", "entries": [{"path": f"js/f{i}.js"} for i in range(400)]}, ensure_ascii=False)
    big_code = json.dumps({"ok": True, "meta": {"id": "demo-data"}, "code": "C" * 16_000}, ensure_ascii=False)

    raw_msgs: list[dict[str, Any]] = [
        {"id": 1, "role": "user", "content": "读取 HANDOFF_L10N.md，把 DemoGame 汉化缺失部分填补到 ParaTranz", "tool_calls": [], "meta": {}},
        {"id": 2, "role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "local_read_file", "arguments": {"path": "HANDOFF_L10N.md"}}, {"id": "c2", "name": "local_read_file", "arguments": {"path": "i18n_audit_report.txt"}}], "meta": {}},
        {"id": 3, "role": "tool", "tool_call_id": "c1", "tool_name": "local_read_file", "content": big_doc_1, "meta": {"ok": True, "artifact_id": "art_1", "raw_chars": len(big_doc_1)}},
        {"id": 4, "role": "tool", "tool_call_id": "c2", "tool_name": "local_read_file", "content": big_doc_2, "meta": {"ok": True, "artifact_id": "art_2", "raw_chars": len(big_doc_2)}},
        {"id": 5, "role": "assistant", "content": "", "tool_calls": [{"id": "c3", "name": "game_tree", "arguments": {}}, {"id": "c4", "name": "extractor_read_code", "arguments": {"extractor_id": "demo-data"}}], "meta": {}},
        {"id": 6, "role": "tool", "tool_call_id": "c3", "tool_name": "game_tree", "content": big_tree, "meta": {"ok": True}},
        {"id": 7, "role": "tool", "tool_call_id": "c4", "tool_name": "extractor_read_code", "content": big_code, "meta": {"ok": True}},
        # 更多工具调用，触发 Tier 1 微压缩
        {"id": 8, "role": "assistant", "content": "", "tool_calls": [{"id": "c5", "name": "game_tree", "arguments": {"subdir": "js"}}, {"id": "c6", "name": "game_tree", "arguments": {"subdir": "addons"}}], "meta": {}},
        {"id": 9, "role": "tool", "tool_call_id": "c5", "tool_name": "game_tree", "content": big_tree, "meta": {"ok": True}},
        {"id": 10, "role": "tool", "tool_call_id": "c6", "tool_name": "game_tree", "content": big_tree, "meta": {"ok": True}},
        {"id": 11, "role": "assistant", "content": "", "tool_calls": [{"id": "c7", "name": "game_tree", "arguments": {"subdir": "data"}}, {"id": "c8", "name": "get_project_overview", "arguments": {}}], "meta": {}},
        {"id": 12, "role": "tool", "tool_call_id": "c7", "tool_name": "game_tree", "content": big_tree, "meta": {"ok": True}},
        {"id": 13, "role": "tool", "tool_call_id": "c8", "tool_name": "get_project_overview", "content": '{"project":{"id":10001}}', "meta": {"ok": True}},
        # 模拟老数据库里历史遗留的纯 DSML 乱码消息（无 exclude_from_llm 标记）
        {"id": 14, "role": "assistant", "content": "</｜DSML｜ parameter>\n</｜DSML｜ invoke>", "tool_calls": [], "meta": {}},
        {"id": 15, "role": "user", "content": "请继续执行任务", "tool_calls": [], "meta": {}},
    ]
    sess = {"id": "hub-test", "summary": "", "extra": {}}

    built = build_context_window(sess=sess, raw_msgs=raw_msgs, system_prompt="SYS", keep_recent_tools=6)
    roles = [m["role"] for m in built.messages]
    assert roles[0] == "system"
    # 必须同时保留最初的 user 任务与当前的「请继续执行任务」
    user_contents = [m["content"] for m in built.messages if m["role"] == "user"]
    assert any("HANDOFF_L10N.md" in u for u in user_contents)
    assert user_contents[-1] == "请继续执行任务"
    # 较早的长工具输出已被 Tier 1 微压缩且保留了 artifact_id 指针
    assert built.stats.micro_compacted_tools >= 2
    assert built.stats.sent_chars < built.stats.raw_chars
    c1_msg = next(m for m in built.messages if m.get("tool_call_id") == "c1")
    assert '"_compacted": true' in c1_msg["content"]
    assert "art_1" in c1_msg["content"]
    # 历史遗留的纯 DSML 乱码消息被自动净化剥离，绝不会发给模型
    assert not any("DSML" in str(m.get("content") or "") for m in built.messages)


def test_sanitize_conversation_repairs_dangling_tool_calls_and_orphan_tools() -> None:
    """序列卫生：缺失 tool 返回自动补合成存根；孤立 tool 自动剔除。"""
    raw = [
        {"id": 1, "role": "tool", "tool_call_id": "orphan", "tool_name": "x", "content": "junk", "meta": {}},
        {"id": 2, "role": "user", "content": "开始", "tool_calls": [], "meta": {}},
        {
            "id": 3,
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "t1", "name": "a", "arguments": {}},
                {"id": "t2", "name": "b", "arguments": {}},
            ],
            "meta": {},
        },
        # 只完成了 t1，t2 因中途停止缺失
        {"id": 4, "role": "tool", "tool_call_id": "t1", "tool_name": "a", "content": '{"ok":true}', "meta": {}},
        {"id": 5, "role": "user", "content": "继续", "tool_calls": [], "meta": {}},
    ]
    clean = sanitize_conversation(raw)
    assert [m["role"] for m in clean] == ["user", "assistant", "tool", "tool", "user"]
    assert clean[2]["tool_call_id"] == "t1"
    assert clean[3]["tool_call_id"] == "t2"
    assert '"interrupted": true' in clean[3]["content"]


def test_hub_malformed_auto_recovery_and_isolation(tmp_path: Path, monkeypatch) -> None:
    """引擎自愈：遇到残缺 DSML 自动纠错重试并无缝完成，不把乱码落库。"""
    app = create_app(state_dir=tmp_path / "state", mock=True)
    llm = _RecordingLLM([
        # 第 1 次吐出 malformed（模拟 DSML 残缺标签）
        ToolTurn(content="", tool_calls=[], protocol="native", malformed=True, malformed_reason="模型输出泄露了残缺的 DSML/工具调用控制标签"),
        # 自动纠错重试后恢复正常回复
        ToolTurn(content="已按原计划继续分析完成。", tool_calls=[], protocol="native"),
    ])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda task="": llm)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        sid = c.post("/api/hub/sessions", json={"title": "自愈测试"}).json()["session"]["id"]
        res = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "分析 DemoGame 汉化缺失", "sync": True})
        assert res.status_code == 200
        msgs = res.json()["messages"]
        assert len(llm.tool_calls_log) == 2
        assert "系统协议纠错" in llm.tool_calls_log[1]["messages"][-1]["content"]
        # 最终落库只有 user + 正常回复，没有任何 DSML 乱码消息
        assert msgs[-1]["role"] == "assistant"
        assert "已按原计划继续分析完成" in msgs[-1]["content"]
        assert not any("DSML" in m["content"] for m in msgs)

        # 再测连续 3 次全部 malformed：应落库明确中文报错且 exclude_from_llm=True，下轮追问不受污染
        llm2 = _RecordingLLM([
            ToolTurn(malformed=True, malformed_reason="DSML 泄露"),
            ToolTurn(malformed=True, malformed_reason="DSML 泄露"),
            ToolTurn(malformed=True, malformed_reason="DSML 泄露"),
            ToolTurn(content="已基于完整上下文继续推进。", tool_calls=[]),
        ])
        monkeypatch.setattr(app.state.ctx, "llm_for", lambda task="": llm2)
        r_fail = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "推进第二步", "sync": True})
        assert r_fail.status_code == 200
        # 第 2 次重试应自动切 force_json=True 兜底
        assert llm2.tool_calls_log[2]["force_json"] is True
        fail_msg = r_fail.json()["messages"][-1]
        assert fail_msg["meta"].get("exclude_from_llm") is True
        assert fail_msg["meta"].get("malformed") is True

        # 下一轮发「继续」，发给模型的历史中不含坏消息且保留前面正常历史
        r_cont = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "继续", "sync": True})
        assert r_cont.status_code == 200
        last_sent = llm2.tool_calls_log[-1]["messages"]
        assert any("分析 DemoGame 汉化缺失" in str(m.get("content") or "") for m in last_sent)
        assert not any("已自动纠错重试" in str(m.get("content") or "") for m in last_sent)


def test_task_plan_artifact_offload_and_manual_compaction(tmp_path: Path, monkeypatch) -> None:
    """Task Plan 持久化 + Artifact 卸载回看 + 手动滚动压缩 API 全链路验证。"""
    app = create_app(state_dir=tmp_path / "state", mock=True)
    # 构造 ArtifactStore 独立测试（含防路径穿越）
    art = ArtifactStore(tmp_path / "state")
    big_payload = {"ok": True, "lines": [f"line_{i}: some localization payload" for i in range(600)]}
    preview, meta = offload_tool_output(
        big_payload,
        artifact_store=art,
        session_id="hub-art-test",
        call_id="call_big_1",
        tool_name="extractor_read_code",
        max_chars=1500,
    )
    assert meta.get("artifact_id")
    assert meta["artifact_id"] in preview
    chunk = art.read_lines("hub-art-test", meta["artifact_id"], start_line=1, max_lines=10)
    assert chunk["ok"] is True and chunk["total_chars"] > 1500
    stub = micro_compact_tool_content("extractor_read_code", preview, meta)
    assert meta["artifact_id"] in stub

    llm = _RecordingLLM([
        # 第一轮：建立 Task Plan 后回复
        ToolTurn(
            content="先建立任务计划",
            tool_calls=[
                ToolCall(
                    id="p1",
                    name="update_task_plan",
                    arguments={
                        "goal": "规范化补齐 DemoGame 缺失汉化文本",
                        "steps": [
                            {"id": "s1", "title": "阅读交接文档", "status": "completed"},
                            {"id": "s2", "title": "扩展 demo-data 提取器", "status": "in_progress"},
                            {"id": "s3", "title": "增量同步至 ParaTranz", "status": "pending"},
                        ],
                        "notes": "绝不破坏已有 12000 条译文",
                    },
                )
            ],
        ),
        ToolTurn(content="已完成第一步调研，准备进入第二步。", tool_calls=[]),
        # 第二轮：用户说继续
        ToolTurn(content="已按计划推进第二步。", tool_calls=[]),
    ])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda task="": llm)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        sid = c.post("/api/hub/sessions", json={"title": "计划与压缩测试"}).json()["session"]["id"]
        r1 = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "帮我补齐 DemoGame 缺失文本", "sync": True})
        assert r1.status_code == 200

        det = c.get(f"/api/hub/sessions/{sid}").json()
        assert det["plan"]["goal"] == "规范化补齐 DemoGame 缺失汉化文本"
        assert len(det["plan"]["steps"]) == 3
        assert det["context"]["est_tokens"] > 0

        # 第二轮发「请继续执行任务」，System Prompt 必须注入 Task Plan
        r2 = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "请继续执行任务", "sync": True})
        assert r2.status_code == 200
        sys_msg = llm.tool_calls_log[-1]["messages"][0]["content"]
        assert "当前会话任务计划" in sys_msg
        assert "扩展 demo-data 提取器" in sys_msg

        # 手动调用 /compact 压缩较早轮次
        comp = c.post(f"/api/hub/sessions/{sid}/compact")
        assert comp.status_code == 200
        cdata = comp.json()
        assert cdata["compacted"] is True
        assert cdata["method"] == "llm"
        assert "DemoGame" in cdata["summary"]

        # 查询 /context 确认摘要与截止点已落库
        ctx_res = c.get(f"/api/hub/sessions/{sid}/context").json()
        assert ctx_res["context"]["has_summary"] is True
        assert ctx_res["context"]["compacted_until_id"] > 0
        assert "DemoGame" in ctx_res["summary"]


def test_auto_compaction_triggers_and_deterministic_fallback_when_llm_fails(tmp_path: Path, monkeypatch) -> None:
    """达到自动压缩软阈值时引擎自动滚动压缩；压缩模型报错时降级确定性摘要，绝不丢史或中断。"""
    import paratranz_agent.server.hub.context as hub_ctx

    app = create_app(state_dir=tmp_path / "state", mock=True)

    class _FailingCompactLLM(_RecordingLLM):
        def chat(self, messages: Sequence[dict], **kw: Any) -> str:
            raise RuntimeError("compact llm temporarily down")

    llm = _FailingCompactLLM([
        ToolTurn(content="已记下第一轮需求：修复 DemoGame 缺失提取器。", tool_calls=[]),
        ToolTurn(content="已基于自动摘要继续推进第二轮。", tool_calls=[]),
    ])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda task="": llm)
    # 调低自动压缩软阈值，使第二轮稳定触发自动压缩
    monkeypatch.setattr(hub_ctx, "SOFT_COMPACT_CHARS", 1200)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        sid = c.post("/api/hub/sessions", json={"title": "自动压缩测试"}).json()["session"]["id"]
        c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "任务A：补齐 DemoGame 缺失汉化条目并核验提取器 " + ("说明" * 200), "sync": True})
        r2 = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "请继续执行任务", "sync": True})
        assert r2.status_code == 200

        ctx_res = c.get(f"/api/hub/sessions/{sid}/context").json()
        assert ctx_res["context"]["has_summary"] is True
        assert "补齐 DemoGame 缺失汉化条目" in ctx_res["summary"]
        # 压缩模型失败后自动回退确定性摘要，依然保证主模型拿到完整交接信息
        last_sys = llm.tool_calls_log[-1]["messages"][0]["content"]
        assert "较早对话交接摘要" in last_sys
        assert "会话初始核心目标锚点" in last_sys
        assert llm.tool_calls_log[-1]["messages"][-1]["content"] == "请继续执行任务"


def test_adversarial_single_turn_manual_compact_actually_shrinks_and_preserves_tail(
    tmp_path: Path, monkeypatch
) -> None:
    """对抗审计回归 #1：单轮完成后点「压缩上下文」，不得回退重塞整轮历史，也不得在下轮静默丢弃未摘要尾部。"""
    app = create_app(state_dir=tmp_path / "state", mock=True)
    llm = _RecordingLLM([
        ToolTurn(
            content="先读一下项目概览",
            tool_calls=[ToolCall(id="c1", name="get_project_overview", arguments={})],
        ),
        ToolTurn(content="第一轮调研结论：发现了 3 处缺失提取。", tool_calls=[]),
        ToolTurn(content="第二轮已基于交接摘要继续推进。", tool_calls=[]),
    ])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda task="": llm)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        sid = c.post("/api/hub/sessions", json={"title": "单轮压缩测试"}).json()["session"]["id"]
        c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "检查 DemoGame 缺失提取器", "sync": True})
        before_ctx = c.get(f"/api/hub/sessions/{sid}/context").json()["context"]
        assert before_ctx["active_messages"] >= 4

        comp = c.post(f"/api/hub/sessions/{sid}/compact")
        assert comp.status_code == 200
        cdata = comp.json()
        assert cdata["compacted"] is True
        # 压缩后空闲态活跃消息必须归零，而非回退重塞整轮
        assert cdata["context"]["active_messages"] == 0
        assert cdata["context"]["has_summary"] is True

        # 下一轮追问「继续」，模型收到 [system(含摘要与初始目标锚点), user("继续")]，无丢史、无孤立消息
        r2 = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "继续", "sync": True})
        assert r2.status_code == 200
        sent = llm.tool_calls_log[-1]["messages"]
        assert [m["role"] for m in sent] == ["system", "user"]
        assert "较早对话交接摘要" in sent[0]["content"]
        assert "检查 DemoGame 缺失提取器" in sent[0]["content"]
        assert sent[1]["content"] == "继续"


def test_adversarial_artifact_char_offset_and_truncated_micro_compact_anchors(tmp_path: Path) -> None:
    """对抗审计回归 #2：超长单行/多行归档均可通过 start_line + char_offset 读完全文，且截断 JSON 微压缩不丢锚点。"""
    art = ArtifactStore(tmp_path / "state")
    huge_single_line = "X" * 18_000 + "TAIL_SENTINEL_999"
    payload = {
        "ok": True,
        "path": "addons/special/script.js",
        "extractor_id": "demo-data",
        "blob": huge_single_line,
    }
    preview, meta = offload_tool_output(
        payload,
        artifact_store=art,
        session_id="hub-art-adv",
        call_id="c_huge",
        tool_name="extractor_read_code",
        max_chars=1200,
    )
    aid = meta["artifact_id"]
    assert meta.get("anchors", {}).get("path") == "addons/special/script.js"
    # 微压缩截断 JSON 时仍必须保留 path / extractor_id / artifact_id 锚点
    stub = micro_compact_tool_content("extractor_read_code", preview, meta)
    stub_obj = json.loads(stub)
    assert stub_obj["path"] == "addons/special/script.js"
    assert stub_obj["extractor_id"] == "demo-data"
    assert stub_obj["artifact_id"] == aid

    # 沿 char_offset 翻页一定能读到超长单行末尾的 TAIL_SENTINEL_999
    p1 = art.read_lines("hub-art-adv", aid, start_line=1, max_lines=50, char_offset=0)
    assert p1["next_char_offset"] is not None
    p2 = art.read_lines("hub-art-adv", aid, start_line=1, max_lines=50, char_offset=p1["next_char_offset"])
    assert "TAIL_SENTINEL_999" in p2["content"]
    assert p2["next_char_offset"] is None


def test_adversarial_dsml_edge_cases_json_empty_and_no_consecutive_users(
    tmp_path: Path, monkeypatch
) -> None:
    """对抗审计回归 #3：DSML string=true 保留字符串；未闭合 DSML 与空 JSON 均判 malformed；重试与降级无连续 user。"""
    from paratranz_agent.llm import _chat_tools_via_json, _flatten_messages_for_json_protocol

    # 1) DSML parameter string="true" 保留数字为字符串
    dsml_str = (
        '<｜DSML｜invoke name="search_project_strings">'
        '<｜DSML｜parameter name="query" string="true">12345</｜DSML｜parameter>'
        '<｜DSML｜parameter name="limit" string="false">10</｜DSML｜parameter>'
        '</｜DSML｜invoke>'
    )
    calls, _ = extract_leaked_tool_calls(dsml_str)
    assert len(calls) == 1
    assert calls[0].arguments == {"query": "12345", "limit": 10}
    assert isinstance(calls[0].arguments["query"], str)

    # 2) 未闭合的 DSML invoke（流式截断）必须判 malformed，不能把残余片段当最终回复
    llm = OpenAICompatLLM(LLMCfg(base_url="http://127.0.0.1:9999/v1", model="ds-test", api_key="sk-test"))
    monkeypatch.setattr(
        llm,
        "_post_message",
        lambda body, *, allow_tools_fallback=False: {
            "role": "assistant",
            "content": '我来读文件<｜DSML｜invoke name="game_read"><｜DSML｜parameter name="path">js/app.js',
        },
    )
    tools = [{"type": "function", "function": {"name": "game_read", "description": "r", "parameters": {"type": "object", "properties": {}}}}]
    turn = llm.chat_tools([{"role": "system", "content": "s"}, {"role": "user", "content": "u"}], tools)
    assert turn.malformed is True
    llm.close()

    # 3) JSON 降级协议返回 {"reply": "", "tool_calls": []} 必须判 malformed，不把原始 JSON 当回复
    class _EmptyJsonLLM(BaseLLM):
        def chat(self, messages: Sequence[dict], **kw: Any) -> str:
            return '{"reply": "", "tool_calls": []}'

    t_empty = _chat_tools_via_json(_EmptyJsonLLM(), [{"role": "user", "content": "hi"}], tools)
    assert t_empty.malformed is True

    # 4) _flatten_messages_for_json_protocol 合并多条连续 tool 返回为单一 user，无连续同角色
    flat = _flatten_messages_for_json_protocol([
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "function": {"name": "a", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "1", "name": "a", "content": "r1"},
        {"role": "tool", "tool_call_id": "2", "name": "b", "content": "r2"},
        {"role": "user", "content": "u2"},
    ])
    for i in range(1, len(flat)):
        assert flat[i]["role"] != flat[i - 1]["role"], f"连续同角色: {flat}"

    # 5) _call_llm_with_recovery 首步重试不产生连续 user/user
    app = create_app(state_dir=tmp_path / "state", mock=True)
    rec = _RecordingLLM([
        ToolTurn(malformed=True, malformed_reason="DSML 泄露"),
        ToolTurn(content="恢复完成", tool_calls=[]),
    ])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda task="": rec)
    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        sid = c.post("/api/hub/sessions", json={"title": "无连续user"}).json()["session"]["id"]
        c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "检查项目", "sync": True})
        retry_msgs = rec.tool_calls_log[1]["messages"]
        assert [m["role"] for m in retry_msgs] == ["system", "user"]
        assert "检查项目" in retry_msgs[1]["content"] and "系统协议纠错" in retry_msgs[1]["content"]


def test_adversarial_single_turn_hard_limit_and_concurrent_compact_guard(
    tmp_path: Path, monkeypatch
) -> None:
    """对抗审计回归 #4：单轮爆 HARD_WINDOW_CHARS 时仍保留 user 与配对；并发手动压缩与发消息互斥返回 409。"""
    import threading

    # 1) 单轮 4 步大工具输出超过很小的 hard_window_chars，仍保留 user 且 tool_calls 1:1 成对
    raw_msgs = [
        {"id": 1, "role": "user", "content": "原始任务：排查回写问题", "tool_calls": [], "meta": {}},
        {"id": 2, "role": "assistant", "content": "", "tool_calls": [{"id": "t1", "name": "game_read", "arguments": {}}], "meta": {}},
        {"id": 3, "role": "tool", "tool_call_id": "t1", "tool_name": "game_read", "content": "A" * 6000, "meta": {"ok": True}},
        {"id": 4, "role": "assistant", "content": "", "tool_calls": [{"id": "t2", "name": "game_read", "arguments": {}}], "meta": {}},
        {"id": 5, "role": "tool", "tool_call_id": "t2", "tool_name": "game_read", "content": "B" * 6000, "meta": {"ok": True}},
    ]
    built = build_context_window(
        sess={"id": "s1", "summary": "", "extra": {}},
        raw_msgs=raw_msgs,
        system_prompt="SYS",
        hard_window_chars=4000,
        require_user=True,
    )
    assert built.messages[1]["role"] == "user"
    assert "排查回写问题" in built.messages[1]["content"]
    tool_msgs = [m for m in built.messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["t1", "t2"]

    # 2) 手动压缩进行中时，并发再点压缩或发消息均返回 409
    app = create_app(state_dir=tmp_path / "state", mock=True)
    started = threading.Event()
    release = threading.Event()

    class _SlowCompactLLM(_RecordingLLM):
        def chat(self, messages: Sequence[dict], **kw: Any) -> str:
            started.set()
            release.wait(timeout=5.0)
            return super().chat(messages, **kw)

    llm = _SlowCompactLLM([ToolTurn(content="第一轮完成。", tool_calls=[])])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda task="": llm)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        sid = c.post("/api/hub/sessions", json={"title": "并发互斥"}).json()["session"]["id"]
        c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "第一轮任务", "sync": True})

        res_box: dict[str, Any] = {}

        def _bg_compact() -> None:
            res_box["r"] = app.state.hub.compact_session(sid, manual=True)

        th = threading.Thread(target=_bg_compact, daemon=True)
        th.start()
        assert started.wait(timeout=3.0)
        try:
            r_dup = c.post(f"/api/hub/sessions/{sid}/compact")
            r_send = c.post(f"/api/hub/sessions/{sid}/messages", json={"text": "抢跑消息"})
            assert r_dup.status_code == 409
            assert r_send.status_code == 409
        finally:
            release.set()
            th.join(timeout=5.0)
        assert res_box["r"]["compacted"] is True
