"""Agent 中台路由：多会话管理、多步对话、审批决策、项目长期记忆与工具目录。"""
from __future__ import annotations

from fastapi import FastAPI, HTTPException

from ..deps import Deps
from ..hub import PERMISSION_MODES, RISK_LABELS, RISK_LABELS_EN
from ..params import as_bool, as_int


def register(app: FastAPI, d: Deps) -> None:
    """把 Agent 中台路由挂到 app 上。"""
    hub = d.hub
    store = d.store

    @app.get("/api/hub/info")
    def hub_info() -> dict:
        s = store.load()
        masked = s.masked()
        available_models: list[dict] = []
        for p in masked.get("providers") or []:
            pid = p["id"]
            pname = p.get("name") or pid
            p_ok = bool(p.get("enabled") and p.get("has_key"))
            for m in p.get("models") or []:
                mid = m["id"]
                mname = m.get("name") or mid
                usable = bool(p_ok and m.get("enabled"))
                available_models.append({
                    "ref": f"{pid}::{mid}",
                    "provider_id": pid,
                    "provider_name": pname,
                    "model_id": mid,
                    "model_name": mname,
                    "label": f"{pname} / {mname}",
                    "usable": usable,
                })
        return {
            "ok": True,
            "permission_modes": list(PERMISSION_MODES),
            "default_permission_mode": s.hub_permission_mode,
            "max_steps": s.hub_max_steps,
            "self_patch_enabled": bool(s.hub_self_patch_enabled),
            "restart_required": bool(hub.self_patch.restart_required),
            "restart_files": list(hub.self_patch.restart_files),
            "risk_labels": RISK_LABELS,
            "risk_labels_en": RISK_LABELS_EN,
            "effective_models": {
                "agent": masked["effective"].get("agent", ""),
                "agent_note": masked["effective_note"].get("agent", ""),
                "agent_effort": masked["effective_effort"].get("agent", ""),
                "agent_sub": masked["effective"].get("agent_sub", ""),
                "agent_sub_note": masked["effective_note"].get("agent_sub", ""),
                "agent_sub_effort": masked["effective_effort"].get("agent_sub", ""),
            },
            "available_models": available_models,
            "reasoning_efforts": masked.get("reasoning_efforts") or [],
            "tools": hub.tools.catalog_summary(),
        }

    @app.get("/api/hub/sessions")
    def list_sessions() -> dict:
        return {"sessions": hub.list_sessions()}

    @app.post("/api/hub/sessions")
    def create_session(body: dict | None = None) -> dict:
        data = body or {}
        try:
            sess = hub.create_session(
                title=str(data.get("title") or "新会话"),
                permission_mode=data.get("permission_mode"),
                game_dir=str(data.get("game_dir") or ""),
                model_ref=str(data.get("model_ref") or ""),
                reasoning_effort=str(data.get("reasoning_effort") or ""),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "session": sess, "effective_llm": hub.resolve_session_llm_spec(sess)}

    @app.get("/api/hub/sessions/{session_id}")
    def get_session(session_id: str) -> dict:
        detail = hub.get_session_detail(session_id)
        if detail is None:
            raise HTTPException(404, f"会话不存在：{session_id}")
        return {"ok": True, **detail}

    @app.patch("/api/hub/sessions/{session_id}")
    def update_session(session_id: str, body: dict | None = None) -> dict:
        data = body or {}
        try:
            sess = hub.update_session(
                session_id,
                title=data.get("title") if "title" in data else None,
                permission_mode=data.get("permission_mode") if "permission_mode" in data else None,
                game_dir=data.get("game_dir") if "game_dir" in data else None,
                tools_protocol=data.get("tools_protocol") if "tools_protocol" in data else None,
                model_ref=data.get("model_ref") if "model_ref" in data else None,
                reasoning_effort=data.get("reasoning_effort") if "reasoning_effort" in data else None,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if sess is None:
            raise HTTPException(404, f"会话不存在：{session_id}")
        ctx_info = hub.get_session_context(session_id) or {}
        return {
            "ok": True,
            "session": sess,
            "effective_llm": hub.resolve_session_llm_spec(sess),
            "context": ctx_info.get("context"),
        }

    @app.delete("/api/hub/sessions/{session_id}")
    def delete_session(session_id: str) -> dict:
        ok = hub.delete_session(session_id)
        if not ok:
            raise HTTPException(404, f"会话不存在：{session_id}")
        return {"ok": True, "deleted": session_id}

    @app.post("/api/hub/sessions/{session_id}/messages")
    def send_message(session_id: str, body: dict) -> dict:
        data = body or {}
        text = str(data.get("text") or "").strip()
        if not text:
            raise HTTPException(400, "消息内容不能为空")
        sync = as_bool(data.get("sync"), name="sync", default=False)
        try:
            return hub.send_message(
                session_id,
                text,
                game_dir=data.get("game_dir") if "game_dir" in data else None,
                permission_mode=data.get("permission_mode") if "permission_mode" in data else None,
                sync=sync,
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/hub/sessions/{session_id}/stop")
    def stop_session(session_id: str) -> dict:
        if hub.hub_store.get_session(session_id) is None:
            raise HTTPException(404, f"会话不存在：{session_id}")
        stopped = hub.stop_session(session_id)
        return {"ok": True, "stopped": stopped}

    @app.get("/api/hub/sessions/{session_id}/context")
    def get_session_context(session_id: str) -> dict:
        detail = hub.get_session_context(session_id)
        if detail is None:
            raise HTTPException(404, f"会话不存在：{session_id}")
        return {"ok": True, **detail}

    @app.post("/api/hub/sessions/{session_id}/compact")
    def compact_session(session_id: str) -> dict:
        try:
            res = hub.compact_session(session_id, manual=True)
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True, **res}

    @app.post("/api/hub/approvals/{approval_id}")
    def decide_approval(approval_id: str, body: dict) -> dict:
        data = body or {}
        decision = str(data.get("decision") or "").strip().lower()
        allow_session = as_bool(data.get("allow_session"), name="allow_session", default=False)
        note = str(data.get("note") or "")
        try:
            updated = hub.decide_approval(
                approval_id,
                decision=decision,
                allow_session=allow_session,
                note=note,
            )
        except KeyError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "approval": updated}

    @app.get("/api/hub/memory")
    def get_memory() -> dict:
        pid = int(store.load().project_id or 0)
        return {"ok": True, **hub.memory.read(pid)}

    @app.put("/api/hub/memory")
    def put_memory(body: dict) -> dict:
        pid = int(store.load().project_id or 0)
        content = str((body or {}).get("content") or "")
        try:
            res = hub.memory.write(pid, content)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, **res}

    @app.get("/api/hub/backups")
    def get_workspace_backups(limit: int = 30) -> dict:
        from ..hub.workspace import list_workspace_backups

        rows = list_workspace_backups(d.ctx.state_dir, limit=max(1, min(100, int(limit))))
        return {"ok": True, "backups": rows}

    @app.post("/api/hub/backups/{backup_id}/restore")
    def post_restore_workspace_backup(backup_id: str) -> dict:
        from ..hub.workspace import restore_workspace_backup

        try:
            res = restore_workspace_backup(d.ctx.state_dir, backup_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, PermissionError) as exc:
            raise HTTPException(400, str(exc)) from exc
        d.ctx.logs.add(f"已还原工作区备份：{backup_id}", source="agent")
        return res

    # ------------------------------------------------------------ Layer 1 热插拔定制
    @app.get("/api/hub/customizations")
    def get_customizations() -> dict:
        return {"ok": True, **hub.customizer.snapshot()}

    @app.put("/api/hub/customizations/qa-rules")
    def put_custom_qa_rules(body: dict) -> dict:
        try:
            saved = hub.customizer.save_qa_rules(body or {})
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        d.ctx.logs.add("已更新 Layer 1 自定义 QA 规则（已热生效）", source="agent")
        return {"ok": True, "qa_rules": saved}

    @app.post("/api/hub/customizations/macros")
    def upsert_custom_macro_api(body: dict) -> dict:
        data = body or {}
        try:
            saved = hub.customizer.upsert_macro(
                macro_id=str(data.get("id") or ""),
                name=str(data.get("name") or ""),
                description=str(data.get("description") or ""),
                kind=str(data.get("kind") or "command"),
                command=str(data.get("command") or ""),
                script=str(data.get("script") or ""),
                enabled=as_bool(data.get("enabled"), name="enabled", default=True),
                timeout_seconds=as_int(data.get("timeout_seconds"), name="timeout_seconds", default=120),
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        d.ctx.logs.add(f"已保存 Layer 1 自定义宏：{saved['id']}", source="agent")
        return {"ok": True, "macro": saved, "macros": hub.customizer.list_macros()}

    @app.delete("/api/hub/customizations/macros/{macro_id}")
    def delete_custom_macro_api(macro_id: str) -> dict:
        try:
            ok = hub.customizer.delete_macro(macro_id)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not ok:
            raise HTTPException(404, f"自定义宏不存在：{macro_id}")
        d.ctx.logs.add(f"已删除 Layer 1 自定义宏：{macro_id}", source="agent")
        return {"ok": True, "deleted": macro_id, "macros": hub.customizer.list_macros()}

    @app.post("/api/hub/customizations/macros/{macro_id}/run")
    def run_custom_macro_api(macro_id: str, body: dict | None = None) -> dict:
        data = body or {}
        if not as_bool(data.get("accept_risk"), name="accept_risk", default=False):
            raise HTTPException(400, "运行自定义宏等于在本机执行命令或脚本，请先勾选风险确认（accept_risk=true）")
        try:
            res = hub.customizer.run_macro(
                macro_id,
                game_dir=str(data.get("game_dir") or ""),
                extra_args=str(data.get("extra_args") or ""),
            )
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return res

    # ------------------------------------------------------------ Layer 2 本地源码自修改
    @app.get("/api/hub/self-patches")
    def get_self_patches() -> dict:
        return {
            "ok": True,
            "enabled": bool(store.load().hub_self_patch_enabled),
            **hub.self_patch.status_snapshot(),
        }

    @app.get("/api/hub/self-patches/{patch_id}/diff")
    def get_self_patch_diff(patch_id: str) -> dict:
        try:
            diff = hub.self_patch.get_patch_diff(patch_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"ok": True, "patch_id": patch_id, "diff": diff}

    @app.post("/api/hub/self-patches/{patch_id}/rollback")
    def post_rollback_self_patch(patch_id: str) -> dict:
        try:
            res = hub.self_patch.rollback_patch(patch_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, PermissionError) as exc:
            raise HTTPException(400, str(exc)) from exc
        d.ctx.logs.add(f"已回滚 Layer 2 源码补丁：{patch_id}（{res.get('rel_path')}）", level="warn", source="agent")
        return res

    @app.post("/api/hub/self-patches/rollback-all")
    def post_rollback_all_self_patches() -> dict:
        res = hub.self_patch.rollback_all()
        d.ctx.logs.add(f"已一键回滚全部 Layer 2 源码补丁（{res.get('count', 0)} 项）", level="warn", source="agent")
        return res

    @app.post("/api/system/restart")
    def post_system_restart(body: dict | None = None) -> dict:
        """用户手动触发优雅重启（仅限前端按钮调用，Agent 工具层不暴露此能力）。"""
        data = body or {}
        force = as_bool(data.get("force"), name="force", default=False)
        active = [j for j in d.runner.list_jobs(limit=200) if j["status"] in ("running", "queued")]
        if active and not force:
            raise HTTPException(
                409,
                f"当前仍有 {len(active)} 个后台任务正在运行或排队，强制重启将中断它们；如确认重启请再次确认（force=true）",
            )
        cb = getattr(app.state, "request_restart", None)
        if cb is None:
            return {
                "ok": False,
                "supported": False,
                "message": "当前运行方式不支持自动重启，请在终端手动重启 ptz serve 或 web.bat 以应用后端代码改动。",
            }
        d.ctx.logs.add("收到用户手动重启请求，准备优雅重启 WebUI 服务…", level="warn", source="system")
        cb()
        return {
            "ok": True,
            "supported": True,
            "restarting": True,
            "message": "正在优雅重启服务，请等待 2~3 秒后自动重连…",
        }
