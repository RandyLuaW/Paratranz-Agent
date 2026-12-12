"""Phase 3 回归测试：Layer 1 热插拔定制、Layer 2 本地源码自修改与回滚、手动优雅重启与 CLI 急救。"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from paratranz_agent import cli as cli_mod
from paratranz_agent.qa import check_blocked_review_safety, check_placeholders, run_qa
from paratranz_agent.server.app import create_app
from paratranz_agent.server.hub.permissions import needs_approval
from paratranz_agent.server.hub.self_patch import SelfPatchManager, register_self_patch_tools
from paratranz_agent.server.hub.tools_hub import HubToolContext


def test_layer1_custom_qa_rules_and_macros(tmp_path: Path) -> None:
    app = create_app(state_dir=tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        # 1. 非法正则返回 400
        bad = c.put("/api/hub/customizations/qa-rules", json={"extra_placeholders": ["[unclosed"]})
        assert bad.status_code == 400

        # 2. 保存自定义 QA 规则并热生效（使用不与内置 [tag] 重叠的 @@TOKEN@@ 占位符验证）
        rules = {
            "extra_placeholders": [r"@@[A-Z_]+@@"],
            "ignore_placeholders": ["[ignore_me]"],
            "forbidden_patterns": [
                {"pattern": r"机翻腔", "severity": "error", "message": "禁止出现机翻腔"}
            ],
        }
        r = c.put("/api/hub/customizations/qa-rules", json=rules)
        assert r.status_code == 200

        # 额外占位符被拦截（check_placeholders 与 check_blocked_review_safety 口径一致）
        ph_issues = check_placeholders("Hello @@HERO@@!", "你好！")
        assert any("placeholder_missing_custom1" == i.rule for i in ph_issues)
        assert check_placeholders("Hello @@HERO@@!", "你好 @@HERO@@！") == []
        assert check_blocked_review_safety("Hello @@HERO@@!", "你好！") != []
        assert check_blocked_review_safety("Hello @@HERO@@!", "你好 @@HERO@@！") == []

        # 免检占位符不误报（两处口径一致）
        assert check_placeholders("Click [ignore_me] now", "现在点击") == []
        assert check_blocked_review_safety("Click [ignore_me] now", "现在点击") == []

        # 禁用模式命中 ERROR
        rep = run_qa("Hello world", "这是机翻腔文本")
        assert rep.ok is False
        assert any(i.rule == "custom_forbidden" for i in rep.issues)

        # 3. 保存 Python 自定义宏（坏语法与工具名冲突均拦截）
        bad_m = c.post("/api/hub/customizations/macros", json={
            "id": "bad-py", "kind": "python", "script": "def x(:\n pass\n"
        })
        assert bad_m.status_code == 400

        good_m = c.post("/api/hub/customizations/macros", json={
            "id": "hello-macro",
            "name": "问候宏",
            "description": "打印项目问候",
            "kind": "python",
            "script": "import sys; print('MACRO_OK', ' '.join(sys.argv[1:]))\n",
        })
        assert good_m.status_code == 200

        # 规范化工具名冲突拦截（hello_macro 与 hello-macro 均映射到 macro_hello_macro）
        dup_m = c.post("/api/hub/customizations/macros", json={
            "id": "hello_macro", "kind": "command", "command": "echo hi"
        })
        assert dup_m.status_code == 400

        # 动态挂载为中台工具 macro_hello_macro
        info = c.get("/api/hub/info").json()
        tool_names = {t["name"] for t in info["tools"]}
        assert "macro_hello_macro" in tool_names

        # 通过 HTTP 运行宏：缺 accept_risk 被 400 拦住
        no_ack = c.post("/api/hub/customizations/macros/hello-macro/run", json={})
        assert no_ack.status_code == 400
        ran = c.post("/api/hub/customizations/macros/hello-macro/run", json={"accept_risk": True})
        assert ran.status_code == 200
        assert ran.json()["ok"] is True
        assert "MACRO_OK" in ran.json()["stdout"]

        # 删除宏后从中台卸载
        d = c.delete("/api/hub/customizations/macros/hello-macro")
        assert d.status_code == 200
        info2 = c.get("/api/hub/info").json()
        assert "macro_hello_macro" not in {t["name"] for t in info2["tools"]}

    # 关闭 app 后全局定制 QA 规则被清理，不串扰后续测试
    assert check_placeholders("Hello @@HERO@@!", "你好！") == []


def test_layer2_self_patch_guards_validation_rollback_and_cli(tmp_path: Path, monkeypatch) -> None:
    fake_pkg = tmp_path / "fake_pkg"
    (fake_pkg / "server" / "webui").mkdir(parents=True)
    (fake_pkg / "demo.py").write_text("VALUE = 1\n", encoding="utf-8")
    (fake_pkg / "server" / "webui" / "extra.js").write_text("const A = 1;\n", encoding="utf-8")

    state_dir = tmp_path / "state"
    app = create_app(state_dir=state_dir, mock=True)
    # 指向隔离的 fake_pkg，绝不碰真实源码
    mgr = SelfPatchManager(state_dir, pkg_root=fake_pkg, on_change=app.state.hub._emit)
    app.state.hub.self_patch = mgr
    app.state.hub.tools.unregister_category("self_patch")
    register_self_patch_tools(
        app.state.hub.tools,
        manager=mgr,
        settings_store=app.state.hub.store,
        redactor=app.state.ctx.redact,
    )

    tctx = HubToolContext(session_id="sp1", game_dir="", cancel_event=threading.Event(), approved=True)

    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        # 1. 总开关默认关闭：在 risk_fn 阶段就硬拒（不弹无效 L3 审批卡）
        for tname in ("software_patch", "software_write"):
            spec = app.state.hub.tools.get(tname)
            assert spec is not None
            try:
                spec.risk_fn({"path": "demo.py"}, tctx)
                raise AssertionError(f"总开关关闭时 {tname}.risk_fn 必须前置硬拒")
            except PermissionError:
                pass

        # 2. 开启总开关后再查：始终 L3，且未 approved 的 handler 二次硬拒
        put_s = c.put("/api/settings", json={"hub_self_patch_enabled": True})
        assert put_s.status_code == 200
        assert put_s.json()["settings"]["hub_self_patch_enabled"] is True

        for tname in ("software_patch", "software_write"):
            spec = app.state.hub.tools.get(tname)
            assert spec is not None
            lv, _ = spec.risk_fn({"path": "demo.py"}, tctx)
            assert lv == "L3"
            assert needs_approval(lv, permission_mode="autonomous", session_l2_allowed=True)

        unapproved_ctx = HubToolContext(session_id="sp1", game_dir="", cancel_event=threading.Event(), approved=False)
        try:
            app.state.hub.tools.get("software_patch").handler(
                {"path": "demo.py", "edits": [{"old_text": "VALUE = 1", "new_text": "VALUE = 2"}]},
                unapproved_ctx,
            )
            raise AssertionError("未经过 L3 审批卡 approved=True 必须拒绝执行")
        except PermissionError:
            pass

        # 3. 路径穿越与 __pycache__ 硬拒
        for bad_path in ("../escape.py", "__pycache__/demo.cpython-313.pyc", "demo.pyc"):
            try:
                app.state.hub.tools.get("software_write").handler({"path": bad_path, "content": "x=1"}, tctx)
                raise AssertionError(f"必须拒绝非法路径 {bad_path}")
            except ValueError:
                pass

        # 5. 坏 Python 语法被拒且原文件不变
        bad_py = app.state.hub.tools.get("software_patch").handler(
            {"path": "demo.py", "edits": [{"old_text": "VALUE = 1", "new_text": "VALUE = ("}]},
            tctx,
        )
        assert bad_py["ok"] is False and "语法校验失败" in bad_py["error"]
        assert (fake_pkg / "demo.py").read_text(encoding="utf-8") == "VALUE = 1\n"

        # 6. 修改前端 JS 不触发 restart_required
        ok_js = app.state.hub.tools.get("software_patch").handler(
            {"path": "server/webui/extra.js", "edits": [{"old_text": "const A = 1;", "new_text": "const A = 2;"}]},
            tctx,
        )
        assert ok_js["ok"] is True
        assert ok_js["restart_required"] is False
        assert (fake_pkg / "server" / "webui" / "extra.js").read_text(encoding="utf-8") == "const A = 2;\n"

        # 7. 修改后端 .py 触发 restart_required=True 并落盘快照
        ok_py = app.state.hub.tools.get("software_patch").handler(
            {"path": "demo.py", "edits": [{"old_text": "VALUE = 1", "new_text": "VALUE = 42"}], "reason": "定制常数"},
            tctx,
        )
        assert ok_py["ok"] is True
        assert ok_py["restart_required"] is True
        pid_py = ok_py["patch"]["patch_id"]
        assert (fake_pkg / "demo.py").read_text(encoding="utf-8") == "VALUE = 42\n"

        # 8. 新建源码文件，后续测试 rollback-all 能自动删除新建文件
        ok_new = app.state.hub.tools.get("software_write").handler(
            {"path": "custom_helper.py", "content": "HELPER = True\n", "reason": "新增辅助模块"},
            tctx,
        )
        assert ok_new["ok"] is True
        assert (fake_pkg / "custom_helper.py").is_file()

        # 9. HTTP 接口查列表、查 Diff、单个回滚
        sp_list = c.get("/api/hub/self-patches").json()
        assert sp_list["enabled"] is True
        assert sp_list["restart_required"] is True
        assert sp_list["active_count"] == 3

        diff_res = c.get(f"/api/hub/self-patches/{pid_py}/diff").json()
        assert "+VALUE = 42" in diff_res["diff"]

        rb_one = c.post(f"/api/hub/self-patches/{pid_py}/rollback")
        assert rb_one.status_code == 200
        assert (fake_pkg / "demo.py").read_text(encoding="utf-8") == "VALUE = 1\n"

        # 10. 命令行急救 `ptz self-patch list` & `rollback --all`
        monkeypatch.setattr(
            "paratranz_agent.server.hub.self_patch.PACKAGE_ROOT",
            fake_pkg,
        )
        runner = CliRunner()
        r_list = runner.invoke(cli_mod.app, ["self-patch", "list", "--state-dir", str(state_dir), "--json"])
        assert r_list.exit_code == 0, r_list.output
        assert json.loads(r_list.output)["active_count"] == 2

        r_rb = runner.invoke(cli_mod.app, ["self-patch", "rollback", "--all", "--state-dir", str(state_dir), "--json"])
        assert r_rb.exit_code == 0, r_rb.output
        assert json.loads(r_rb.output)["count"] == 2
        assert (fake_pkg / "server" / "webui" / "extra.js").read_text(encoding="utf-8") == "const A = 1;\n"
        assert not (fake_pkg / "custom_helper.py").exists()


def test_manual_restart_endpoint_and_no_agent_auto_restart(tmp_path: Path) -> None:
    app = create_app(state_dir=tmp_path / "state", mock=True)
    with TestClient(app, base_url="http://127.0.0.1:8787") as c:
        # 1. Agent 中台绝不暴露任何自动重启工具
        tool_names = {t["name"] for t in c.get("/api/hub/info").json()["tools"]}
        assert not any("restart" in n for n in tool_names)

        # 2. 未挂载 serve() 回调时返回 supported=False
        r0 = c.post("/api/system/restart", json={})
        assert r0.status_code == 200
        assert r0.json()["supported"] is False

        # 3. 挂上回调后：正常触发
        called = {"n": 0}
        app.state.request_restart = lambda: called.__setitem__("n", called["n"] + 1)
        r1 = c.post("/api/system/restart", json={})
        assert r1.status_code == 200
        assert r1.json()["ok"] is True and r1.json()["restarting"] is True
        assert called["n"] == 1

        # 4. 存在运行中任务时默认 409 拦截，force=True 才放行
        orig_list = app.state.runner.list_jobs
        app.state.runner.list_jobs = lambda limit=50: [{"id": "j1", "tool": "translate", "status": "running"}]
        try:
            r_busy = c.post("/api/system/restart", json={"force": False})
            assert r_busy.status_code == 409
            assert called["n"] == 1
            r_force = c.post("/api/system/restart", json={"force": True})
            assert r_force.status_code == 200
            assert called["n"] == 2
        finally:
            app.state.runner.list_jobs = orig_list

        # 5. 回归验证 list_jobs 工具与 run_software_tool 保留参数拦截
        tctx = HubToolContext(session_id="s-audit", game_dir="", cancel_event=threading.Event(), approved=True)
        lj = app.state.hub.tools.get("list_jobs").handler({"limit": 10}, tctx)
        assert "jobs" in lj
        bad_res = app.state.hub.tools.get("run_software_tool").handler(
            {"tool": "qa_check", "args": {"ctx": "hijack", "original": "a", "translation": "b"}},
            tctx,
        )
        assert bad_res["ok"] is False and "保留字段" in bad_res["error"]

    # 保持 sys 可用性断言，防止无用导入
    assert sys.executable
