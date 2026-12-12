"""Agent 中台 Phase 2：受控完整本机命令执行工具（`run_local_command`）。

特性与安全边界：
- 支持完整自定义本机命令（如拆包/封包工具、Node/Python 校验、Git 操作、批处理脚本等）；
- 默认按 **L2** 审批（审批卡清晰展示完整命令与工作目录）；命中高危破坏特征（如递归强删、
  磁盘格式化、注册表删除、关机重启、读取 `.ptz-state/settings.json` 等）自动升档为 **L3 强制逐次确认**；
- 复用 `extraction/runner.py` 的 `_WinJobGuard`（Windows Job Object 进程树强杀与内存/进程上限）
  与 `_kill_tree` / `_posix_rlimit_fn`，超时或用户点「停止」时立即连同子进程树终止；
- 剥离环境中的 ParaTranz Token / OpenAI API Key 变量，并对 stdout/stderr 统一做长度截断与 `redactor` 脱敏。
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from ..extraction.runner import _WinJobGuard, _kill_tree, _posix_rlimit_fn
from ..params import as_int
from .tools_hub import HubToolContext, HubToolRegistry, HubToolSpec

_MAX_OUT_CHARS = 12_000

# 明显高危破坏 / 系统级 / 凭据探测命令特征 → 升档为 L3（永不静默自动放行）
_L3_PATTERNS = (
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f|\brm\s+-rf\b", re.I),
    re.compile(r"\bdel\s+/[sqf]|\brd\s+/s|\brmdir\s+/s", re.I),
    re.compile(r"\bremove-item\b[^\n]*-recurse", re.I),
    re.compile(r"\b(format|diskpart|bcdedit|shutdown|reboot|reg\s+delete|takeown|icacls\s+[^\n]*/deny)\b", re.I),
    re.compile(r"settings\.json|\.env\b|id_rsa|id_ed25519", re.I),
)

# 剥离可能泄漏凭据的环境变量（保留系统常规 PATH / PYTHON / NODE 等工具链）
_STRIP_ENV_KEYS = frozenset({
    "PTZ_API_TOKEN",
    "PARATRANZ_TOKEN",
    "PTZ_LLM_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
    "EXA_API_KEY",
})


def classify_command_risk(command: str, cwd: str = "") -> tuple[str, str]:
    cmd = str(command or "").strip()
    for pat in _L3_PATTERNS:
        if pat.search(cmd):
            return "L3", f"高危本机命令（命中破坏性或敏感目标特征）：{cmd[:140]}"
    return "L2", f"在本机执行自定义命令（cwd={cwd or '默认'}）：{cmd[:140]}"


def _scrubbed_env() -> dict[str, str]:
    env = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku in _STRIP_ENV_KEYS or ku.endswith("_API_KEY") or ku.endswith("_SECRET") or ku.endswith("_TOKEN"):
            continue
        env[k] = v
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    return env


def _resolve_cwd(raw_cwd: str, tctx: HubToolContext, state_dir: Path) -> Path:
    cand = (raw_cwd or "").strip()
    if cand:
        p = Path(cand).expanduser()
        if not p.is_absolute() and tctx.game_dir:
            p = Path(tctx.game_dir) / p
        p = p.resolve()
        if not p.is_dir():
            raise ValueError(f"工作目录不存在：{p}")
        return p
    if tctx.game_dir and Path(tctx.game_dir).is_dir():
        return Path(tctx.game_dir).resolve()
    return Path(state_dir).resolve()


def _read_tail_file(path: Path, max_chars: int = _MAX_OUT_CHARS) -> tuple[str, bool]:
    try:
        sz = path.stat().st_size
        with path.open("rb") as fp:
            if sz > max_chars * 4:
                fp.seek(-max_chars * 4, os.SEEK_END)
            data = fp.read()
        txt = data.decode("utf-8", errors="replace")
        if len(txt) > max_chars:
            return txt[-max_chars:], True
        return txt, sz > max_chars * 4
    except OSError:
        return "", False


def run_controlled_command(
    command: str,
    *,
    cwd: Path,
    timeout_seconds: int = 60,
    cancel_event: Any = None,
    redactor: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """在 Job Object / 进程组护栏下执行一条本机命令，支持取消与超时强杀。"""
    cmd = str(command or "").strip()
    if not cmd:
        raise ValueError("command 不能为空")
    timeout = max(1, min(600, int(timeout_seconds or 60)))

    with tempfile.TemporaryDirectory(prefix="ptz-cmd-") as tmpd:
        out_path = Path(tmpd) / "stdout.log"
        err_path = Path(tmpd) / "stderr.log"
        t0 = time.monotonic()
        timed_out = False
        cancelled = False
        job_guard = _WinJobGuard()
        try:
            with out_path.open("wb") as fout, err_path.open("wb") as ferr:
                popen_kw: dict[str, Any] = {
                    "cwd": str(cwd),
                    "env": _scrubbed_env(),
                    "stdout": fout,
                    "stderr": ferr,
                    "shell": True,
                }
                if os.name != "nt":
                    popen_kw["start_new_session"] = True
                    popen_kw["preexec_fn"] = _posix_rlimit_fn(2048, timeout)
                proc = subprocess.Popen(cmd, **popen_kw)  # noqa: S602 - 已由工具层 L2/L3 审批卡明确授权
                if os.name == "nt":
                    job_guard.assign(proc)

                deadline = t0 + timeout
                while proc.poll() is None:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        _kill_tree(proc, job_guard)
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        _kill_tree(proc, job_guard)
                        break
                    time.sleep(0.1)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    _kill_tree(proc, job_guard)
                exit_code = proc.returncode
        finally:
            job_guard.close()

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        stdout, out_trunc = _read_tail_file(out_path)
        stderr, err_trunc = _read_tail_file(err_path)
        if redactor is not None:
            stdout = redactor(stdout)
            stderr = redactor(stderr)

    return {
        "ok": (exit_code == 0 and not timed_out and not cancelled),
        "command": cmd,
        "cwd": str(cwd),
        "exit_code": exit_code,
        "elapsed_ms": elapsed_ms,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": out_trunc or err_trunc,
    }


def register_shell_tools(
    hub_tools: HubToolRegistry,
    *,
    state_dir: Path,
    redactor: Callable[[str], str] | None = None,
) -> None:
    """向 Agent 中台注册受控完整自定义命令执行工具。"""

    def _risk(args: dict[str, Any], tctx: HubToolContext) -> tuple[str, str]:
        cwd_s = str(args.get("cwd") or tctx.game_dir or state_dir)
        return classify_command_risk(str(args.get("command") or ""), cwd=cwd_s)

    def _diff(args: dict[str, Any], tctx: HubToolContext) -> str:
        cmd = str(args.get("command") or "").strip()
        cwd_s = str(args.get("cwd") or tctx.game_dir or state_dir)
        to = max(1, min(600, as_int(args.get("timeout_seconds"), name="timeout_seconds", default=60)))
        return f"工作目录 (cwd): {cwd_s}\n超时上限: {to}s\n拟执行命令:\n$ {cmd}"

    def _handler(args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        cmd = str(args.get("command") or "").strip()
        cwd = _resolve_cwd(str(args.get("cwd") or ""), tctx, state_dir)
        timeout = max(1, min(600, as_int(args.get("timeout_seconds"), name="timeout_seconds", default=60)))
        return run_controlled_command(
            cmd,
            cwd=cwd,
            timeout_seconds=timeout,
            cancel_event=tctx.cancel_event,
            redactor=redactor,
        )

    hub_tools.register(HubToolSpec(
        name="run_local_command",
        description=(
            "在本机执行自定义终端命令（如运行拆包/封包工具、Node/Python 语法校验、自定义辅助脚本、测试命令等）。"
            "自动附加超时与进程树强杀护栏并剥离凭据环境变量；默认走 L2 审批卡，高危破坏性命令自动升档 L3 强制逐次确认。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的完整本机命令"},
                "cwd": {"type": "string", "description": "可选：工作目录（默认当前会话绑定的游戏目录，未绑定则用状态目录）"},
                "timeout_seconds": {"type": "integer", "description": "超时秒数（1~600，默认 60）"},
            },
            "required": ["command"],
        },
        risk_fn=_risk,
        diff_fn=_diff,
        handler=_handler,
        subagent_allowed=False,
        category="shell",
    ))
