"""Agent 中台工具层分级权限与凭据硬隔离守卫。

四级风险：
- L0 只读探索：始终自动放行（查状态/读源码/搜代码/读日志/读技能/子 Agent 调研）
- L1 常规汉化：balanced/autonomous 模式自动放行，strict 模式需审批
- L2 本机写入、命令执行、定制层写入与重大平台变更：
     默认走对话内审批卡（支持勾选「本会话放行 L2」或切至 autonomous 模式）
- L3 极高危（原地覆盖游戏目录、减量删平台数据、Layer 2 修改软件自身源码）：
     **强制逐次审批**，绝不支持本会话静默放行

不可放开的硬边界：
- 凭据与运行状态核心文件（`settings.json` / `.env` / 私钥 / 数据库文件等）禁止任何文件工具读取或改写。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..params import as_bool

RISK_LEVELS = ("L0", "L1", "L2", "L3")
PERMISSION_MODES = ("strict", "balanced", "autonomous")

RISK_LABELS = {
    "L0": "只读探索",
    "L1": "常规汉化操作",
    "L2": "本机写入 / 命令 / 重大平台变更",
    "L3": "极高危（强制逐次确认）",
}

RISK_LABELS_EN = {
    "L0": "Read-only exploration",
    "L1": "Routine localization",
    "L2": "Local write / command / major platform change",
    "L3": "Critical (always requires approval)",
}

# 敏感文件名 / 扩展名硬拦截（无论权限档位如何，文件读写工具一律拒绝）
_SENSITIVE_NAMES = frozenset({
    "settings.json",
    "settings.json.bak",
    "settings.json.tmp",
    ".env",
    ".env.local",
    ".env.production",
    ".env.development",
    "credentials.json",
    "secrets.json",
    "cookies.json",
    "accounts.json",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "agent.db",
    "agent.db-wal",
    "agent.db-shm",
    "usage.db",
    "usage.db-wal",
    "usage.db-shm",
    "hub.db",
    "hub.db-wal",
    "hub.db-shm",
    "fake_platform.json",
    "local-env.bat",
})

_SENSITIVE_EXTS = frozenset({
    ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx",
})

_SENSITIVE_DIR_NAMES = frozenset({
    ".ssh", ".gnupg", ".aws", ".kube",
})


def normalize_permission_mode(mode: str | None) -> str:
    m = str(mode or "balanced").strip().lower()
    return m if m in PERMISSION_MODES else "balanced"


def needs_approval(
    risk_level: str,
    *,
    permission_mode: str = "balanced",
    session_l2_allowed: bool = False,
) -> bool:
    """根据风险等级与会话权限档位判断是否必须弹窗/审批卡确认。"""
    lv = str(risk_level or "L2").upper()
    mode = normalize_permission_mode(permission_mode)
    if lv == "L0":
        return False
    if lv == "L3":
        # L3 极高危绝不自动放行（即便在 autonomous 模式或勾选了本会话放行 L2）
        return True
    if lv == "L1":
        return mode == "strict"
    # L2
    if mode == "autonomous" or session_l2_allowed:
        return False
    return True


def is_sensitive_path(path: Path, state_dir: Path | None = None) -> tuple[bool, str]:
    """判断路径是否触及凭据/敏感核心文件。命中即硬拒。"""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = Path(os.path.abspath(str(path)))
    name = resolved.name.lower()
    if name in _SENSITIVE_NAMES or name.startswith(".env."):
        return True, f"出于凭据保护红线，禁止访问敏感文件：{resolved.name}"
    if resolved.suffix.lower() in _SENSITIVE_EXTS:
        return True, f"出于凭据保护红线，禁止访问密钥文件：{resolved.name}"
    parts_low = {p.lower() for p in resolved.parts}
    hit_dir = parts_low & _SENSITIVE_DIR_NAMES
    if hit_dir:
        return True, f"出于安全红线，禁止访问受保护目录：{sorted(hit_dir)[0]}"
    if state_dir is not None:
        try:
            sroot = state_dir.resolve()
            if resolved == (sroot / "settings.json").resolve() or resolved.name.startswith("settings.json"):
                if sroot in resolved.parents:
                    return True, "禁止直接读写 .ptz-state/settings.json（含 API Key 与 Token）"
        except OSError:
            pass
    return False, ""


def _safe_bool(val: Any, default: bool = False) -> bool:
    if val is None:
        return default
    try:
        return as_bool(val, name="flag", default=default)
    except ValueError:
        return default


def classify_software_tool(tool_name: str, args: dict[str, Any] | None = None) -> tuple[str, str]:
    """为 `TOOL_SPECS` 里的内置软件工具判定风险等级与审批说明。"""
    a = args or {}
    t = str(tool_name or "").strip()

    if t in ("status", "files", "qa_check", "writeback_analyze"):
        return "L0", f"只读调用软件工具 {t}"

    if t in ("extract", "extractor_generate", "extractor_improve"):
        return "L2", f"工具 {t} 会在本机执行提取器脚本（涉及本机代码执行）"

    if t == "writeback":
        dry = _safe_bool(a.get("dry_run"), False)
        in_place = _safe_bool(a.get("in_place"), False)
        if in_place and not dry:
            return "L3", "回写模式为原地覆盖游戏目录（in_place=true），将直接修改游戏原始文件"
        if dry:
            return "L1", "演练回写（dry_run=true），只预演不落盘"
        return "L2", "回写译文到本地输出目录"

    if t == "writeback_apply":
        if _safe_bool(a.get("in_place"), False):
            return "L3", "执行回写诊断修复方案（涉及原地覆盖游戏文件）"
        return "L2", "执行回写诊断修复方案（可能修改平台译文或触发回写）"

    if t == "extraction_sync":
        dry = _safe_bool(a.get("dry_run"), False)
        mode = str(a.get("mode") or "incremental").strip().lower()
        del_files = _safe_bool(a.get("delete_removed_files"), False)
        if not dry and (mode == "sync" or del_files):
            return "L3", "版本更新全量减量同步（将从 ParaTranz 平台删除消失的词条或文件）"
        if dry:
            return "L1", "版本更新同步演练（dry_run=true），只计算差异不改平台"
        return "L2", "增量同步新版本提取词条到 ParaTranz 平台"

    if t in ("extraction_import", "extraction_upload", "project_version"):
        if _safe_bool(a.get("dry_run"), False):
            return "L1", f"演练调用 {t}（dry_run=true）"
        return "L2", f"批量修改/上传 ParaTranz 平台数据（{t}）"

    if t in ("plan", "translate", "review", "blocked_review", "glossary", "styleguide", "run", "sync_progress", "sync_tm"):
        return "L1", f"执行常规汉化流水线工具 {t}"

    # 未知工具一律按 L2 保守拦截
    return "L2", f"调用工具 {t}"
