"""扩展：插件 / SKILL / MCP 服务器的注册、本机自动探测与动态链接注入。

支持两种使用方式（均统一由本模块管理，唯一实现）：
1. **按需导入副本**（落地 `.ptz-state/{plugins,skills}/<id>/`）：与外部目录解耦，独立启停和删除；
2. **零拷贝动态链接注入**（默认开启）：自动探测本机常见 Agent 技能/插件库（`~/.agents/skills`、
   `~/.codex/skills`、`~/.claude/skills`、`~/.cursor/skills`、`~/.gemini/antigravity/skills`、
   `~/.codebuddy/skills`、`~/.dsh/skills` 等，以及用户自定义的附加扫描目录与 `PTZ_SKILL_DIRS` /
   `PTZ_PLUGIN_DIRS` 环境变量），跟随 Windows Junction / 符号链接原地读取元数据，直接把启用项
   注入 Agent 能力清单——Agent 在收到匹配请求时再按需读取对应 `SKILL.md` 全文，不浪费 token。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # PyYAML 已是依赖，这里只是防御
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

_DEFAULT_CONFIG: dict[str, Any] = {
    "auto_discover": True,
    "inject_discovered_skills": True,
    "inject_discovered_plugins": True,
    "extra_skill_dirs": [],
    "extra_plugin_dirs": [],
    "disabled_discovered": [],
}


def _default_skill_roots() -> list[Path]:
    """跨工具通用标准本机 SKILL 根目录（只返回真实存在的目录，不硬编码私人路径）。"""
    home = Path.home()
    cands: list[Path] = []
    raw_env = os.environ.get("PTZ_SKILL_DIRS", "")
    for seg in raw_env.split(os.pathsep):
        seg = seg.strip()
        if seg:
            cands.append(Path(seg).expanduser())
    cands.extend([
        home / ".agents" / "skills",
        home / ".claude" / "skills",
        home / ".codex" / "skills",
        home / ".cursor" / "skills",
        home / ".gemini" / "antigravity" / "skills",
        home / ".gemini" / "antigravity" / "global_skills",
        home / ".codebuddy" / "skills",
        home / ".dsh" / "skills",
    ])
    return _dedup_existing_dirs(cands)


def _default_plugin_roots() -> list[Path]:
    """跨工具通用标准本机插件根目录。"""
    home = Path.home()
    cands: list[Path] = []
    raw_env = os.environ.get("PTZ_PLUGIN_DIRS", "")
    for seg in raw_env.split(os.pathsep):
        seg = seg.strip()
        if seg:
            cands.append(Path(seg).expanduser())
    cands.extend([
        home / ".agents" / "plugins",
        home / ".claude" / "plugins",
        home / ".gemini" / "antigravity" / "plugins",
        home / ".dsh" / "plugins",
    ])
    return _dedup_existing_dirs(cands)


def _dedup_existing_dirs(paths: Sequence[Path]) -> list[Path]:
    out: list[Path] = []
    seen: set[str] = set()
    for p in paths:
        try:
            if not p.is_dir():
                continue
            key = os.path.normcase(str(p.resolve()))
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _parse_yaml(text: str) -> dict[str, Any]:
    if yaml is None:
        return {}
    try:
        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _parse_json_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """SKILL.md 的 `--- ... ---` 头。"""
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if not m:
        return {}, text
    return _parse_yaml(m.group(1)), m.group(2)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _target_if_linked(d: Path) -> str:
    """若目录是符号链接或 Windows Junction，返回真实目标路径；否则返回空串。"""
    try:
        resolved = d.resolve()
        raw = Path(os.path.abspath(str(d)))
        if os.path.normcase(str(resolved)) != os.path.normcase(str(raw)):
            return str(resolved)
    except OSError:
        pass
    return ""


def _has_entries(d: Path) -> bool:
    try:
        return d.is_dir() and any(d.iterdir())
    except OSError:
        return False


def _read_skill_dir(
    d: Path,
    *,
    source: str,
    enabled: bool,
    origin_root: str = "",
    imported: bool = False,
) -> "Extension | None":
    md = d / "SKILL.md"
    if not md.is_file():
        return None
    try:
        raw = md.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None
    meta, body = _parse_frontmatter(raw)
    first_line = next((ln.strip().lstrip("# ").strip() for ln in body.splitlines() if ln.strip()), "")
    desc = str(meta.get("description") or first_line)
    has_scripts = _has_entries(d / "scripts")
    has_refs = _has_entries(d / "references")
    return Extension(
        kind="skill",
        id=d.name,
        name=str(meta.get("display_name") or meta.get("name") or d.name),
        desc=desc,
        version=str(meta.get("version") or ""),
        author=str(meta.get("author") or ""),
        enabled=enabled,
        path=str(d),
        meta=meta,
        runtime="ready",
        note=(
            "动态链接（未复制），启用时直接注入 Agent 按需加载"
            if source == "discovered"
            else "已导入本地副本，启用时直接注入 Agent 按需加载"
        ),
        source=source,
        origin_root=origin_root,
        target_path=_target_if_linked(d),
        imported=imported,
        has_scripts=has_scripts,
        has_references=has_refs,
    )


def _read_plugin_dir(
    d: Path,
    *,
    source: str,
    enabled: bool,
    origin_root: str = "",
    imported: bool = False,
) -> "Extension | None":
    meta_yaml = d / "metadata.yaml"
    plugin_json = d / "plugin.json"
    claude_plugin_json = d / ".claude-plugin" / "plugin.json"
    main_py = d / "main.py"
    skill_md = d / "SKILL.md"

    if not any(p.is_file() for p in (meta_yaml, plugin_json, claude_plugin_json, main_py)):
        return None

    meta: dict[str, Any] = {}
    if meta_yaml.is_file():
        meta = _parse_yaml(meta_yaml.read_text(encoding="utf-8-sig", errors="replace"))
    elif plugin_json.is_file():
        meta = _parse_json_dict(plugin_json)
    elif claude_plugin_json.is_file():
        meta = _parse_json_dict(claude_plugin_json)

    bundled_skills: list[str] = []
    if (d / "skills").is_dir():
        try:
            bundled_skills = sorted(
                sub.name for sub in (d / "skills").iterdir()
                if sub.is_dir() and (sub / "SKILL.md").is_file()
            )
        except OSError:
            pass
    if bundled_skills:
        meta = {**meta, "bundled_skills": bundled_skills}

    has_prompt_source = (
        skill_md.is_file()
        or (d / "README.md").is_file()
        or bool(bundled_skills)
        or bool(meta.get("instructions") or meta.get("prompt"))
    )
    return Extension(
        kind="plugin",
        id=d.name,
        name=str(meta.get("display_name") or meta.get("name") or d.name),
        desc=str(meta.get("desc") or meta.get("short_desc") or meta.get("description") or ""),
        version=str(meta.get("version") or ""),
        author=str(meta.get("author") or ""),
        enabled=enabled,
        path=str(d),
        meta=meta,
        runtime="ready" if has_prompt_source else "metadata",
        note=(
            "动态探测的本机插件（Agent 可按需读取说明/附带技能，不自动执行插件代码）"
            if source == "discovered"
            else "已导入本地副本（Agent 可按需读取元信息与说明）"
        ),
        source=source,
        origin_root=origin_root,
        target_path=_target_if_linked(d),
        imported=imported,
        has_scripts=main_py.is_file() or (d / "scripts").is_dir(),
        has_references=bool(bundled_skills) or (d / "README.md").is_file(),
    )


@dataclass
class Extension:
    kind: str            # plugin | skill | mcp
    id: str
    name: str = ""
    desc: str = ""
    version: str = ""
    author: str = ""
    enabled: bool = True
    path: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    runtime: str = "ready"     # ready | metadata | pending
    note: str = ""
    source: str = "imported"   # imported | discovered
    origin_root: str = ""
    target_path: str = ""
    imported: bool = False
    has_scripts: bool = False
    has_references: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "id": self.id,
            "name": self.name or self.id,
            "desc": self.desc,
            "version": self.version,
            "author": self.author,
            "enabled": self.enabled,
            "path": self.path,
            "meta": self.meta,
            "runtime": self.runtime,
            "note": self.note,
            "source": self.source,
            "origin_root": self.origin_root,
            "target_path": self.target_path,
            "imported": self.imported,
            "has_scripts": self.has_scripts,
            "has_references": self.has_references,
        }


class ExtensionStore:
    def __init__(
        self,
        root: str | Path,
        *,
        discovery_roots: dict[str, Sequence[str | Path]] | None = None,
    ):
        self.root = Path(root)
        self.plugins_dir = self.root / "plugins"
        self.skills_dir = self.root / "skills"
        self.mcp_file = self.root / "mcp.json"
        self.config_file = self.root / "extensions_config.json"
        self._cfg_lock = threading.Lock()
        # 可选覆盖默认扫描根（供测试隔离，不依赖开发机本机技能库）
        self._discovery_override = discovery_roots
        for d in (self.plugins_dir, self.skills_dir):
            d.mkdir(parents=True, exist_ok=True)
        if not self.mcp_file.exists():
            self._write_mcp({"servers": {}})

    # ------------------------------------------------------------ 探测配置
    def get_config(self) -> dict[str, Any]:
        cfg = {k: (list(v) if isinstance(v, list) else v) for k, v in _DEFAULT_CONFIG.items()}
        if self.config_file.is_file():
            saved = _parse_json_dict(self.config_file)
            for k in ("auto_discover", "inject_discovered_skills", "inject_discovered_plugins"):
                if k in saved:
                    cfg[k] = bool(saved[k])
            for k in ("extra_skill_dirs", "extra_plugin_dirs", "disabled_discovered"):
                val = saved.get(k)
                if isinstance(val, list):
                    cfg[k] = [str(x).strip() for x in val if str(x).strip()]
        return cfg

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("配置必须是对象")
        with self._cfg_lock:
            cfg = self.get_config()
            for k in ("auto_discover", "inject_discovered_skills", "inject_discovered_plugins"):
                if k in patch:
                    if not isinstance(patch[k], bool):
                        raise ValueError(f"{k} 必须是布尔值")
                    cfg[k] = patch[k]
            for k in ("extra_skill_dirs", "extra_plugin_dirs", "disabled_discovered"):
                if k in patch:
                    val = patch[k]
                    if not isinstance(val, list):
                        raise ValueError(f"{k} 必须是字符串数组")
                    cleaned: list[str] = []
                    for item in val:
                        s = str(item or "").strip()
                        if s and s not in cleaned:
                            cleaned.append(s)
                    cfg[k] = cleaned
            _atomic_write_json(self.config_file, cfg)
            return cfg

    def _disabled_discovered_set(self) -> set[str]:
        return set(self.get_config().get("disabled_discovered") or [])

    def set_discovered_enabled(self, kind: str, ext_id: str, enabled: bool) -> bool:
        if kind not in ("skill", "plugin"):
            return False
        items = self.discover_skills() if kind == "skill" else self.discover_plugins()
        if not any(x.id == ext_id for x in items):
            return False
        with self._cfg_lock:
            cfg = self.get_config()
            token = f"{kind}:{ext_id}"
            disabled = [x for x in cfg["disabled_discovered"] if x != token]
            if not enabled:
                disabled.append(token)
            cfg["disabled_discovered"] = disabled
            _atomic_write_json(self.config_file, cfg)
            return True

    def batch_action(
        self,
        kind: str,
        action: str,
        items: Sequence[dict[str, Any] | str],
    ) -> dict[str, Any]:
        """对一批 SKILL / 插件 / MCP 执行单次原子批量管理（启停 / 导入副本 / 移除）。

        安全约束：
        - `remove` 绝不删除动态链接指向的外部目录，仅移除 `.ptz-state/` 下的已导入副本或 MCP 条目；
        - `extensions_config.json` 与 `mcp.json` 各自合并为单次原子写盘，避免并发覆盖与多次 IO。
        """
        if kind not in ("skill", "plugin", "mcp"):
            raise ValueError(f"未知扩展类型：{kind}")
        if action not in ("enable", "disable", "import", "remove"):
            raise ValueError(f"未知批量动作：{action}")
        if kind == "mcp" and action == "import":
            raise ValueError("MCP 不支持导入副本动作")
        if not isinstance(items, (list, tuple)) or not items:
            raise ValueError("items 必须是非空数组")
        if len(items) > 500:
            raise ValueError("单次批量操作最多 500 项")

        normalized: list[tuple[str, str]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for raw in items:
            if isinstance(raw, str):
                eid, src = raw.strip(), ""
            elif isinstance(raw, dict):
                eid = str(raw.get("id") or "").strip()
                src = str(raw.get("source") or "").strip()
            else:
                continue
            if not eid:
                continue
            if src not in ("", "imported", "discovered"):
                raise ValueError(f"未知来源标记：{src}")
            key = (eid, src)
            if key not in seen_pairs:
                seen_pairs.add(key)
                normalized.append(key)
        if not normalized:
            raise ValueError("没有有效的目标项")

        succeeded: list[str] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []

        # ---- MCP 批量：单次读-改-写 mcp.json
        if kind == "mcp":
            with self._cfg_lock:
                data = self._read_mcp()
                servers = data.setdefault("servers", {})
                changed = False
                for eid, _src in normalized:
                    if eid not in servers:
                        failed.append({"id": eid, "reason": "MCP 服务器不存在"})
                        continue
                    if action == "remove":
                        servers.pop(eid, None)
                        succeeded.append(eid)
                        changed = True
                    else:
                        servers[eid]["enabled"] = action == "enable"
                        succeeded.append(eid)
                        changed = True
                if changed:
                    self._write_mcp(data)
            return {
                "kind": kind,
                "action": action,
                "succeeded": succeeded,
                "skipped": skipped,
                "failed": failed,
                "count": len(succeeded),
            }

        # ---- SKILL / Plugin 批量
        base_dir = self.skills_dir if kind == "skill" else self.plugins_dir
        disc_map = {
            x.id: x
            for x in (self.discover_skills() if kind == "skill" else self.discover_plugins())
        }

        if action in ("enable", "disable"):
            want = action == "enable"
            disc_updates: list[str] = []
            for eid, src in normalized:
                safe_name = Path(eid).name
                imp_dir = base_dir / safe_name if safe_name == eid else None
                is_imp = imp_dir is not None and imp_dir.is_dir()
                if src == "discovered":
                    if eid not in disc_map:
                        failed.append({"id": eid, "reason": "本机探测列表中未找到该项"})
                        continue
                    disc_updates.append(eid)
                    succeeded.append(eid)
                elif is_imp and imp_dir is not None:
                    flag = imp_dir / ".disabled"
                    try:
                        if want and flag.exists():
                            flag.unlink()
                        elif not want and not flag.exists():
                            flag.write_text(str(time.time()), encoding="utf-8")
                        succeeded.append(eid)
                    except OSError as exc:
                        failed.append({"id": eid, "reason": str(exc)})
                elif src == "" and eid in disc_map:
                    disc_updates.append(eid)
                    succeeded.append(eid)
                else:
                    failed.append({"id": eid, "reason": "扩展不存在"})

            if disc_updates:
                with self._cfg_lock:
                    cfg = self.get_config()
                    disabled_set = set(cfg.get("disabled_discovered") or [])
                    for eid in disc_updates:
                        tok = f"{kind}:{eid}"
                        if want:
                            disabled_set.discard(tok)
                        else:
                            disabled_set.add(tok)
                    cfg["disabled_discovered"] = sorted(disabled_set)
                    _atomic_write_json(self.config_file, cfg)

        elif action == "import":
            installer = self.install_skill if kind == "skill" else self.install_plugin
            for eid, _src in normalized:
                safe_name = Path(eid).name
                if safe_name == eid and (base_dir / safe_name).exists():
                    skipped.append({"id": eid, "reason": "已导入本地副本"})
                    continue
                cand = disc_map.get(eid)
                if cand is None:
                    failed.append({"id": eid, "reason": "本机探测列表中未找到该项"})
                    continue
                try:
                    installer(cand.path)
                    succeeded.append(eid)
                except (ValueError, OSError) as exc:
                    failed.append({"id": eid, "reason": str(exc)})

        elif action == "remove":
            remover = self.remove_skill if kind == "skill" else self.remove_plugin
            for eid, src in normalized:
                if src == "discovered":
                    skipped.append({"id": eid, "reason": "动态链接项位于外部目录，不删除源文件"})
                    continue
                if Path(eid).name != eid:
                    failed.append({"id": eid, "reason": "非法的扩展 id"})
                    continue
                try:
                    if remover(eid):
                        succeeded.append(eid)
                    else:
                        failed.append({"id": eid, "reason": "已导入副本不存在"})
                except OSError as exc:
                    failed.append({"id": eid, "reason": str(exc)})

        return {
            "kind": kind,
            "action": action,
            "succeeded": succeeded,
            "skipped": skipped,
            "failed": failed,
            "count": len(succeeded),
        }

    def scan_roots(self, kind: str) -> list[Path]:
        cfg = self.get_config()
        extras = [
            Path(p).expanduser()
            for p in cfg.get("extra_skill_dirs" if kind == "skill" else "extra_plugin_dirs", [])
            if p
        ]
        if self._discovery_override is not None:
            base = [Path(p).expanduser() for p in self._discovery_override.get(kind, ())]
        else:
            base = _default_skill_roots() if kind == "skill" else _default_plugin_roots()
        return _dedup_existing_dirs([*extras, *base])

    # ------------------------------------------------------------------ MCP
    def _read_mcp(self) -> dict[str, Any]:
        try:
            data = json.loads(self.mcp_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {"servers": {}}
        except (json.JSONDecodeError, OSError):
            return {"servers": {}}

    def _write_mcp(self, data: dict[str, Any]) -> None:
        _atomic_write_json(self.mcp_file, data)

    def mcp_servers(self) -> list[Extension]:
        out = []
        for name, cfg in (self._read_mcp().get("servers") or {}).items():
            if not isinstance(cfg, dict):
                continue
            out.append(
                Extension(
                    kind="mcp",
                    id=name,
                    name=name,
                    desc=cfg.get("description", "") or f"{cfg.get('command', '')} {' '.join(cfg.get('args') or [])}".strip(),
                    enabled=bool(cfg.get("enabled", True)),
                    meta=cfg,
                    runtime="pending" if not cfg.get("enabled") else "ready",
                    note="" if cfg.get("enabled") else "已停用",
                )
            )
        return out

    def upsert_mcp(self, name: str, cfg: dict[str, Any]) -> None:
        data = self._read_mcp()
        servers = data.setdefault("servers", {})
        servers[name] = {**servers.get(name, {}), **cfg}
        self._write_mcp(data)

    def remove_mcp(self, name: str) -> bool:
        data = self._read_mcp()
        servers = data.get("servers") or {}
        if name not in servers:
            return False
        servers.pop(name)
        self._write_mcp(data)
        return True

    # -------------------------------------------------------------- 已导入插件
    def plugins(self) -> list[Extension]:
        out = []
        for d in sorted(self.plugins_dir.iterdir()) if self.plugins_dir.exists() else []:
            if not d.is_dir():
                continue
            ext = _read_plugin_dir(
                d,
                source="imported",
                enabled=not (d / ".disabled").exists(),
                imported=True,
            )
            if ext is None:
                # 兼容旧目录结构：即便缺少标准文件也保留显示
                disabled = (d / ".disabled").exists()
                ext = Extension(
                    kind="plugin",
                    id=d.name,
                    name=d.name,
                    enabled=not disabled,
                    path=str(d),
                    runtime="metadata",
                    note="已导入本地副本",
                    source="imported",
                    imported=True,
                )
            out.append(ext)
        return out

    def install_plugin(self, src: str | Path) -> Extension:
        """从本地目录导入插件（要求有 metadata.yaml / plugin.json / main.py）。"""
        src = Path(src).expanduser()
        if not src.is_dir():
            raise ValueError(f"不是目录：{src}")
        if not any(
            (src / name).is_file()
            for name in ("metadata.yaml", "plugin.json", "main.py")
        ) and not (src / ".claude-plugin" / "plugin.json").is_file():
            raise ValueError("目录里既没有 metadata.yaml / plugin.json 也没有 main.py，不像是插件目录")
        dest = self.plugins_dir / src.name
        if dest.exists():
            raise ValueError(f"插件已存在：{src.name}")
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        return next(
            (p for p in self.plugins() if p.id == src.name), None
        ) or Extension(kind="plugin", id=src.name)

    def remove_plugin(self, plugin_id: str) -> bool:
        d = self.plugins_dir / Path(plugin_id).name
        if not d.is_dir():
            return False
        shutil.rmtree(d)
        return True

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> bool:
        d = self.plugins_dir / Path(plugin_id).name
        if d.is_dir():
            flag = d / ".disabled"
            if enabled and flag.exists():
                flag.unlink()
            elif not enabled and not flag.exists():
                flag.write_text(str(time.time()), encoding="utf-8")
            return True
        # 未导入但在本机探测列表中：直接切动态链接启停状态
        return self.set_discovered_enabled("plugin", plugin_id, enabled)

    # -------------------------------------------------------------- 已导入 SKILL
    def skills(self) -> list[Extension]:
        out = []
        for d in sorted(self.skills_dir.iterdir()) if self.skills_dir.exists() else []:
            if not d.is_dir():
                continue
            ext = _read_skill_dir(
                d,
                source="imported",
                enabled=not (d / ".disabled").exists(),
                imported=True,
            )
            if ext is not None:
                out.append(ext)
        return out

    def install_skill(self, src: str | Path) -> Extension:
        src = Path(src).expanduser()
        if not (src / "SKILL.md").is_file():
            raise ValueError("目录里没有 SKILL.md")
        dest = self.skills_dir / src.name
        if dest.exists():
            raise ValueError(f"SKILL 已存在：{src.name}")
        shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        return next((s for s in self.skills() if s.id == src.name),
                    Extension(kind="skill", id=src.name))

    def remove_skill(self, skill_id: str) -> bool:
        d = self.skills_dir / Path(skill_id).name
        if not d.is_dir():
            return False
        shutil.rmtree(d)
        return True

    def set_skill_enabled(self, skill_id: str, enabled: bool) -> bool:
        d = self.skills_dir / Path(skill_id).name
        if d.is_dir():
            flag = d / ".disabled"
            if enabled and flag.exists():
                flag.unlink()
            elif not enabled and not flag.exists():
                flag.write_text(str(time.time()), encoding="utf-8")
            return True
        # 未导入但在本机探测列表中：直接切动态链接启停状态
        return self.set_discovered_enabled("skill", skill_id, enabled)

    # ------------------------------------------------------- 本机自动探测（零拷贝）
    def discover_skills(self) -> list[Extension]:
        cfg = self.get_config()
        if not cfg.get("auto_discover", True):
            return []
        imported_ids = {s.id for s in self.skills()}
        disabled = self._disabled_discovered_set()
        out: list[Extension] = []
        seen_ids: set[str] = set()
        seen_real: set[str] = set()
        for root in self.scan_roots("skill"):
            try:
                entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                    real_key = os.path.normcase(str(entry.resolve()))
                except OSError:
                    continue
                if entry.name in seen_ids or real_key in seen_real:
                    continue
                ext = _read_skill_dir(
                    entry,
                    source="discovered",
                    enabled=f"skill:{entry.name}" not in disabled,
                    origin_root=str(root),
                    imported=entry.name in imported_ids,
                )
                if ext is None:
                    continue
                seen_ids.add(entry.name)
                seen_real.add(real_key)
                out.append(ext)
        return out

    def discover_plugins(self) -> list[Extension]:
        cfg = self.get_config()
        if not cfg.get("auto_discover", True):
            return []
        imported_ids = {p.id for p in self.plugins()}
        disabled = self._disabled_discovered_set()
        out: list[Extension] = []
        seen_ids: set[str] = set()
        seen_real: set[str] = set()
        for root in self.scan_roots("plugin"):
            try:
                entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_dir():
                        continue
                    real_key = os.path.normcase(str(entry.resolve()))
                except OSError:
                    continue
                if entry.name in seen_ids or real_key in seen_real:
                    continue
                ext = _read_plugin_dir(
                    entry,
                    source="discovered",
                    enabled=f"plugin:{entry.name}" not in disabled,
                    origin_root=str(root),
                    imported=entry.name in imported_ids,
                )
                if ext is None:
                    continue
                seen_ids.add(entry.name)
                seen_real.add(real_key)
                out.append(ext)
        return out

    def discovered_all(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "plugins": [p.as_dict() for p in self.discover_plugins()],
            "skills": [s.as_dict() for s in self.discover_skills()],
        }

    # ------------------------------------------------- 动态注入 Agent（按需加载）
    def active_for_agent(self) -> list[Extension]:
        """返回当前对 Agent 生效的全部技能与插件（已导入优先，同 id 覆盖本机探测）。"""
        cfg = self.get_config()
        out: list[Extension] = []

        imported_skills = self.skills()
        imported_skill_ids = {s.id for s in imported_skills}
        out.extend(s for s in imported_skills if s.enabled)
        if cfg.get("auto_discover", True) and cfg.get("inject_discovered_skills", True):
            for s in self.discover_skills():
                if s.enabled and s.id not in imported_skill_ids:
                    out.append(s)

        imported_plugins = self.plugins()
        imported_plugin_ids = {p.id for p in imported_plugins}
        out.extend(p for p in imported_plugins if p.enabled)
        if cfg.get("auto_discover", True) and cfg.get("inject_discovered_plugins", True):
            for p in self.discover_plugins():
                if p.enabled and p.id not in imported_plugin_ids:
                    out.append(p)

        return out

    def find_extension(self, kind: str, ext_id: str) -> Extension | None:
        """按 kind + id 查找扩展（已导入优先，其次本机探测）。"""
        if kind == "skill":
            for s in self.skills():
                if s.id == ext_id:
                    return s
            for s in self.discover_skills():
                if s.id == ext_id:
                    return s
        elif kind == "plugin":
            for p in self.plugins():
                if p.id == ext_id:
                    return p
            for p in self.discover_plugins():
                if p.id == ext_id:
                    return p
        return None

    def read_content(self, kind: str, ext_id: str, *, max_chars: int = 12000) -> dict[str, Any]:
        """按需读取技能/插件正文与附带资源清单（自动脱敏，绝不执行本地代码）。"""
        from .extraction.analyze import _scrub

        ext = self.find_extension(kind, ext_id)
        if ext is None:
            raise FileNotFoundError(f"扩展不存在：{kind}/{ext_id}")
        base = Path(ext.path)
        content = ""
        doc_file = ""
        try:
            if kind == "skill":
                cand = base / "SKILL.md"
                if cand.is_file():
                    doc_file = "SKILL.md"
                    content = cand.read_text(encoding="utf-8-sig", errors="replace")
            else:
                for name in ("SKILL.md", "README.md", "metadata.yaml", "plugin.json"):
                    cand = base / name
                    if cand.is_file():
                        doc_file = name
                        content = cand.read_text(encoding="utf-8-sig", errors="replace")
                        break
                if not content and (base / ".claude-plugin" / "plugin.json").is_file():
                    doc_file = ".claude-plugin/plugin.json"
                    content = (base / doc_file).read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            content = ""

        truncated = len(content) > max_chars
        cleaned = _scrub(content[:max_chars])

        scripts: list[str] = []
        refs: list[str] = []
        try:
            if (base / "scripts").is_dir():
                scripts = sorted(p.name for p in (base / "scripts").iterdir() if p.is_file())[:30]
        except OSError:
            scripts = []
        try:
            if (base / "references").is_dir():
                refs = sorted(p.name for p in (base / "references").iterdir() if p.is_file())[:30]
        except OSError:
            refs = []

        return {
            "extension": ext.as_dict(),
            "doc_file": doc_file,
            "content": cleaned,
            "truncated": truncated,
            "files": {"scripts": scripts, "references": refs},
        }

    def agent_catalog_text(self, *, max_items: int = 80) -> str:
        """把当前生效的技能/插件压缩成轻量目录文本，供 Agent 按需挑选。"""
        active = self.active_for_agent()[:max_items]
        if not active:
            return ""
        lines: list[str] = []
        for ext in active:
            desc = " ".join((ext.desc or "").split())[:140]
            tag = "skill" if ext.kind == "skill" else "plugin"
            src = "动态" if ext.source == "discovered" else "已导入"
            lines.append(f"- [{tag}:{ext.id}] ({src}) {ext.name}：{desc or '（无描述）'}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ 汇总
    def all(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "plugins": [p.as_dict() for p in self.plugins()],
            "skills": [s.as_dict() for s in self.skills()],
            "mcp": [m.as_dict() for m in self.mcp_servers()],
        }

    def snapshot(self) -> dict[str, Any]:
        """完整快照：已导入 + 本机探测 + 探测配置 + Agent 生效计数（单次扫描，避免重复 IO）。"""
        cfg = self.get_config()
        imp_plugins = self.plugins()
        imp_skills = self.skills()
        imp_mcp = self.mcp_servers()
        disc_plugins = self.discover_plugins()
        disc_skills = self.discover_skills()

        imp_skill_ids = {s.id for s in imp_skills}
        imp_plugin_ids = {p.id for p in imp_plugins}
        active_skills = sum(1 for s in imp_skills if s.enabled)
        if cfg.get("auto_discover", True) and cfg.get("inject_discovered_skills", True):
            active_skills += sum(
                1 for s in disc_skills if s.enabled and s.id not in imp_skill_ids
            )
        active_plugins = sum(1 for p in imp_plugins if p.enabled)
        if cfg.get("auto_discover", True) and cfg.get("inject_discovered_plugins", True):
            active_plugins += sum(
                1 for p in disc_plugins if p.enabled and p.id not in imp_plugin_ids
            )

        return {
            "extensions": {
                "plugins": [p.as_dict() for p in imp_plugins],
                "skills": [s.as_dict() for s in imp_skills],
                "mcp": [m.as_dict() for m in imp_mcp],
            },
            "discovered": {
                "plugins": [p.as_dict() for p in disc_plugins],
                "skills": [s.as_dict() for s in disc_skills],
            },
            "config": {
                **cfg,
                "scan_roots": {
                    "skills": [str(p) for p in self.scan_roots("skill")],
                    "plugins": [str(p) for p in self.scan_roots("plugin")],
                },
            },
            "active_summary": {
                "skills": active_skills,
                "plugins": active_plugins,
            },
        }
