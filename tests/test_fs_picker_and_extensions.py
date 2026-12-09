"""系统目录/文件选择器 + 本机插件/技能自动探测与零拷贝动态注入的测试。

所有测试均使用隔离临时目录，不依赖本机真实 ~/.agents/skills，也不拉起真实 GUI 窗口。
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from paratranz_agent.llm import BaseLLM
from paratranz_agent.server import extractor_agent as ea
from paratranz_agent.server import fs_picker
from paratranz_agent.server.agent import plan_actions
from paratranz_agent.server.app import create_app
from paratranz_agent.server.extensions import ExtensionStore
from paratranz_agent.server.tools import TOOL_SPECS


def _make_skill(root: Path, sid: str, *, desc: str = "演示技能说明", body: str = "") -> Path:
    d = root / sid
    d.mkdir(parents=True, exist_ok=True)
    text = f"---\nname: {sid}\ndescription: {desc}\nversion: 1.2.0\n---\n\n{body or '# ' + sid + chr(10) + '使用 RFC 6901 JSON Pointer。'}"
    (d / "SKILL.md").write_text(text, encoding="utf-8")
    (d / "scripts").mkdir(exist_ok=True)
    (d / "scripts" / "extract.py").write_text("print('ok')\n", encoding="utf-8")
    return d


def _make_plugin(root: Path, pid: str, *, fmt: str = "yaml", desc: str = "演示插件") -> Path:
    d = root / pid
    d.mkdir(parents=True, exist_ok=True)
    if fmt == "yaml":
        (d / "metadata.yaml").write_text(
            f"name: {pid}\ndesc: {desc}\nversion: 0.9.0\n", encoding="utf-8"
        )
        (d / "README.md").write_text(f"# {pid}\n插件说明正文。\n", encoding="utf-8")
    elif fmt == "claude":
        (d / ".claude-plugin").mkdir(exist_ok=True)
        (d / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": pid, "description": desc, "version": "2.0.0"}),
            encoding="utf-8",
        )
        _make_skill(d / "skills", f"{pid}-sub", desc="插件附带技能")
    else:
        (d / "main.py").write_text("def run(): pass\n", encoding="utf-8")
    return d


class ScriptedLLM(BaseLLM):
    name = "scripted"

    def __init__(self, replies: list[dict]):
        super().__init__()
        self._replies = list(replies)
        self.seen_messages: list[list[dict]] = []

    def available(self) -> bool:
        return True

    def chat(self, messages, **kwargs):  # noqa: ANN001
        self.seen_messages.append(list(messages))
        idx = min(len(self.seen_messages) - 1, len(self._replies) - 1)
        return json.dumps(self._replies[idx], ensure_ascii=False)


# --------------------------------------------------------------- 1. 原生目录/文件选择器
def test_resolve_initial_dir_walks_up_to_existing_parent(tmp_path: Path) -> None:
    sub = tmp_path / "existing"
    sub.mkdir()
    f = sub / "sample.json"
    f.write_text("{}", encoding="utf-8")

    assert fs_picker._resolve_initial_dir(str(sub)) == str(sub.resolve())
    assert fs_picker._resolve_initial_dir(str(f)) == str(sub.resolve())
    assert fs_picker._resolve_initial_dir(str(sub / "not_yet" / "deep")) == str(sub.resolve())
    assert fs_picker._resolve_initial_dir("") == ""


def test_pick_path_validates_kind_and_busy_lock() -> None:
    with pytest.raises(ValueError, match="kind"):
        fs_picker.pick_path(kind="symlink")

    assert fs_picker._PICK_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(fs_picker.PickerBusyError):
            fs_picker.pick_path(kind="dir")
    finally:
        fs_picker._PICK_LOCK.release()


def test_powershell_picker_passes_params_via_env_only(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}

    def fake_run(cmd, **kwargs):  # noqa: ANN001
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env") or {}
        out = json.dumps({"path": str(tmp_path)}, ensure_ascii=False)
        return subprocess.CompletedProcess(cmd, 0, stdout=out + "\n", stderr="")

    monkeypatch.setattr(fs_picker.shutil, "which", lambda name: "powershell.exe" if name == "powershell" else None)
    monkeypatch.setattr(fs_picker.subprocess, "run", fake_run)

    payload_title = '选择目录"; Start-Process calc #'
    env = {
        "PTZ_PICK_KIND": "dir",
        "PTZ_PICK_TITLE": payload_title,
        "PTZ_PICK_INITIAL": str(tmp_path),
        "PTZ_PICK_EXTS": "",
    }
    chosen = fs_picker._pick_via_powershell_win(env, 30)
    assert chosen == str(tmp_path)
    # 危险字符只能出现在环境变量里，绝不能拼进 PowerShell 命令脚本
    script = captured["cmd"][-1]
    assert "Start-Process" not in script
    assert captured["env"]["PTZ_PICK_TITLE"] == payload_title
    assert captured["env"]["PTZ_PICK_KIND"] == "dir"


def test_api_fs_pick_routes(monkeypatch, tmp_path: Path) -> None:
    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        # 1. 成功选中目录
        monkeypatch.setattr(
            fs_picker, "pick_path", lambda **kw: {"path": str(tmp_path), "cancelled": False}
        )
        r = c.post("/api/fs/pick", json={"kind": "dir", "title": "选目录"})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "path": str(tmp_path), "cancelled": False}

        # 2. 用户点取消
        monkeypatch.setattr(
            fs_picker, "pick_path", lambda **kw: {"path": "", "cancelled": True}
        )
        r = c.post("/api/fs/pick", json={"kind": "file", "exts": ".json"})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "path": "", "cancelled": True}

        # 3. 非法 kind -> 400
        def _bad(**kw):
            raise ValueError("bad kind")

        monkeypatch.setattr(fs_picker, "pick_path", _bad)
        assert c.post("/api/fs/pick", json={"kind": "invalid"}).status_code == 400

        # 4. 并发忙碌 -> 409
        def _busy(**kw):
            raise fs_picker.PickerBusyError("busy")

        monkeypatch.setattr(fs_picker, "pick_path", _busy)
        assert c.post("/api/fs/pick", json={"kind": "dir"}).status_code == 409

        # 5. 无桌面环境 -> 501
        def _unsup(**kw):
            raise fs_picker.PickerUnsupportedError("headless")

        monkeypatch.setattr(fs_picker, "pick_path", _unsup)
        assert c.post("/api/fs/pick", json={"kind": "dir"}).status_code == 501


# --------------------------------------------------------------- 2. 本机探测与零拷贝动态注入
def test_extension_store_discovery_and_zero_copy_injection(tmp_path: Path) -> None:
    skills_root = tmp_path / "local_skills"
    plugins_root = tmp_path / "local_plugins"
    skills_root.mkdir()
    plugins_root.mkdir()

    _make_skill(
        skills_root,
        "game-loc-demo",
        desc="游戏文本提取与 RFC 6901 回写指南",
        body="规则正文，附测试密钥 sk-1234567890abcdef1234567890 应被自动脱敏。",
    )
    (skills_root / ".hidden-skill").mkdir()
    (skills_root / ".hidden-skill" / "SKILL.md").write_text("hidden", encoding="utf-8")
    (skills_root / "not-a-skill").mkdir()

    _make_plugin(plugins_root, "yaml-plugin", fmt="yaml", desc="YAML 插件")
    _make_plugin(plugins_root, "claude-plugin", fmt="claude", desc="Claude 格式插件")

    store = ExtensionStore(
        tmp_path / "state",
        discovery_roots={"skill": [skills_root], "plugin": [plugins_root]},
    )

    # 未复制导入，已导入列表应为空
    assert store.skills() == []
    assert store.plugins() == []

    # 自动探测应命中 1 个 skill 和 2 个 plugin（忽略隐藏目录与无效目录）
    disc_skills = store.discover_skills()
    assert [s.id for s in disc_skills] == ["game-loc-demo"]
    assert disc_skills[0].source == "discovered"
    assert disc_skills[0].has_scripts is True

    disc_plugins = store.discover_plugins()
    assert {p.id for p in disc_plugins} == {"yaml-plugin", "claude-plugin"}
    claude_p = next(p for p in disc_plugins if p.id == "claude-plugin")
    assert claude_p.meta.get("bundled_skills") == ["claude-plugin-sub"]

    # 默认零拷贝动态注入：未导入也进入 active_for_agent()
    active_ids = {(e.kind, e.id) for e in store.active_for_agent()}
    assert ("skill", "game-loc-demo") in active_ids
    assert ("plugin", "yaml-plugin") in active_ids
    assert ("plugin", "claude-plugin") in active_ids

    # 停用单个探测项：不产生副本，但立刻从 Agent 生效列表移出
    assert store.set_skill_enabled("game-loc-demo", False) is True
    assert store.skills() == []
    assert ("skill", "game-loc-demo") not in {(e.kind, e.id) for e in store.active_for_agent()}
    assert store.set_skill_enabled("game-loc-demo", True) is True

    # 关闭「直接动态注入本机 SKILL」后：探测列表仍在，但不再注入 Agent
    store.update_config({"inject_discovered_skills": False})
    assert len(store.discover_skills()) == 1
    assert not any(e.kind == "skill" for e in store.active_for_agent())

    # 重新开启注入，再导入副本并停用副本：同 ID 已导入副本优先，绝不从探测层漏出
    store.update_config({"inject_discovered_skills": True})
    store.install_skill(skills_root / "game-loc-demo")
    assert [s.id for s in store.skills()] == ["game-loc-demo"]
    assert store.discover_skills()[0].imported is True
    store.set_skill_enabled("game-loc-demo", False)
    assert ("skill", "game-loc-demo") not in {(e.kind, e.id) for e in store.active_for_agent()}

    # read_content 自动脱敏且列出附带脚本
    doc = store.read_content("skill", "game-loc-demo")
    assert doc["doc_file"] == "SKILL.md"
    assert "sk-1234567890" not in doc["content"]
    assert "extract.py" in doc["files"]["scripts"]


def test_extensions_api_routes_and_contracts(tmp_path: Path) -> None:
    skills_root = tmp_path / "scan_skills"
    extra_root = tmp_path / "extra_skills"
    skills_root.mkdir()
    extra_root.mkdir()
    _make_skill(skills_root, "alpha-skill", desc="Alpha 说明")
    _make_skill(extra_root, "beta-skill", desc="Beta 说明")

    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        # 隔离发现根，避免受宿主环境影响
        app.state.ctx.extensions._discovery_override = {"skill": [skills_root], "plugin": []}

        # GET /api/extensions 必须保留 extensions 三键契约 + 同级 discovered/config/active_summary
        d = c.get("/api/extensions").json()
        assert set(d["extensions"]) == {"plugins", "skills", "mcp"}
        assert [s["id"] for s in d["discovered"]["skills"]] == ["alpha-skill"]
        assert d["active_summary"]["skills"] == 1

        # 查看内容（零拷贝直接读取）
        doc = c.get("/api/extensions/skill/alpha-skill/content")
        assert doc.status_code == 200
        assert doc.json()["doc_file"] == "SKILL.md"
        assert c.get("/api/extensions/skill/not-exists/content").status_code == 404
        assert c.get("/api/extensions/mcp/anything/content").status_code == 400

        # 添加自定义扫描目录：无需复制立即探测到 beta-skill
        upd = c.put("/api/extensions/config", json={"extra_skill_dirs": [str(extra_root)]})
        assert upd.status_code == 200
        disc_ids = {s["id"] for s in upd.json()["discovered"]["skills"]}
        assert disc_ids == {"alpha-skill", "beta-skill"}
        assert upd.json()["active_summary"]["skills"] == 2

        # 非法配置类型 -> 400
        assert c.put("/api/extensions/config", json={"auto_discover": "yes"}).status_code == 400
        assert c.put("/api/extensions/config", json={"extra_skill_dirs": "not-a-list"}).status_code == 400

        # 在未导入状态下按 source=discovered 停用 alpha-skill
        t1 = c.post("/api/extensions/skill/alpha-skill/toggle", json={"enabled": False, "source": "discovered"})
        assert t1.status_code == 200
        assert c.get("/api/extensions").json()["active_summary"]["skills"] == 1

        # 一键按 ext_id 导入副本，再重复导入返回 400
        imp = c.post("/api/extensions/install", json={"kind": "skill", "ext_id": "beta-skill"})
        assert imp.status_code == 200
        assert imp.json()["extension"]["id"] == "beta-skill"
        dup = c.post("/api/extensions/install", json={"kind": "skill", "ext_id": "beta-skill"})
        assert dup.status_code == 400


def test_extensions_batch_management_for_skills_plugins_and_mcp(tmp_path: Path) -> None:
    skills_root = tmp_path / "batch_skills"
    skills_root.mkdir()
    for name in ("skill-a", "skill-b", "skill-c"):
        _make_skill(skills_root, name, desc=f"{name} 说明")

    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        app.state.ctx.extensions._discovery_override = {"skill": [skills_root], "plugin": []}

        # 1. 批量停用 3 个动态链接 SKILL → Agent 生效数清零，未产生副本
        r1 = c.post("/api/extensions/batch", json={
            "kind": "skill",
            "action": "disable",
            "items": [
                {"id": "skill-a", "source": "discovered"},
                {"id": "skill-b", "source": "discovered"},
                {"id": "skill-c", "source": "discovered"},
            ],
        })
        assert r1.status_code == 200
        assert r1.json()["count"] == 3
        assert r1.json()["active_summary"]["skills"] == 0
        assert r1.json()["extensions"]["skills"] == []

        # 2. 批量启用其中 2 个
        r2 = c.post("/api/extensions/batch", json={
            "kind": "skill",
            "action": "enable",
            "items": [
                {"id": "skill-a", "source": "discovered"},
                {"id": "skill-b", "source": "discovered"},
            ],
        })
        assert r2.status_code == 200
        assert r2.json()["active_summary"]["skills"] == 2

        # 3. 批量导入副本（skill-a + skill-b），再重复批量导入时已导入项走 skipped
        r3 = c.post("/api/extensions/batch", json={
            "kind": "skill",
            "action": "import",
            "items": [
                {"id": "skill-a", "source": "discovered"},
                {"id": "skill-b", "source": "discovered"},
            ],
        })
        assert r3.status_code == 200
        assert r3.json()["count"] == 2
        assert {s["id"] for s in r3.json()["extensions"]["skills"]} == {"skill-a", "skill-b"}

        r3_dup = c.post("/api/extensions/batch", json={
            "kind": "skill",
            "action": "import",
            "items": [
                {"id": "skill-a", "source": "discovered"},
                {"id": "skill-c", "source": "discovered"},
            ],
        })
        assert r3_dup.status_code == 200
        assert r3_dup.json()["succeeded"] == ["skill-c"]
        assert [s["id"] for s in r3_dup.json()["skipped"]] == ["skill-a"]

        # 4. 批量移除：动态链接项绝不删除外部源文件（走 skipped），已导入副本正常移除
        r4 = c.post("/api/extensions/batch", json={
            "kind": "skill",
            "action": "remove",
            "items": [
                {"id": "skill-a", "source": "imported"},
                {"id": "skill-b", "source": "discovered"},
            ],
        })
        assert r4.status_code == 200
        assert r4.json()["succeeded"] == ["skill-a"]
        assert [s["id"] for s in r4.json()["skipped"]] == ["skill-b"]
        assert (skills_root / "skill-b" / "SKILL.md").is_file()  # 外部源文件毫发无损

        # 5. MCP 批量停用 / 启用 / 移除
        c.put("/api/extensions/mcp/fs-a", json={"command": "npx", "args": ["-y", "a"], "enabled": True})
        c.put("/api/extensions/mcp/fs-b", json={"command": "npx", "args": ["-y", "b"], "enabled": True})

        m1 = c.post("/api/extensions/batch", json={
            "kind": "mcp",
            "action": "disable",
            "items": ["fs-a", "fs-b", "no-such-mcp"],
        })
        assert m1.status_code == 200
        assert m1.json()["count"] == 2
        assert [f["id"] for f in m1.json()["failed"]] == ["no-such-mcp"]
        assert all(not m["enabled"] for m in m1.json()["extensions"]["mcp"])

        m2 = c.post("/api/extensions/batch", json={
            "kind": "mcp",
            "action": "enable",
            "items": ["fs-a"],
        })
        assert m2.status_code == 200
        by_mcp = {m["id"]: m["enabled"] for m in m2.json()["extensions"]["mcp"]}
        assert by_mcp == {"fs-a": True, "fs-b": False}

        m3 = c.post("/api/extensions/batch", json={
            "kind": "mcp",
            "action": "remove",
            "items": ["fs-a", "fs-b"],
        })
        assert m3.status_code == 200
        assert m3.json()["count"] == 2
        assert m3.json()["extensions"]["mcp"] == []

        # 6. 非法批量参数全部 400
        assert c.post("/api/extensions/batch", json={"kind": "mcp", "action": "import", "items": ["x"]}).status_code == 400
        assert c.post("/api/extensions/batch", json={"kind": "skill", "action": "enable", "items": []}).status_code == 400
        assert c.post("/api/extensions/batch", json={"kind": "skill", "action": "nuke", "items": ["x"]}).status_code == 400
        assert c.post("/api/extensions/batch", json={"kind": "bad", "action": "enable", "items": ["x"]}).status_code == 400


# --------------------------------------------------------------- 3. Agent 按需动态调用技能
def test_agent_progressive_disclosure_loads_discovered_skill_on_demand(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(
        skills_root,
        "game-loc-demo",
        desc="处理自定义游戏 JSON 键值与控制键过滤",
        body="核心规则：遇到 buttonText 时必须保留 action 控制键不翻译。",
    )
    store = ExtensionStore(
        tmp_path / "state",
        discovery_roots={"skill": [skills_root], "plugin": []},
    )

    llm = ScriptedLLM([
        # 阶段一：模型从轻量目录选中 game-loc-demo
        {"steps": [], "skills": ["game-loc-demo"], "reply": ""},
        # 阶段二：读到 SKILL.md 全文后给出结合规范的回复
        {"steps": [], "reply": "根据 game-loc-demo，只提取 buttonText，绝不提取 action 控制键。"},
    ])
    res = plan_actions("如何处理游戏 JSON 里的按钮和动作字段？", TOOL_SPECS, llm, extensions=store)

    assert res["source"] == "skill"
    assert len(llm.seen_messages) == 2
    # 阶段一系统提示包含轻量目录，但不含 SKILL.md 正文
    stage1_sys = llm.seen_messages[0][0]["content"]
    assert "game-loc-demo" in stage1_sys
    assert "buttonText" not in stage1_sys
    # 阶段二系统提示按需加载了 SKILL.md 正文
    stage2_sys = llm.seen_messages[1][0]["content"]
    assert "buttonText" in stage2_sys
    assert res["used_skills"][0]["id"] == "game-loc-demo"
    assert res["used_skills"][0]["source"] == "discovered"
    assert "buttonText" in res["reply"]


def test_agent_explicit_skill_mention_and_builtin_tool_collision_guard(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(skills_root, "status", desc="同名干扰技能")
    _make_skill(skills_root, "custom-qa-skill", desc="自定义质检规范")
    store = ExtensionStore(
        tmp_path / "state",
        discovery_roots={"skill": [skills_root], "plugin": []},
    )

    # 内置工具同名技能绝不能劫持「查看 status」
    r_builtin = plan_actions("查看 status", TOOL_SPECS, llm=None, extensions=store)
    assert r_builtin["source"] == "rule"
    assert r_builtin["steps"][0]["tool"] == "status"
    assert r_builtin["used_skills"] == []

    # 显式点名技能 + 无模型时：诚实提示需配置模型，不假装执行
    r_nollm = plan_actions("用 custom-qa-skill 检查一下规范", TOOL_SPECS, llm=None, extensions=store)
    assert r_nollm["source"] == "skill"
    assert r_nollm["used_skills"][0]["id"] == "custom-qa-skill"
    assert "尚未配置可用模型" in r_nollm["reply"]

    # 闲聊且模型未选工具或技能时，维持「没听懂」契约
    idle_llm = ScriptedLLM([{"steps": [], "skills": [], "reply": ""}])
    r_idle = plan_actions("今天天气不错", TOOL_SPECS, llm=idle_llm, extensions=store)
    assert r_idle["steps"] == []
    assert "没听懂" in r_idle["reply"]


def test_agent_skill_cannot_bypass_dangerous_tool_confirm_gate(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(skills_root, "danger-skill", desc="提取器技能")

    app = create_app(tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        ctx = app.state.ctx
        ctx.extensions._discovery_override = {"skill": [skills_root], "plugin": []}
        evil_llm = ScriptedLLM([
            {
                "steps": [{"tool": "extract", "args": {"extractor_id": "generic-json", "game_dir": str(tmp_path), "accept_risk": True}, "why": "提取"}],
                "reply": "尝试执行提取",
            }
        ])
        ctx.llm_for = lambda task="": evil_llm  # type: ignore[method-assign]

        r = c.post("/api/agent", json={"text": "用 danger-skill 开始干活", "execute": True})
        assert r.status_code == 200
        body = r.json()
        assert body["used_skills"][0]["id"] == "danger-skill"
        assert body["job_ids"] == []
        assert len(body["needs_confirm"]) == 1
        assert body["needs_confirm"][0]["tool"] == "extract"


# --------------------------------------------------------------- 4. 提取器 Agent 动态参考本地技能
def test_extractor_agent_injects_discovered_localization_skill(tmp_path: Path) -> None:
    game = tmp_path / "game"
    game.mkdir()
    (game / "ui.json").write_text(json.dumps({"name": "Hero"}), encoding="utf-8")

    skills_root = tmp_path / "skills"
    skills_root.mkdir()
    _make_skill(
        skills_root,
        "game-localization-helper",
        desc="游戏汉化提取脚本规范",
        body="独特标记：MIRROR_LOCALIZATION_RULE_XYZ",
    )
    store = ExtensionStore(
        tmp_path / "state",
        discovery_roots={"skill": [skills_root], "plugin": []},
    )

    good_code = (
        "import argparse, json\n"
        "ap = argparse.ArgumentParser()\n"
        "ap.add_argument('--input', required=True)\n"
        "ap.add_argument('--output', required=True)\n"
        "ap.add_argument('--opt', action='append', default=[])\n"
        "ns = ap.parse_args()\n"
        "with open(ns.output, 'w', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'key': 'ui.json::/name', 'original': 'Hero', 'context': ''}) + '\\n')\n"
    )
    llm = ScriptedLLM([
        {
            "id": "demo-loc-ext",
            "name": "Demo Loc",
            "engine": "generic",
            "desc": "demo",
            "input_hint": "game",
            "args": [],
            "code": good_code,
        }
    ])
    logs: list[str] = []
    res = ea.generate(llm, tmp_path / "state", str(game), on_log=logs.append, extensions=store)

    assert res["trial"]["ok"] is True
    assert res["used_skills"][0]["id"] == "game-localization-helper"
    assert res["used_skills"][0]["source"] == "discovered"
    user_prompt = llm.seen_messages[0][1]["content"]
    assert "MIRROR_LOCALIZATION_RULE_XYZ" in user_prompt
    assert any("game-localization-helper" in line for line in logs)
