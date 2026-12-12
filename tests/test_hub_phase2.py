"""Phase 2 回归测试：游戏工作区读写/备份还原、提取器源码直改试跑、受控完整本机命令执行。"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path
from typing import Any, Sequence

from fastapi.testclient import TestClient

from paratranz_agent.llm import BaseLLM, ToolCall, ToolTurn
from paratranz_agent.server.app import create_app
from paratranz_agent.server.hub.shell import classify_command_risk, run_controlled_command
from paratranz_agent.server.hub.tools_hub import HubToolContext


class _ScriptedLLM(BaseLLM):
    name = "scripted-p2"

    def __init__(self, turns: list[ToolTurn]) -> None:
        super().__init__()
        self._turns = list(turns)

    def chat(self, messages: Sequence[dict], **kw: Any) -> str:
        return "done"

    def chat_tools(self, messages: Sequence[dict[str, Any]], tools: Sequence[dict[str, Any]], **kw: Any) -> ToolTurn:
        return self._turns.pop(0) if self._turns else ToolTurn(content="全部完成。", tool_calls=[])


def _make_sample_game(tmp_path: Path) -> Path:
    gdir = tmp_path / "sample_game"
    (gdir / "data").mkdir(parents=True)
    (gdir / "data" / "Actors.json").write_text(
        json.dumps([{"id": 1, "name": "Hero", "note": "Main hero"}], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (gdir / "js").mkdir(parents=True)
    (gdir / "js" / "main.js").write_text("function greet() { return 'Hello'; }\n", encoding="utf-8")
    (gdir / ".env").write_text("SECRET_TOKEN=super-secret-value\n", encoding="utf-8")
    return gdir


def test_workspace_read_search_patch_write_backup_and_restore(tmp_path: Path) -> None:
    app = create_app(state_dir=tmp_path / "state", mock=True)
    gdir = _make_sample_game(tmp_path)
    hub = app.state.hub
    tctx = HubToolContext(session_id="s1", game_dir=str(gdir), cancel_event=threading.Event(), approved=True)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        # 1. game_tree 忽略 .env
        tree = hub.tools.get("game_tree").handler({}, tctx)
        assert tree["ok"] is True
        paths = {e["path"] for e in tree["entries"]}
        assert "data/Actors.json" in paths
        assert ".env" not in paths

        # 2. game_read 拒绝 .env 与路径穿越
        try:
            hub.tools.get("game_read").handler({"path": ".env"}, tctx)
            raise AssertionError("必须拒绝读取 .env")
        except PermissionError:
            pass
        try:
            hub.tools.get("game_read").handler({"path": "../outside.txt"}, tctx)
            raise AssertionError("必须拒绝路径穿越")
        except ValueError:
            pass

        rd = hub.tools.get("game_read").handler({"path": "js/main.js", "start_line": 1, "max_lines": 10}, tctx)
        assert rd["ok"] is True and "Hello" in rd["content"]

        # 3. game_search 命中目标且不扫 .env
        sr = hub.tools.get("game_search").handler({"query": "Hero"}, tctx)
        assert sr["ok"] is True and any(m["path"] == "data/Actors.json" for m in sr["matches"])
        sr_sec = hub.tools.get("game_search").handler({"query": "super-secret-value"}, tctx)
        assert sr_sec["matches"] == []

        # 4. game_patch 语法校验拦截坏 JSON，合法修改成功并留备份
        bad_patch = hub.tools.get("game_patch").handler(
            {"path": "data/Actors.json", "edits": [{"old_text": '"Hero"', "new_text": '"Hero'}]},
            tctx,
        )
        assert bad_patch["ok"] is False and "语法" in bad_patch["error"]

        good_patch = hub.tools.get("game_patch").handler(
            {"path": "data/Actors.json", "edits": [{"old_text": '"Hero"', "new_text": '"勇者"'}]},
            tctx,
        )
        assert good_patch["ok"] is True
        bak_patch = good_patch["backup_id"]
        assert "勇者" in (gdir / "data" / "Actors.json").read_text(encoding="utf-8")

        # 5. game_write 新建汉化辅助文件并留备份
        wr = hub.tools.get("game_write").handler(
            {"path": "js/cn_font_patch.js", "content": "const CN_FONT = 'SimHei';\n"},
            tctx,
        )
        assert wr["ok"] is True and wr["created"] is True
        bak_new = wr["backup_id"]
        assert (gdir / "js" / "cn_font_patch.js").is_file()

        # 6. 通过 HTTP API 列出并还原备份
        baks = c.get("/api/hub/backups").json()["backups"]
        assert len(baks) >= 2
        r1 = c.post(f"/api/hub/backups/{bak_patch}/restore")
        assert r1.status_code == 200 and r1.json()["action"] == "restored"
        assert "Hero" in (gdir / "data" / "Actors.json").read_text(encoding="utf-8")

        r2 = c.post(f"/api/hub/backups/{bak_new}/restore")
        assert r2.status_code == 200 and r2.json()["action"] == "removed_created_file"
        assert not (gdir / "js" / "cn_font_patch.js").exists()

        # 7. local_read_file 可按绝对路径只读游戏目录外的说明文档，并硬拒敏感文件
        ext_doc = tmp_path / "external_notes" / "README.md"
        ext_doc.parent.mkdir(parents=True)
        ext_doc.write_text("# 汉化说明\n缺失词条清单\n", encoding="utf-8")
        lr = hub.tools.get("local_read_file").handler({"path": str(ext_doc)}, tctx)
        assert lr["ok"] is True and "缺失词条清单" in lr["content"]
        try:
            hub.tools.get("local_read_file").handler({"path": str(gdir / ".env")}, tctx)
            raise AssertionError("local_read_file 必须拒绝 .env")
        except PermissionError:
            pass


def test_extractor_read_write_and_trial_run(tmp_path: Path) -> None:
    app = create_app(state_dir=tmp_path / "state", mock=True)
    gdir = _make_sample_game(tmp_path)
    hub = app.state.hub
    tctx = HubToolContext(session_id="s2", game_dir=str(gdir), cancel_event=threading.Event(), approved=True)

    with TestClient(app, base_url="http://127.0.0.1:8787"):
        # 读取内置 generic-json 提取器源码
        rd = hub.tools.get("extractor_read_code").handler({"extractor_id": "generic-json"}, tctx)
        assert rd["ok"] is True and "generic-json" in rd["extractor_yaml"]

        # 写坏语法的提取器应被拦截
        bad = hub.tools.get("extractor_write_code").handler(
            {"extractor_id": "custom-sample", "code": "def broken(:\n    pass\n"},
            tctx,
        )
        assert bad["ok"] is False and "语法错误" in bad["error"]

        # 写合法自定义提取器并试跑
        good_code = (
            "import argparse, json\n"
            "from pathlib import Path\n"
            "ap = argparse.ArgumentParser()\n"
            "ap.add_argument('--input', required=True)\n"
            "ap.add_argument('--output', required=True)\n"
            "args, _ = ap.parse_known_args()\n"
            "data = json.loads((Path(args.input) / 'data' / 'Actors.json').read_text(encoding='utf-8'))\n"
            "with open(args.output, 'w', encoding='utf-8') as f:\n"
            "    for idx, it in enumerate(data):\n"
            "        f.write(json.dumps({'key': f'data/Actors.json::[{idx}].name', 'original': it['name'], 'context': ''}, ensure_ascii=False) + '\\n')\n"
        )
        wr = hub.tools.get("extractor_write_code").handler(
            {"extractor_id": "custom-sample", "name": "Custom Sample", "code": good_code},
            tctx,
        )
        assert wr["ok"] is True

        # 再次修改同一提取器会归档旧版到 .backup/
        wr2 = hub.tools.get("extractor_write_code").handler(
            {"extractor_id": "custom-sample", "code": good_code + "# v2\n"},
            tctx,
        )
        assert wr2["ok"] is True and wr2["backup"]

        # 立刻经由 run_software_tool 试跑提取
        run_res = hub.tools.get("run_software_tool").handler(
            {"tool": "extract", "args": {"extractor_id": "custom-sample"}, "wait": True, "timeout_seconds": 30},
            tctx,
        )
        assert run_res["ok"] is True
        assert run_res["job"]["result"]["entries"] == 1


def test_shell_command_risk_env_scrub_and_timeout(tmp_path: Path, monkeypatch) -> None:
    # 风险定级：常规命令 L2，高危破坏 / 探测凭据 L3
    assert classify_command_risk("python --version")[0] == "L2"
    assert classify_command_risk("rm -rf /tmp/foo")[0] == "L3"
    assert classify_command_risk("type .ptz-state\\settings.json")[0] == "L3"
    assert classify_command_risk("Remove-Item -Recurse -Force C:\\x")[0] == "L3"

    # 凭据环境变量剥离 + 输出脱敏
    monkeypatch.setenv("PTZ_API_TOKEN", "ptz-secret-999")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-888")
    py = f'"{sys.executable}"'
    res = run_controlled_command(
        f"{py} -c \"import os; print('T=', os.getenv('PTZ_API_TOKEN', 'NONE'), 'K=', os.getenv('OPENAI_API_KEY', 'NONE'), 'RAW=secret123')\"",
        cwd=tmp_path,
        timeout_seconds=15,
        redactor=lambda s: s.replace("secret123", "***"),
    )
    assert res["ok"] is True
    assert "T= NONE" in res["stdout"]
    assert "K= NONE" in res["stdout"]
    assert "secret123" not in res["stdout"]
    assert "***" in res["stdout"]

    # 超时强杀
    res_to = run_controlled_command(
        f'{py} -c "import time; time.sleep(10)"',
        cwd=tmp_path,
        timeout_seconds=1,
    )
    assert res_to["ok"] is False
    assert res_to["timed_out"] is True


def test_hub_e2e_phase2_in_autonomous_mode(tmp_path: Path, monkeypatch) -> None:
    app = create_app(state_dir=tmp_path / "state", mock=True)
    gdir = _make_sample_game(tmp_path)
    py = f'"{sys.executable}"'
    llm = _ScriptedLLM([
        ToolTurn(
            content="我先看游戏目录并用本地命令检查环境。",
            tool_calls=[
                ToolCall(id="p1", name="game_tree", arguments={}),
                ToolCall(id="p2", name="run_local_command", arguments={"command": f'{py} -c "print(12345)"'}),
            ],
        ),
        ToolTurn(content="环境检查通过，输出 12345。", tool_calls=[]),
    ])
    monkeypatch.setattr(app.state.ctx, "llm_for", lambda task="": llm)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        sess = c.post(
            "/api/hub/sessions",
            json={"title": "P2测试", "permission_mode": "autonomous", "game_dir": str(gdir)},
        ).json()["session"]
        r = c.post(f"/api/hub/sessions/{sess['id']}/messages", json={"text": "检查游戏目录和 Python", "sync": True})
        assert r.status_code == 200
        msgs = r.json()["messages"]
        assert any(m["role"] == "tool" and m["tool_name"] == "run_local_command" and "12345" in m["content"] for m in msgs)
        assert "12345" in msgs[-1]["content"]
