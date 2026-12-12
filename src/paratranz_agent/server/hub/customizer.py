"""Layer 1 热插拔定制层：项目专属 QA/占位符规则 + 可复用一键宏/自定义工具。

设计要点：
- 全部落在 `<state_dir>/customizations/`，与软件源码本体解耦，软件升级不丢失；
- 异常隔离：坏正则或坏宏定义绝不拖垮主程序启动或翻译流水线；
- 实时热生效：保存 QA 规则立即刷新 `qa.set_custom_qa_rules()`；新增/修改/删除宏立即动态
  注册到 `HubToolRegistry`（工具名 `macro_<id>`），中台与 WebUI 均可直接调用。
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from ...qa import set_custom_qa_rules
from ..extraction.paths import check_id
from ..params import as_bool, as_int
from .shell import classify_command_risk, run_controlled_command
from .tools_hub import HubToolContext, HubToolRegistry, HubToolSpec

_DEFAULT_QA_RULES: dict[str, Any] = {
    "extra_placeholders": [],
    "ignore_placeholders": [],
    "forbidden_patterns": [],
}


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _validate_qa_rules(rules: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(rules, dict):
        raise ValueError("qa_rules 必须是 JSON 对象")
    extra: list[str] = []
    for raw in rules.get("extra_placeholders") or []:
        s = str(raw or "").strip()
        if not s:
            continue
        try:
            re.compile(s)
        except re.error as exc:
            raise ValueError(f"extra_placeholders 正则语法错误 {s!r}：{exc}") from exc
        extra.append(s)

    ignore: list[str] = []
    for raw in rules.get("ignore_placeholders") or []:
        s = str(raw or "").strip()
        if not s:
            continue
        if s.startswith("re:"):
            try:
                re.compile(s[3:])
            except re.error as exc:
                raise ValueError(f"ignore_placeholders 正则语法错误 {s!r}：{exc}") from exc
        ignore.append(s)

    forbid: list[dict[str, str]] = []
    for item in rules.get("forbidden_patterns") or []:
        if not isinstance(item, dict):
            raise ValueError("forbidden_patterns 每项必须是对象 {pattern, message, severity?}")
        pat = str(item.get("pattern") or "").strip()
        if not pat:
            raise ValueError("forbidden_patterns 的 pattern 不能为空")
        try:
            re.compile(pat)
        except re.error as exc:
            raise ValueError(f"forbidden_patterns 正则语法错误 {pat!r}：{exc}") from exc
        sev = str(item.get("severity") or "warn").strip().lower()
        if sev not in ("info", "warn", "error"):
            raise ValueError(f"非法 severity：{sev!r}（只允许 info / warn / error）")
        forbid.append({
            "pattern": pat,
            "severity": sev,
            "message": str(item.get("message") or f"译文命中禁用模式: {pat}")[:200],
            "hint": str(item.get("hint") or "")[:200],
        })
    return {
        "extra_placeholders": extra,
        "ignore_placeholders": ignore,
        "forbidden_patterns": forbid,
    }


class CustomizationStore:
    """Layer 1 定制层管理器（QA 规则 + 自定义宏工具）。"""

    def __init__(
        self,
        state_dir: Path,
        *,
        hub_tools: HubToolRegistry | None = None,
        redactor: Callable[[str], str] | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.root = self.state_dir / "customizations"
        self.qa_path = self.root / "qa_rules.json"
        self.macros_dir = self.root / "macros"
        self._hub_tools = hub_tools
        self._redact = redactor
        self._lock = threading.RLock()
        self.reload()

    def close(self) -> None:
        """退出时清空全局 QA 定制规则，避免多实例/测试间串扰。"""
        set_custom_qa_rules(None)

    # ------------------------------------------------------------ QA 规则
    def get_qa_rules(self) -> dict[str, Any]:
        with self._lock:
            if not self.qa_path.is_file():
                return dict(_DEFAULT_QA_RULES)
            try:
                data = json.loads(self.qa_path.read_text(encoding="utf-8"))
                return _validate_qa_rules(data)
            except (OSError, ValueError, json.JSONDecodeError):
                return dict(_DEFAULT_QA_RULES)

    def save_qa_rules(self, rules: dict[str, Any]) -> dict[str, Any]:
        cleaned = _validate_qa_rules(rules)
        with self._lock:
            _atomic_write(self.qa_path, json.dumps(cleaned, ensure_ascii=False, indent=2))
            set_custom_qa_rules(cleaned)
        return cleaned

    # ------------------------------------------------------------ 自定义宏 / 工具
    def list_macros(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self.macros_dir.is_dir():
                return []
            out: list[dict[str, Any]] = []
            for p in sorted(self.macros_dir.glob("*.json")):
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or not data.get("id"):
                        continue
                    mid = str(data["id"])
                    script_file = self.macros_dir / f"{mid}.py"
                    if data.get("kind") == "python" and script_file.is_file():
                        data["script"] = script_file.read_text(encoding="utf-8", errors="replace")
                    out.append(data)
                except (OSError, json.JSONDecodeError):
                    continue
            return out

    def get_macro(self, macro_id: str) -> dict[str, Any] | None:
        mid = check_id(str(macro_id or "").strip(), "自定义宏 ID")
        for m in self.list_macros():
            if m["id"] == mid:
                return m
        return None

    def upsert_macro(
        self,
        *,
        macro_id: str,
        name: str = "",
        description: str = "",
        kind: str = "command",
        command: str = "",
        script: str = "",
        enabled: bool = True,
        timeout_seconds: int = 120,
    ) -> dict[str, Any]:
        mid = check_id(str(macro_id or "").strip(), "自定义宏 ID")
        k = str(kind or "command").strip().lower()
        if k not in ("command", "python"):
            raise ValueError("宏类型 kind 只能是 command 或 python")
        cmd_s = str(command or "").strip()
        scr_s = str(script or "")
        if k == "command" and not cmd_s:
            raise ValueError("command 类型宏必须填写 command")
        if k == "python":
            if not scr_s.strip():
                raise ValueError("python 类型宏必须填写 script")
            try:
                compile(scr_s, f"<macro:{mid}.py>", "exec")
            except SyntaxError as exc:
                raise ValueError(f"自定义宏 Python 语法错误（第 {exc.lineno} 行）：{exc.msg}") from exc

        meta = {
            "id": mid,
            "name": (name or mid).strip()[:80],
            "description": (description or f"项目定制宏 {mid}").strip()[:300],
            "kind": k,
            "command": cmd_s if k == "command" else "",
            "enabled": bool(enabled),
            "timeout_seconds": max(5, min(600, int(timeout_seconds or 120))),
            "updated_at": time.time(),
        }
        with self._lock:
            want_tool = f"macro_{mid.replace('-', '_')}"
            for other in self.list_macros():
                if other["id"] != mid and f"macro_{other['id'].replace('-', '_')}" == want_tool:
                    raise ValueError(f"自定义宏工具名冲突：{mid} 与 {other['id']} 均映射到 {want_tool}")
            self.macros_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write(self.macros_dir / f"{mid}.json", json.dumps(meta, ensure_ascii=False, indent=2))
            scr_path = self.macros_dir / f"{mid}.py"
            if k == "python":
                _atomic_write(scr_path, scr_s)
            elif scr_path.is_file():
                scr_path.unlink(missing_ok=True)
            self._sync_macro_tools()
        return {**meta, **({"script": scr_s} if k == "python" else {})}

    def delete_macro(self, macro_id: str) -> bool:
        mid = check_id(str(macro_id or "").strip(), "自定义宏 ID")
        with self._lock:
            jpath = self.macros_dir / f"{mid}.json"
            spath = self.macros_dir / f"{mid}.py"
            existed = jpath.is_file() or spath.is_file()
            jpath.unlink(missing_ok=True)
            spath.unlink(missing_ok=True)
            self._sync_macro_tools()
            return existed

    def _macro_command_for(self, macro: dict[str, Any], *, game_dir: str = "", extra_args: str = "") -> str:
        if macro["kind"] == "python":
            script_path = (self.macros_dir / f"{macro['id']}.py").resolve()
            parts = [f'"{sys.executable}"', f'"{script_path}"', "--state-dir", f'"{self.state_dir.resolve()}"']
            if game_dir:
                parts.extend(["--game-dir", f'"{game_dir}"'])
            if extra_args.strip():
                parts.append(extra_args.strip())
            return " ".join(parts)
        cmd = str(macro.get("command") or "")
        cmd = cmd.replace("{game_dir}", game_dir or "").replace("{state_dir}", str(self.state_dir.resolve()))
        if extra_args.strip():
            cmd = f"{cmd} {extra_args.strip()}"
        return cmd

    def run_macro(
        self,
        macro_id: str,
        *,
        game_dir: str = "",
        extra_args: str = "",
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        macro = self.get_macro(macro_id)
        if macro is None:
            raise FileNotFoundError(f"自定义宏不存在：{macro_id}")
        if not macro.get("enabled", True):
            raise ValueError(f"自定义宏 {macro_id} 已停用")
        cmd = self._macro_command_for(macro, game_dir=game_dir, extra_args=extra_args)
        cwd = Path(game_dir).resolve() if (game_dir and Path(game_dir).is_dir()) else self.state_dir.resolve()
        res = run_controlled_command(
            cmd,
            cwd=cwd,
            timeout_seconds=int(macro.get("timeout_seconds") or 120),
            cancel_event=cancel_event,
            redactor=self._redact,
        )
        res["macro_id"] = macro["id"]
        res["macro_name"] = macro["name"]
        return res

    def _sync_macro_tools(self) -> None:
        if self._hub_tools is None:
            return
        self._hub_tools.unregister_category("custom_macro")
        for m in self.list_macros():
            if not m.get("enabled", True):
                continue
            mid = m["id"]
            tool_name = f"macro_{mid.replace('-', '_')}"

            def _make_handlers(macro_obj: dict[str, Any]):
                def _risk(args: dict[str, Any], tctx: HubToolContext) -> tuple[str, str]:
                    gdir = str(args.get("game_dir") or tctx.game_dir or "")
                    extra = str(args.get("extra_args") or "")
                    cmd = self._macro_command_for(macro_obj, game_dir=gdir, extra_args=extra)
                    lv, _ = classify_command_risk(cmd, cwd=gdir or str(self.state_dir))
                    return lv, f"运行 Layer 1 自定义宏「{macro_obj['name']}」({macro_obj['id']})"

                def _diff(args: dict[str, Any], tctx: HubToolContext) -> str:
                    gdir = str(args.get("game_dir") or tctx.game_dir or "")
                    extra = str(args.get("extra_args") or "")
                    cmd = self._macro_command_for(macro_obj, game_dir=gdir, extra_args=extra)
                    return f"自定义宏：{macro_obj['name']} ({macro_obj['id']})\n拟执行命令：\n$ {cmd}"

                def _handler(args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
                    gdir = str(args.get("game_dir") or tctx.game_dir or "")
                    extra = str(args.get("extra_args") or "")
                    return self.run_macro(
                        macro_obj["id"],
                        game_dir=gdir,
                        extra_args=extra,
                        cancel_event=tctx.cancel_event,
                    )

                return _risk, _diff, _handler

            rf, df, hf = _make_handlers(m)
            self._hub_tools.register(HubToolSpec(
                name=tool_name,
                description=f"[Layer 1 定制宏] {m['name']}：{m['description']}",
                parameters={
                    "type": "object",
                    "properties": {
                        "game_dir": {"type": "string", "description": "可选：游戏目录"},
                        "extra_args": {"type": "string", "description": "可选：附加命令行参数"},
                    },
                },
                risk_fn=rf,
                diff_fn=df,
                handler=hf,
                subagent_allowed=False,
                category="custom_macro",
            ))

    def reload(self) -> dict[str, Any]:
        with self._lock:
            qa_rules = self.get_qa_rules()
            set_custom_qa_rules(qa_rules)
            self._sync_macro_tools()
            return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        return {
            "root": str(self.root),
            "qa_rules": self.get_qa_rules(),
            "macros": self.list_macros(),
        }


def register_customizer_tools(hub_tools: HubToolRegistry, customizer: CustomizationStore) -> None:
    """向 Agent 中台注册 Layer 1 定制管理工具有效工具。"""

    hub_tools.register(HubToolSpec(
        name="list_customizations",
        description="查看当前已生效的 Layer 1 热插拔定制项（项目专属 QA/占位符规则 + 自定义一键宏工具）。",
        parameters={"type": "object", "properties": {}},
        risk_fn=lambda _a, _c: ("L0", "查看 Layer 1 热插拔定制项"),
        handler=lambda _a, _c: {"ok": True, **customizer.snapshot()},
        subagent_allowed=True,
        category="customization",
    ))

    hub_tools.register(HubToolSpec(
        name="set_custom_qa_rules",
        description=(
            "设置项目专属 Layer 1 自定义 QA 规则（免重启热生效，升级不丢）："
            "extra_placeholders（额外必保占位符正则）、ignore_placeholders（免误报占位符或 re:<正则>）、"
            "forbidden_patterns（译文禁用模式列表 [{pattern, message, severity}]）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "extra_placeholders": {"type": "array", "items": {"type": "string"}},
                "ignore_placeholders": {"type": "array", "items": {"type": "string"}},
                "forbidden_patterns": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string"},
                            "message": {"type": "string"},
                            "severity": {"type": "string", "enum": ["info", "warn", "error"]},
                            "hint": {"type": "string"},
                        },
                        "required": ["pattern"],
                    },
                },
            },
        },
        risk_fn=lambda _a, _c: ("L2", "更新 Layer 1 自定义 QA/占位符规则（立即热生效）"),
        diff_fn=lambda a, _c: json.dumps(a, ensure_ascii=False, indent=2),
        handler=lambda a, _c: {"ok": True, "qa_rules": customizer.save_qa_rules(a)},
        subagent_allowed=False,
        category="customization",
    ))

    hub_tools.register(HubToolSpec(
        name="save_custom_macro",
        description=(
            "新建或更新一个 Layer 1 项目定制一键宏/工具（command 终端命令模板或 python 脚本）。"
            "保存后自动动态挂载为中台工具 `macro_<id>` 并在 WebUI 显示。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "宏 ID（字母/数字/-/_）"},
                "name": {"type": "string", "description": "展示名称"},
                "description": {"type": "string", "description": "功能说明"},
                "kind": {"type": "string", "enum": ["command", "python"], "description": "命令模板或 Python 脚本"},
                "command": {"type": "string", "description": "kind=command 时的命令（可用 {game_dir} 与 {state_dir}）"},
                "script": {"type": "string", "description": "kind=python 时的完整 Python 脚本（写前强制编译检查）"},
                "enabled": {"type": "boolean", "description": "是否启用，默认 true"},
                "timeout_seconds": {"type": "integer", "description": "超时秒数（5~600，默认 120）"},
            },
            "required": ["id", "kind"],
        },
        risk_fn=lambda a, _c: ("L2", f"保存 Layer 1 自定义宏：{a.get('id', '')} ({a.get('kind', '')})"),
        diff_fn=lambda a, _c: (
            f"宏 ID：{a.get('id')}\n类型：{a.get('kind')}\n"
            + (f"命令：{a.get('command')}\n" if a.get("kind") == "command" else f"脚本：\n{str(a.get('script') or '')[:8000]}")
        ),
        handler=lambda a, _c: {
            "ok": True,
            "macro": customizer.upsert_macro(
                macro_id=str(a.get("id") or ""),
                name=str(a.get("name") or ""),
                description=str(a.get("description") or ""),
                kind=str(a.get("kind") or "command"),
                command=str(a.get("command") or ""),
                script=str(a.get("script") or ""),
                enabled=as_bool(a.get("enabled"), name="enabled", default=True),
                timeout_seconds=as_int(a.get("timeout_seconds"), name="timeout_seconds", default=120),
            ),
        },
        subagent_allowed=False,
        category="customization",
    ))

    hub_tools.register(HubToolSpec(
        name="delete_custom_macro",
        description="删除指定的 Layer 1 自定义宏工具。",
        parameters={
            "type": "object",
            "properties": {"id": {"type": "string", "description": "宏 ID"}},
            "required": ["id"],
        },
        risk_fn=lambda a, _c: ("L2", f"删除 Layer 1 自定义宏：{a.get('id', '')}"),
        handler=lambda a, _c: {"ok": True, "deleted": customizer.delete_macro(str(a.get("id") or ""))},
        subagent_allowed=False,
        category="customization",
    ))
