"""扩展管理：技能/插件的本机自动探测、动态链接注入、按需导入与 MCP 接入。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException

from ..deps import Deps
from ..params import as_bool


def register(app: FastAPI, d: Deps) -> None:
    """把本组路由挂到 app 上。"""
    ctx = d.ctx

    @app.get("/api/extensions")
    def list_extensions() -> dict:
        # 保留顶层 extensions 恰好三键（plugins / skills / mcp），
        # 本机探测、动态注入配置与 Agent 生效统计作为同级字段返回。
        return ctx.extensions.snapshot()

    @app.get("/api/extensions/discovered")
    def list_discovered_extensions() -> dict:
        snap = ctx.extensions.snapshot()
        return {
            "discovered": snap["discovered"],
            "config": snap["config"],
            "active_summary": snap["active_summary"],
        }

    @app.put("/api/extensions/config")
    def update_extension_config(body: dict) -> dict:
        if not isinstance(body, dict):
            raise HTTPException(400, "body 必须是对象")
        try:
            ctx.extensions.update_config(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        ctx.logs.add("更新本机扩展探测/动态注入配置", source="extension")
        return {"ok": True, **ctx.extensions.snapshot()}

    @app.post("/api/extensions/batch")
    def batch_extensions(body: dict) -> dict:
        """批量管理 SKILL / 插件 / MCP（启停 / 导入副本 / 移除）。"""
        if not isinstance(body, dict):
            raise HTTPException(400, "body 必须是对象")
        kind = str(body.get("kind") or "").strip()
        action = str(body.get("action") or "").strip()
        items = body.get("items")
        try:
            res = ctx.extensions.batch_action(kind, action, items)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        ctx.logs.add(
            f"批量管理 {kind} ({action})：成功 {res['count']}，跳过 {len(res['skipped'])}，失败 {len(res['failed'])}",
            source="extension",
        )
        return {"ok": True, **res, **ctx.extensions.snapshot()}

    @app.post("/api/extensions/install")
    def install_extension(body: dict) -> dict:
        """从本地目录（或本机探测项的 ext_id）导入副本。"""
        data = body or {}
        kind = data.get("kind")
        if kind not in ("plugin", "skill"):
            raise HTTPException(400, "kind 只能是 plugin 或 skill")
        path = str(data.get("path") or "").strip()
        if not path:
            ext_id = str(data.get("ext_id") or "").strip()
            if ext_id:
                cand = ctx.extensions.find_extension(kind, ext_id)
                if cand is None:
                    raise HTTPException(404, f"未找到本机 {kind}：{ext_id}")
                path = cand.path
        if not path:
            raise HTTPException(400, "缺少 path")
        try:
            ext = (
                ctx.extensions.install_plugin(path)
                if kind == "plugin"
                else ctx.extensions.install_skill(path)
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(400, f"复制目录失败：{exc}") from exc
        ctx.logs.add(f"导入 {kind}：{ext.id}", source="extension")
        return {"ok": True, "extension": ext.as_dict()}

    @app.get("/api/extensions/{kind}/{ext_id}/content")
    def read_extension_content(kind: str, ext_id: str) -> dict:
        if kind not in ("plugin", "skill"):
            raise HTTPException(400, f"仅支持查看 plugin 或 skill 内容，收到 {kind}")
        try:
            doc = ctx.extensions.read_content(kind, ext_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        return {"ok": True, **doc}

    @app.post("/api/extensions/{kind}/{ext_id}/toggle")
    def toggle_extension(kind: str, ext_id: str, body: dict) -> dict:
        data = body or {}
        try:
            enabled = as_bool(data.get("enabled", True), name="enabled")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        source = str(data.get("source") or "").strip()
        if source == "discovered" and kind in ("plugin", "skill"):
            ok = ctx.extensions.set_discovered_enabled(kind, ext_id, enabled)
        elif kind == "plugin":
            ok = ctx.extensions.set_plugin_enabled(ext_id, enabled)
        elif kind == "skill":
            ok = ctx.extensions.set_skill_enabled(ext_id, enabled)
        elif kind == "mcp":
            cfg = ctx.extensions._read_mcp()  # noqa: SLF001 - 同包内直接操作
            servers = cfg.get("servers") or {}
            if ext_id not in servers:
                raise HTTPException(404, "MCP 服务器不存在")
            servers[ext_id]["enabled"] = enabled
            ctx.extensions._write_mcp(cfg)  # noqa: SLF001
            ok = True
        else:
            raise HTTPException(400, f"未知类型 {kind}")
        if not ok:
            raise HTTPException(404, "扩展不存在")
        ctx.logs.add(f"扩展 {kind}/{ext_id} → {'启用' if enabled else '停用'}", source="extension")
        return {"ok": True}

    @app.delete("/api/extensions/{kind}/{ext_id}")
    def remove_extension(kind: str, ext_id: str) -> dict:
        if kind == "plugin":
            ok = ctx.extensions.remove_plugin(ext_id)
        elif kind == "skill":
            ok = ctx.extensions.remove_skill(ext_id)
        elif kind == "mcp":
            ok = ctx.extensions.remove_mcp(ext_id)
        else:
            raise HTTPException(400, f"未知类型 {kind}")
        if not ok:
            raise HTTPException(404, "扩展不存在")
        ctx.logs.add(f"移除扩展 {kind}/{ext_id}", level="warn", source="extension")
        return {"ok": True}

    @app.put("/api/extensions/mcp/{name}")
    def upsert_mcp(name: str, body: dict) -> dict:
        if not isinstance(body, dict):
            raise HTTPException(400, "body 必须是对象")
        ctx.extensions.upsert_mcp(name, body)
        return {"ok": True}
