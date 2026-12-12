"""Layer 2 本地软件源码自修改引擎（Self-Patch）：受控修改本机 Paratranz Agent 软件本身。

安全红线（全部落地在工具层，绝不靠前端隐藏按钮）：
1. **独立高危总开关**：必须由用户在设置页或中台经风险确认开启 `hub_self_patch_enabled=true`，
   关闭状态下 `software_patch` / `software_write` 直接硬拒；
2. **强制 L3 审批卡**：哪怕处于 `autonomous` 模式，任何修改软件源码的调用一律强制逐次弹出
   Unified Diff 审批卡，绝不静默自动放行；
3. **严格边界**：仅允许读写当前安装的 `paratranz_agent` 包目录内的源码/前端文件，拒绝穿越、
   越界符号链接、`__pycache__`、`.pyc` 与任何敏感凭据文件；
4. **落盘前硬校验**：`.py` 必过 `ast.parse` + `compile()`，`.json` 必过 `json.loads()`，
   `.js` 若本机存在 `node` 则必过 `node --check`；校验失败绝不落盘；
5. **写前全量快照 & 独立急救回滚**：每次写入前把原文件、SHA-256 与 Unified Diff 存档到
   `<state_dir>/self_patch_backups/<patch_id>/`，支持 WebUI 一键回滚、导出 `.patch`、以及
   独立 CLI `ptz self-patch rollback`（即使 WebUI 被改坏也能命令行秒恢复）；
6. **优雅重启由用户主导**：修改 `.py` 仅标 `restart_required=True` 并提示用户点「重启服务」，
   Agent 自身绝不擅自重启进程。
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from ..extraction.paths import check_id
from ..params import as_bool, as_int
from ..settings import SettingsStore
from .permissions import is_sensitive_path
from .tools_hub import HubToolContext, HubToolRegistry, HubToolSpec
from .workspace import _apply_patch_edits, _atomic_write_text

# 当前运行中的 paratranz_agent 包根目录（源码安装或免安装包 site-packages/paratranz_agent 均有效）
PACKAGE_ROOT = Path(__file__).resolve().parents[2]

_ALLOWED_WRITE_EXTS = frozenset({
    ".py", ".js", ".css", ".html", ".json", ".yaml", ".yml", ".txt", ".md",
})
_SKIP_DIRS = frozenset({"__pycache__", ".git", ".pytest_cache", ".ruff_cache"})
_MAX_FILE_BYTES = 1 * 1024 * 1024
_MAX_DIFF_CHARS = 32_000


def _resolve_pkg_file(pkg_root: Path, rel: str, *, state_dir: Path, must_exist: bool) -> Path:
    clean = str(rel or "").replace("\\", "/").strip().lstrip("/")
    if not clean or ":" in clean or ".." in clean.split("/"):
        raise ValueError(f"非法软件源码相对路径：{rel!r}")
    parts = clean.split("/")
    if any(p in _SKIP_DIRS or p.endswith(".pyc") for p in parts):
        raise ValueError(f"禁止操作缓存/字节码路径：{rel!r}")
    root_res = pkg_root.resolve()
    target = (root_res / clean).resolve()
    if target != root_res and root_res not in target.parents:
        raise ValueError(f"路径越界（超出 paratranz_agent 包目录）：{rel!r}")
    bad, reason = is_sensitive_path(target, state_dir=state_dir)
    if bad:
        raise PermissionError(reason)
    if must_exist and not target.is_file():
        raise FileNotFoundError(f"软件源码文件不存在：{clean}")
    return target


def _unified_diff(old: str, new: str, label: str) -> str:
    diff_lines = list(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/paratranz_agent/{label}",
            tofile=f"b/paratranz_agent/{label}",
            n=3,
        )
    )
    txt = "".join(diff_lines)
    if not txt:
        return "（内容无变化）"
    if len(txt) > _MAX_DIFF_CHARS:
        return txt[:_MAX_DIFF_CHARS] + f"\n... [Diff 已截断，总长 {len(txt)} 字符]"
    return txt


def validate_software_source(rel: str, content: str) -> str | None:
    """落盘前硬校验：不通过则返回错误信息并拒绝写入。"""
    ext = Path(rel).suffix.lower()
    if ext not in _ALLOWED_WRITE_EXTS:
        return f"不支持自修改该文件类型：{ext}（允许：{sorted(_ALLOWED_WRITE_EXTS)}）"
    if len(content.encode("utf-8")) > _MAX_FILE_BYTES:
        return f"文件体积超过 {_MAX_FILE_BYTES // 1024} KiB 上限"
    if ext == ".py":
        try:
            ast.parse(content, filename=rel)
            compile(content, rel, "exec")
        except SyntaxError as exc:
            return f"Python 语法校验失败（{rel}:{exc.lineno}）：{exc.msg}"
        return None
    if ext == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            return f"JSON 语法校验失败（{rel}:{exc.lineno}）：{exc.msg}"
        return None
    if ext == ".js":
        node = shutil.which("node")
        if node:
            fd, tmp_name = tempfile.mkstemp(prefix=".ptz-jschk-", suffix=".js")
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fp:
                    fp.write(content.encode("utf-8"))
                cp = subprocess.run(  # noqa: S603 - 参数固定
                    [node, "--check", str(tmp)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                )
                if cp.returncode != 0:
                    err = (cp.stderr or cp.stdout or "语法错误").strip()[:400]
                    return f"JS 语法校验失败（node --check）：{err}"
            finally:
                tmp.unlink(missing_ok=True)
        return None
    return None


class SelfPatchManager:
    """管理 Layer 2 软件源码自修改快照、回滚与重启提示状态。"""

    def __init__(
        self,
        state_dir: Path,
        *,
        pkg_root: Path | None = None,
        on_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.pkg_root = (pkg_root or PACKAGE_ROOT).resolve()
        self.backup_root = self.state_dir / "self_patch_backups"
        self._on_change = on_change
        self._lock = threading.RLock()
        self.restart_required = False
        self.restart_files: list[str] = []

    def _emit_change(self, action: str, payload: dict[str, Any]) -> None:
        if self._on_change is not None:
            try:
                self._on_change({
                    "type": "hub_self_patch",
                    "action": action,
                    "restart_required": self.restart_required,
                    "restart_files": list(self.restart_files),
                    **payload,
                })
            except Exception:  # noqa: BLE001
                pass

    def _mark_restart_if_py(self, rel: str) -> bool:
        need = Path(rel).suffix.lower() == ".py"
        if need:
            self.restart_required = True
            if rel not in self.restart_files:
                self.restart_files.append(rel)
        return need

    def list_patches(self, *, limit: int = 50) -> list[dict[str, Any]]:
        if not self.backup_root.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        for d in sorted(self.backup_root.iterdir(), reverse=True):
            mf = d / "manifest.json"
            if not mf.is_file():
                continue
            try:
                data = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                rows.append(data)
                if len(rows) >= limit:
                    break
        return rows

    def get_patch_diff(self, patch_id: str) -> str:
        pid = check_id(str(patch_id or "").strip(), "补丁 ID")
        dp = self.backup_root / pid / "patch.diff"
        if not dp.is_file():
            raise FileNotFoundError(f"找不到补丁差异文件：{pid}")
        return dp.read_text(encoding="utf-8", errors="replace")

    def apply_write(
        self,
        rel: str,
        new_content: str,
        *,
        reason: str = "",
        existed_override: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            target = _resolve_pkg_file(self.pkg_root, rel, state_dir=self.state_dir, must_exist=False)
            rel_norm = target.resolve().relative_to(self.pkg_root).as_posix()
            syn_err = validate_software_source(rel_norm, new_content)
            if syn_err:
                return {"ok": False, "error": syn_err}

            existed = target.is_file() if existed_override is None else existed_override
            old_text = ""
            old_bytes = b""
            if target.is_file():
                old_bytes = target.read_bytes()
                old_text = old_bytes.decode("utf-8", errors="replace")

            patch_id = "sp-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
            pdir = self.backup_root / patch_id
            pdir.mkdir(parents=True, exist_ok=True)

            before_sha = hashlib.sha256(old_bytes).hexdigest() if existed else ""
            if existed:
                (pdir / "original.bin").write_bytes(old_bytes)

            diff_text = _unified_diff(old_text, new_content, rel_norm)
            (pdir / "patch.diff").write_text(diff_text, encoding="utf-8")

            _atomic_write_text(target, new_content)
            after_bytes = target.read_bytes()
            after_sha = hashlib.sha256(after_bytes).hexdigest()
            need_restart = self._mark_restart_if_py(rel_norm)

            manifest = {
                "patch_id": patch_id,
                "created_at": time.time(),
                "rel_path": rel_norm,
                "target_path": str(target.resolve()),
                "existed": existed,
                "before_sha256": before_sha,
                "after_sha256": after_sha,
                "reason": str(reason or "")[:300],
                "requires_restart": need_restart,
                "rolled_back": False,
                "rolled_back_at": None,
            }
            (pdir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            self._emit_change("applied", {"patch": manifest})
            return {
                "ok": True,
                "patch": manifest,
                "diff": diff_text[:6000],
                "restart_required": self.restart_required,
                "note": (
                    "后端 Python 源码已修改。请由用户在界面顶部或中台右侧点击「重启服务」优雅重启后生效（Agent 不会自动重启）。"
                    if need_restart
                    else "前端/静态文件已修改，刷新浏览器页面即可生效。"
                ),
            }

    def rollback_patch(self, patch_id: str) -> dict[str, Any]:
        pid = check_id(str(patch_id or "").strip(), "补丁 ID")
        with self._lock:
            pdir = self.backup_root / pid
            mf = pdir / "manifest.json"
            if not mf.is_file():
                raise FileNotFoundError(f"找不到自修改补丁：{pid}")
            manifest = json.loads(mf.read_text(encoding="utf-8"))
            rel_norm = str(manifest["rel_path"])
            target = _resolve_pkg_file(self.pkg_root, rel_norm, state_dir=self.state_dir, must_exist=False)
            if manifest.get("existed"):
                orig = pdir / "original.bin"
                if not orig.is_file():
                    raise FileNotFoundError(f"补丁 {pid} 的原文件快照缺失，无法回滚")
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(orig, target)
                action = "restored"
            else:
                if target.is_file():
                    target.unlink()
                    action = "removed_created_file"
                else:
                    action = "already_absent"

            manifest["rolled_back"] = True
            manifest["rolled_back_at"] = time.time()
            mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            need_restart = self._mark_restart_if_py(rel_norm)
            self._emit_change("rolled_back", {"patch": manifest})
            return {
                "ok": True,
                "patch_id": pid,
                "rel_path": rel_norm,
                "action": action,
                "requires_restart": need_restart,
                "restart_required": self.restart_required,
            }

    def rollback_all(self) -> dict[str, Any]:
        """按时间倒序回滚所有尚未回滚的自修改补丁。"""
        patches = [p for p in self.list_patches(limit=500) if not p.get("rolled_back")]
        results: list[dict[str, Any]] = []
        for p in patches:
            results.append(self.rollback_patch(p["patch_id"]))
        return {
            "ok": True,
            "count": len(results),
            "results": results,
            "restart_required": self.restart_required,
        }

    def status_snapshot(self) -> dict[str, Any]:
        patches = self.list_patches(limit=50)
        active = [p for p in patches if not p.get("rolled_back")]
        return {
            "pkg_root": str(self.pkg_root),
            "restart_required": self.restart_required,
            "restart_files": list(self.restart_files),
            "active_count": len(active),
            "patches": patches,
        }


def register_self_patch_tools(
    hub_tools: HubToolRegistry,
    *,
    manager: SelfPatchManager,
    settings_store: SettingsStore,
    redactor: Callable[[str], str] | None = None,
) -> None:
    """向 Agent 中台注册 Layer 2 软件源码读取与受控自修改工具。"""

    def _clean(s: str) -> str:
        return redactor(s) if redactor else s

    def _require_enabled() -> None:
        if not bool(settings_store.load().hub_self_patch_enabled):
            raise PermissionError(
                "Layer 2 本地软件源码自修改总开关当前处于关闭状态。"
                "如需允许 Agent 修改本机 Paratranz Agent 源码，请先在「Agent 中台」右侧控制台开启「允许源码自修改（高危）」。"
            )

    def _t_sw_tree(args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        sub = str(args.get("subdir") or "").replace("\\", "/").strip().strip("/")
        base = manager.pkg_root
        if sub:
            if ".." in sub.split("/") or ":" in sub:
                raise ValueError(f"非法子目录：{sub!r}")
            base = (manager.pkg_root / sub).resolve()
            if base != manager.pkg_root and manager.pkg_root not in base.parents:
                raise ValueError("子目录超出软件源码范围")
            if not base.is_dir():
                raise FileNotFoundError(f"软件源码子目录不存在：{sub}")
        max_depth = max(1, min(6, as_int(args.get("max_depth"), name="max_depth", default=3)))
        entries: list[dict[str, Any]] = []
        base_depth = len(base.parts)
        for cur, dirs, files in os.walk(base):
            cp = Path(cur)
            depth = len(cp.parts) - base_depth
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            if depth >= max_depth:
                dirs[:] = []
            for d in dirs:
                entries.append({"path": (cp / d).relative_to(manager.pkg_root).as_posix() + "/", "kind": "dir"})
            for fn in sorted(files):
                if fn.endswith(".pyc"):
                    continue
                fp = cp / fn
                try:
                    fp_res = fp.resolve()
                except OSError:
                    continue
                if fp_res != manager.pkg_root and manager.pkg_root not in fp_res.parents:
                    continue
                entries.append({
                    "path": fp.relative_to(manager.pkg_root).as_posix(),
                    "kind": "file",
                    "size": fp.stat().st_size,
                })
                if len(entries) >= 300:
                    return {"ok": True, "pkg_root": str(manager.pkg_root), "count": len(entries), "truncated": True, "entries": entries}
        return {"ok": True, "pkg_root": str(manager.pkg_root), "count": len(entries), "truncated": False, "entries": entries}

    def _t_sw_read(args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        rel = str(args.get("path") or "").strip()
        target = _resolve_pkg_file(manager.pkg_root, rel, state_dir=manager.state_dir, must_exist=True)
        lines = target.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        st = max(1, as_int(args.get("start_line"), name="start_line", default=1))
        lim = max(1, min(300, as_int(args.get("max_lines"), name="max_lines", default=120)))
        sliced = lines[st - 1 : st - 1 + lim]
        numbered = "\n".join(f"{st + i}: {ln}" for i, ln in enumerate(sliced))
        return {
            "ok": True,
            "path": target.relative_to(manager.pkg_root).as_posix(),
            "start_line": st,
            "end_line": st + len(sliced) - 1,
            "total_lines": len(lines),
            "next_line": (st + len(sliced)) if (st + len(sliced) - 1) < len(lines) else None,
            "content": _clean(numbered[:14_000]),
        }

    def _t_sw_search(args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        q = str(args.get("query") or "").strip()
        if not q or len(q) > 200:
            raise ValueError("query 不能为空且长度不超过 200")
        use_regex = as_bool(args.get("regex"), name="regex", default=False)
        rx = None
        if use_regex:
            try:
                rx = re.compile(q, re.IGNORECASE)
            except re.error as exc:
                raise ValueError(f"正则表达式语法错误：{exc}") from exc
        ql = q.lower()
        matches: list[dict[str, Any]] = []
        for cur, dirs, files in os.walk(manager.pkg_root):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            for fn in sorted(files):
                fp = Path(cur) / fn
                if fp.suffix.lower() not in _ALLOWED_WRITE_EXTS:
                    continue
                try:
                    fp_res = fp.resolve()
                except OSError:
                    continue
                if fp_res != manager.pkg_root and manager.pkg_root not in fp_res.parents:
                    continue
                try:
                    lines = fp.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                except OSError:
                    continue
                rel = fp.relative_to(manager.pkg_root).as_posix()
                for idx, ln in enumerate(lines, 1):
                    hit = bool(rx.search(ln)) if rx else (ql in ln.lower())
                    if hit:
                        matches.append({"path": rel, "line": idx, "excerpt": _clean(ln[:260])})
                        if len(matches) >= 50:
                            return {"ok": True, "query": q, "truncated": True, "matches": matches}
        return {"ok": True, "query": q, "truncated": False, "matches": matches}

    def _diff_sw_patch(args: dict[str, Any], _tctx: HubToolContext) -> str:
        rel = str(args.get("path") or "").strip()
        target = _resolve_pkg_file(manager.pkg_root, rel, state_dir=manager.state_dir, must_exist=True)
        old_text = target.read_text(encoding="utf-8-sig", errors="replace")
        new_text = _apply_patch_edits(old_text, args.get("edits") or [])
        return _unified_diff(old_text, new_text, target.relative_to(manager.pkg_root).as_posix())

    def _risk_sw_patch(args: dict[str, Any], _tctx: HubToolContext) -> tuple[str, str]:
        _require_enabled()
        return "L3", f"[Layer 2 自修改] 局部修改本地软件源码：{args.get('path', '')}（写前快照，可一键回滚）"

    def _risk_sw_write(args: dict[str, Any], _tctx: HubToolContext) -> tuple[str, str]:
        _require_enabled()
        return "L3", f"[Layer 2 自修改] 写入本地软件源码：{args.get('path', '')}（写前快照，可一键回滚）"

    def _t_sw_patch(args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        _require_enabled()
        if not tctx.approved:
            raise PermissionError("software_patch 为 L3 极高危操作，必须经用户审批卡明确批准后方可执行")
        rel = str(args.get("path") or "").strip()
        target = _resolve_pkg_file(manager.pkg_root, rel, state_dir=manager.state_dir, must_exist=True)
        old_text = target.read_text(encoding="utf-8-sig", errors="replace")
        new_text = _apply_patch_edits(old_text, args.get("edits") or [])
        return manager.apply_write(
            target.relative_to(manager.pkg_root).as_posix(),
            new_text,
            reason=str(args.get("reason") or "Agent 中台定制补丁"),
            existed_override=True,
        )

    def _diff_sw_write(args: dict[str, Any], _tctx: HubToolContext) -> str:
        rel = str(args.get("path") or "").strip()
        target = _resolve_pkg_file(manager.pkg_root, rel, state_dir=manager.state_dir, must_exist=False)
        old_text = target.read_text(encoding="utf-8-sig", errors="replace") if target.is_file() else ""
        return _unified_diff(old_text, str(args.get("content") or ""), rel)

    def _t_sw_write(args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        _require_enabled()
        if not tctx.approved:
            raise PermissionError("software_write 为 L3 极高危操作，必须经用户审批卡明确批准后方可执行")
        rel = str(args.get("path") or "").strip()
        overwrite = as_bool(args.get("overwrite"), name="overwrite", default=False)
        target = _resolve_pkg_file(manager.pkg_root, rel, state_dir=manager.state_dir, must_exist=False)
        if target.is_file() and not overwrite:
            raise ValueError(f"软件源码文件已存在：{rel}（请改用 software_patch 局部补丁或显式传 overwrite=true）")
        return manager.apply_write(
            rel,
            str(args.get("content") or ""),
            reason=str(args.get("reason") or "Agent 中台新建/覆写源码"),
        )

    # 注册 6 个 Layer 2 软件源码工具
    hub_tools.register(HubToolSpec(
        name="software_tree",
        description="浏览本机安装的 Paratranz Agent 软件源码与 WebUI 目录结构（只读）。",
        parameters={
            "type": "object",
            "properties": {
                "subdir": {"type": "string", "description": "可选：子目录（如 server/webui 或 pipelines）"},
                "max_depth": {"type": "integer", "description": "最大深度（1~6，默认 3）"},
            },
        },
        risk_fn=lambda _a, _c: ("L0", "浏览本地软件源码结构"),
        handler=_t_sw_tree,
        subagent_allowed=True,
        category="self_patch",
    ))
    hub_tools.register(HubToolSpec(
        name="software_read",
        description="按行号读取本机 Paratranz Agent 软件源码或前端文件（只读）。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对于 paratranz_agent 包根的路径（如 qa.py 或 server/webui/app.js）"},
                "start_line": {"type": "integer", "description": "起始行号，默认 1"},
                "max_lines": {"type": "integer", "description": "读取行数（1~300，默认 120）"},
            },
            "required": ["path"],
        },
        risk_fn=lambda a, _c: ("L0", f"读取本地软件源码：{a.get('path', '')}"),
        handler=_t_sw_read,
        subagent_allowed=True,
        category="self_patch",
    ))
    hub_tools.register(HubToolSpec(
        name="software_search",
        description="在本机 Paratranz Agent 源码与 WebUI 中按文本或正则搜索代码（只读）。",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键字或正则"},
                "regex": {"type": "boolean", "description": "是否按正则匹配"},
            },
            "required": ["query"],
        },
        risk_fn=lambda a, _c: ("L0", f"搜索本地软件源码：{a.get('query', '')}"),
        handler=_t_sw_search,
        subagent_allowed=True,
        category="self_patch",
    ))
    hub_tools.register(HubToolSpec(
        name="software_patch",
        description=(
            "[Layer 2 自修改 · 强制 L3 审批] 局部补丁修改本机 Paratranz Agent 源码或 WebUI。"
            "需先开启「允许源码自修改」总开关；落盘前强检语法并自动全量快照备份，随时可一键回滚。"
            "修改 .py 后会提示用户手动点击「重启服务」生效。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对于 paratranz_agent 包根的路径"},
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_text": {"type": "string"},
                            "new_text": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        },
                        "required": ["old_text", "new_text"],
                    },
                },
                "reason": {"type": "string", "description": "本次定制修改的原因说明"},
            },
            "required": ["path", "edits"],
        },
        risk_fn=_risk_sw_patch,
        diff_fn=_diff_sw_patch,
        handler=_t_sw_patch,
        subagent_allowed=False,
        category="self_patch",
    ))
    hub_tools.register(HubToolSpec(
        name="software_write",
        description=(
            "[Layer 2 自修改 · 强制 L3 审批] 在本机 Paratranz Agent 包内新建或覆写源码/前端文件。"
            "需先开启「允许源码自修改」总开关；落盘前强检语法并自动快照备份。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对于 paratranz_agent 包根的路径"},
                "content": {"type": "string", "description": "完整文本内容"},
                "overwrite": {"type": "boolean", "description": "是否覆盖已有文件，默认 false"},
                "reason": {"type": "string", "description": "原因说明"},
            },
            "required": ["path", "content"],
        },
        risk_fn=_risk_sw_write,
        diff_fn=_diff_sw_write,
        handler=_t_sw_write,
        subagent_allowed=False,
        category="self_patch",
    ))
    hub_tools.register(HubToolSpec(
        name="list_self_patches",
        description="列出本机 Paratranz Agent 的 Layer 2 源码自修改补丁清单、重启状态与回滚状态。",
        parameters={"type": "object", "properties": {}},
        risk_fn=lambda _a, _c: ("L0", "查看本地软件自修改补丁清单"),
        handler=lambda _a, _c: {"ok": True, **manager.status_snapshot()},
        subagent_allowed=True,
        category="self_patch",
    ))
