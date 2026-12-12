"""Agent 中台 Phase 2：游戏工作区读写、快照备份/恢复与提取器源码直改。

安全纪律：
- 凭据红线：所有文件读写前先过 `is_sensitive_path`（硬拒 `settings.json` / `.env` / 密钥 / 数据库），
  读取内容再过 `_scrub` + `redactor` 脱敏；
- 目录守卫：游戏目录必须通过 `extraction.check_game_dir`（拒盘符根 / 系统目录 / 用户主目录），
  文件操作严格限制在 `game_dir` 根内（拒绝路径穿越与越界符号链接）；
- 写前快照：任何对已有游戏文件的覆写/补丁都先备份到 `<state_dir>/agent_backups/<id>/` + `manifest.json`，
  并支持一键还原；绝不在游戏目录内制造垃圾备份文件；
- 提取器源码直改：落在 `<state_dir>/extractors/<id>/`（不碰内置包文件，内置包源码归 Phase 3 Layer 2 管），
  写盘前必过 Python `compile()` 语法预检并把旧版存档到 `.backup/`。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import yaml

from ...writeback.pipeline import _check_syntax_external, _check_syntax_text
from ..extraction import (
    ENTRY_FILE,
    ExtractionError,
    _extractor_root,
    check_game_dir,
    check_id,
    get_extractor,
)
from ..extraction.analyze import _scrub
from ..params import as_bool, as_int
from .permissions import is_sensitive_path
from .tools_hub import HubToolContext, HubToolRegistry, HubToolSpec

_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", ".idea", ".vscode"})
_BINARY_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".dds", ".tga",
    ".ogg", ".mp3", ".wav", ".m4a", ".flac", ".mp4", ".webm", ".avi",
    ".exe", ".dll", ".so", ".dylib", ".pyd", ".zip", ".7z", ".rar", ".tar", ".gz",
    ".ttf", ".otf", ".woff", ".woff2", ".pdf", ".pak", ".rgss3a", ".rpa",
})
_MAX_READ_BYTES = 4 * 1024 * 1024
_MAX_WRITE_BYTES = 2 * 1024 * 1024
_MAX_DIFF_CHARS = 24_000


def _resolve_game_root(args: dict[str, Any], tctx: HubToolContext) -> Path:
    raw = str(args.get("game_dir") or tctx.game_dir or "").strip()
    if not raw:
        raise ValueError("未指定游戏目录：请先在顶部绑定「游戏目录」或在参数中传入 game_dir 绝对路径")
    return check_game_dir(raw)


def _resolve_game_target(
    game_root: Path,
    rel: str,
    *,
    state_dir: Path,
    must_exist: bool,
) -> Path:
    clean = str(rel or "").replace("\\", "/").strip().lstrip("/")
    if not clean or ":" in clean or ".." in clean.split("/"):
        raise ValueError(f"非法相对路径：{rel!r}")
    root_res = game_root.resolve()
    target = (root_res / clean).resolve()
    if target != root_res and root_res not in target.parents:
        raise ValueError(f"路径越界（超出游戏目录）：{rel!r}")
    bad, reason = is_sensitive_path(target, state_dir=state_dir)
    if bad:
        raise PermissionError(reason)
    if must_exist and not target.is_file():
        raise FileNotFoundError(f"文件不存在：{clean}")
    return target


def _unified_diff(old: str, new: str, label: str) -> str:
    diff_lines = list(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            n=3,
        )
    )
    txt = "".join(diff_lines)
    if not txt:
        return "（内容无变化）"
    if len(txt) > _MAX_DIFF_CHARS:
        return txt[:_MAX_DIFF_CHARS] + f"\n... [Diff 已截断，总长 {len(txt)} 字符]"
    return txt


def _atomic_write_text(path: Path, content: str, *, encoding: str = "utf-8") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = content.encode(encoding)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=f".tmp{path.suffix}", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(payload)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _backup_game_file(state_dir: Path, game_root: Path, target: Path, *, tool: str) -> dict[str, Any]:
    """写前把原文件快照落到 `<state_dir>/agent_backups/<backup_id>/` + manifest.json。"""
    bid = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    bdir = Path(state_dir) / "agent_backups" / bid
    bdir.mkdir(parents=True, exist_ok=True)
    rel = target.resolve().relative_to(game_root.resolve()).as_posix()
    existed = target.is_file()
    sha = ""
    saved_file = ""
    if existed:
        raw = target.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        dst = bdir / "original.bin"
        dst.write_bytes(raw)
        saved_file = dst.name
    manifest = {
        "backup_id": bid,
        "created_at": time.time(),
        "tool": tool,
        "game_dir": str(game_root.resolve()),
        "rel_path": rel,
        "target_path": str(target.resolve()),
        "existed": existed,
        "sha256": sha,
        "saved_file": saved_file,
    }
    (bdir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def list_workspace_backups(state_dir: Path, *, limit: int = 30) -> list[dict[str, Any]]:
    root = Path(state_dir) / "agent_backups"
    if not root.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for d in sorted(root.iterdir(), reverse=True):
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


def restore_workspace_backup(state_dir: Path, backup_id: str) -> dict[str, Any]:
    bid = check_id(str(backup_id or "").strip(), "备份 ID")
    bdir = Path(state_dir) / "agent_backups" / bid
    mf = bdir / "manifest.json"
    if not mf.is_file():
        raise FileNotFoundError(f"找不到工作区备份：{bid}")
    manifest = json.loads(mf.read_text(encoding="utf-8"))
    game_root = check_game_dir(manifest["game_dir"])
    target = _resolve_game_target(game_root, manifest["rel_path"], state_dir=state_dir, must_exist=False)
    if manifest.get("existed"):
        src = bdir / str(manifest.get("saved_file") or "original.bin")
        if not src.is_file():
            raise FileNotFoundError("备份文件内容缺失，无法还原")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, target)
        return {"ok": True, "backup_id": bid, "action": "restored", "path": str(target)}
    # 原来不存在的新建文件：还原即删除该文件
    if target.is_file():
        target.unlink()
        return {"ok": True, "backup_id": bid, "action": "removed_created_file", "path": str(target)}
    return {"ok": True, "backup_id": bid, "action": "already_absent", "path": str(target)}


def _apply_patch_edits(original: str, edits: list[dict[str, Any]]) -> str:
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits 必须是非空数组，每项包含 old_text 和 new_text")
    cur = original
    for idx, ed in enumerate(edits, 1):
        if not isinstance(ed, dict) or "old_text" not in ed or "new_text" not in ed:
            raise ValueError(f"第 {idx} 条 edit 缺少 old_text 或 new_text")
        old_t = str(ed["old_text"])
        new_t = str(ed["new_text"])
        if not old_t:
            raise ValueError(f"第 {idx} 条 edit 的 old_text 不能为空")
        cnt = cur.count(old_t)
        if cnt == 0:
            raise ValueError(f"第 {idx} 条 edit 的 old_text 在文件中未找到，请先调用 game_read 核对精确文本")
        if cnt > 1 and not as_bool(ed.get("replace_all"), name="replace_all", default=False):
            raise ValueError(f"第 {idx} 条 edit 的 old_text 出现 {cnt} 次（存在歧义），请扩大上下文或显式传 replace_all=true")
        cur = cur.replace(old_t, new_t) if cnt > 1 else cur.replace(old_t, new_t, 1)
    return cur


def _syntax_verify(rel: str, new_text: str, old_text: str, target: Path) -> str | None:
    """复用 writeback/pipeline 的唯一语法检查实现（JSON/Python/JS/Lua）。"""
    warns: list[str] = []
    err = _check_syntax_text(rel, new_text, old_text, warns.append)
    if err:
        return err
    # 外部校验（JS/Lua）仅对写好的临时文件检查，不产生副作用
    ext = target.suffix.lower()
    if ext in (".js", ".mjs", ".cjs", ".lua"):
        fd, tmp_name = tempfile.mkstemp(prefix=".ptz-chk-", suffix=ext)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fp:
                fp.write(new_text.encode("utf-8"))
            baseline = target if target.is_file() else tmp
            return _check_syntax_external(tmp, baseline, rel, warns.append)
        finally:
            tmp.unlink(missing_ok=True)
    return None


def register_workspace_tools(
    hub_tools: HubToolRegistry,
    *,
    state_dir: Path,
    redactor: Callable[[str], str] | None = None,
) -> None:
    """向 Agent 中台注册 Phase 2 游戏工作区与提取器代码直改工具。"""

    def _clean(s: str) -> str:
        s2 = _scrub(s)
        return redactor(s2) if redactor else s2

    # 1. game_tree
    def _t_game_tree(args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        root = _resolve_game_root(args, tctx)
        sub = str(args.get("subdir") or "").replace("\\", "/").strip().strip("/")
        base = root
        if sub:
            if ".." in sub.split("/") or ":" in sub:
                raise ValueError(f"非法子目录：{sub!r}")
            base = (root / sub).resolve()
            if base != root.resolve() and root.resolve() not in base.parents:
                raise ValueError("子目录超出游戏目录范围")
            if not base.is_dir():
                raise FileNotFoundError(f"子目录不存在：{sub}")
        max_depth = max(1, min(6, as_int(args.get("max_depth"), name="max_depth", default=3)))
        max_entries = max(10, min(500, as_int(args.get("limit"), name="limit", default=200)))
        entries: list[dict[str, Any]] = []
        truncated = False
        base_depth = len(base.parts)
        for cur, dirs, files in os.walk(base):
            cp = Path(cur)
            depth = len(cp.parts) - base_depth
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            if depth >= max_depth:
                dirs[:] = []
            for d in list(dirs):
                dp = cp / d
                rel = dp.relative_to(root).as_posix() + "/"
                entries.append({"path": rel, "kind": "dir"})
                if len(entries) >= max_entries:
                    truncated = True
                    break
            if truncated:
                break
            for fn in sorted(files):
                fp = cp / fn
                try:
                    fp_res = fp.resolve()
                except OSError:
                    continue
                root_res = root.resolve()
                if fp_res != root_res and root_res not in fp_res.parents:
                    continue
                if is_sensitive_path(fp, state_dir=state_dir)[0]:
                    continue
                rel = fp.relative_to(root).as_posix()
                try:
                    sz = fp.stat().st_size
                except OSError:
                    sz = 0
                entries.append({"path": rel, "kind": "file", "size": sz})
                if len(entries) >= max_entries:
                    truncated = True
                    break
            if truncated:
                break
        return {
            "ok": True,
            "game_dir": str(root),
            "subdir": sub or ".",
            "count": len(entries),
            "truncated": truncated,
            "entries": entries,
        }

    # 2. game_read
    def _t_game_read(args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        root = _resolve_game_root(args, tctx)
        rel = str(args.get("path") or "").strip()
        target = _resolve_game_target(root, rel, state_dir=state_dir, must_exist=True)
        sz = target.stat().st_size
        if sz > _MAX_READ_BYTES:
            return {"ok": False, "error": f"文件过大（{sz} 字节，上限 {_MAX_READ_BYTES}）"}
        if target.suffix.lower() in _BINARY_EXTS:
            return {"ok": False, "error": f"检测到二进制资源文件（{target.suffix}），不支持文本读取"}
        raw = target.read_text(encoding="utf-8-sig", errors="replace")
        lines = raw.splitlines()
        st = max(1, as_int(args.get("start_line"), name="start_line", default=1))
        lim = max(1, min(300, as_int(args.get("max_lines"), name="max_lines", default=120)))
        sliced = lines[st - 1 : st - 1 + lim]
        numbered = "\n".join(f"{st + i}: {ln}" for i, ln in enumerate(sliced))
        return {
            "ok": True,
            "path": target.relative_to(root.resolve()).as_posix(),
            "start_line": st,
            "end_line": st + len(sliced) - 1,
            "total_lines": len(lines),
            "next_line": (st + len(sliced)) if (st + len(sliced) - 1) < len(lines) else None,
            "content": _clean(numbered[:14_000]),
        }

    # 2b. local_read_file（按绝对路径只读查阅任意非敏感本地文档，如外部 README / 汉化说明 / 日志）
    def _t_local_read_file(args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        raw_p = str(args.get("path") or "").strip()
        if not raw_p:
            raise ValueError("path 不能为空，请传入本机文件绝对路径")
        p = Path(raw_p).expanduser()
        if not p.is_absolute():
            raise ValueError("local_read_file 必须传入绝对路径（游戏目录内相对路径请用 game_read）")
        target = p.resolve()
        bad, reason = is_sensitive_path(target, state_dir=state_dir)
        if bad:
            raise PermissionError(reason)
        if not target.is_file():
            raise FileNotFoundError(f"文件不存在：{target}")
        sz = target.stat().st_size
        if sz > _MAX_READ_BYTES:
            return {"ok": False, "error": f"文件过大（{sz} 字节，上限 {_MAX_READ_BYTES}）"}
        if target.suffix.lower() in _BINARY_EXTS:
            return {"ok": False, "error": f"检测到二进制文件（{target.suffix}），不支持文本读取"}
        raw = target.read_text(encoding="utf-8-sig", errors="replace")
        lines = raw.splitlines()
        st = max(1, as_int(args.get("start_line"), name="start_line", default=1))
        lim = max(1, min(300, as_int(args.get("max_lines"), name="max_lines", default=150)))
        sliced = lines[st - 1 : st - 1 + lim]
        numbered = "\n".join(f"{st + i}: {ln}" for i, ln in enumerate(sliced))
        return {
            "ok": True,
            "path": str(target),
            "start_line": st,
            "end_line": st + len(sliced) - 1,
            "total_lines": len(lines),
            "next_line": (st + len(sliced)) if (st + len(sliced) - 1) < len(lines) else None,
            "content": _clean(numbered[:14_000]),
        }

    # 3. game_search
    def _t_game_search(args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        root = _resolve_game_root(args, tctx)
        query = str(args.get("query") or "").strip()
        if not query or len(query) > 200:
            raise ValueError("query 不能为空且长度不超过 200")
        use_regex = as_bool(args.get("regex"), name="regex", default=False)
        case_sens = as_bool(args.get("case_sensitive"), name="case_sensitive", default=False)
        ext_filter = str(args.get("ext") or "").strip().lower()
        max_hits = max(1, min(60, as_int(args.get("limit"), name="limit", default=25)))
        rx = None
        if use_regex:
            try:
                rx = re.compile(query, 0 if case_sens else re.IGNORECASE)
            except re.error as exc:
                raise ValueError(f"正则表达式语法错误：{exc}") from exc
        q_cmp = query if case_sens else query.lower()
        matches: list[dict[str, Any]] = []
        scanned = 0
        for cur, dirs, files in os.walk(root):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
            for fn in sorted(files):
                fp = Path(cur) / fn
                suf = fp.suffix.lower()
                if suf in _BINARY_EXTS:
                    continue
                if ext_filter and suf != (ext_filter if ext_filter.startswith(".") else "." + ext_filter):
                    continue
                try:
                    fp_res = fp.resolve()
                except OSError:
                    continue
                root_res = root.resolve()
                if fp_res != root_res and root_res not in fp_res.parents:
                    continue
                if is_sensitive_path(fp, state_dir=state_dir)[0]:
                    continue
                scanned += 1
                if scanned > 2000:
                    break
                try:
                    if fp.stat().st_size > 2 * 1024 * 1024:
                        continue
                    lines = fp.read_text(encoding="utf-8-sig", errors="replace").splitlines()
                except OSError:
                    continue
                rel = fp.relative_to(root.resolve()).as_posix()
                for i, ln in enumerate(lines, 1):
                    hit = bool(rx.search(ln)) if rx is not None else (q_cmp in (ln if case_sens else ln.lower()))
                    if hit:
                        matches.append({
                            "path": rel,
                            "line": i,
                            "excerpt": _clean(ln[:300]),
                        })
                        if len(matches) >= max_hits:
                            return {"ok": True, "query": query, "scanned_files": scanned, "truncated": True, "matches": matches}
            if scanned > 2000:
                break
        return {"ok": True, "query": query, "scanned_files": scanned, "truncated": False, "matches": matches}

    # 4. game_patch (精准补丁改游戏文件)
    def _diff_game_patch(args: dict[str, Any], tctx: HubToolContext) -> str:
        root = _resolve_game_root(args, tctx)
        rel = str(args.get("path") or "").strip()
        target = _resolve_game_target(root, rel, state_dir=state_dir, must_exist=True)
        old_text = target.read_text(encoding="utf-8-sig", errors="replace")
        new_text = _apply_patch_edits(old_text, args.get("edits") or [])
        return _unified_diff(old_text, new_text, target.relative_to(root.resolve()).as_posix())

    def _t_game_patch(args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        root = _resolve_game_root(args, tctx)
        rel = str(args.get("path") or "").strip()
        target = _resolve_game_target(root, rel, state_dir=state_dir, must_exist=True)
        old_text = target.read_text(encoding="utf-8-sig", errors="replace")
        new_text = _apply_patch_edits(old_text, args.get("edits") or [])
        if len(new_text.encode("utf-8")) > _MAX_WRITE_BYTES:
            raise ValueError("修改后文件超过 2 MiB 上限")
        rel_norm = target.relative_to(root.resolve()).as_posix()
        if as_bool(args.get("syntax_check"), name="syntax_check", default=True):
            syn_err = _syntax_verify(rel_norm, new_text, old_text, target)
            if syn_err:
                return {"ok": False, "error": f"语法校验失败，已拒绝写入：{syn_err}"}
        bak = _backup_game_file(state_dir, root, target, tool="game_patch")
        _atomic_write_text(target, new_text)
        return {
            "ok": True,
            "path": rel_norm,
            "backup_id": bak["backup_id"],
            "bytes": len(new_text.encode("utf-8")),
            "diff": _unified_diff(old_text, new_text, rel_norm)[:4000],
        }

    # 5. game_write (新建或覆写游戏目录文件，如汉化插件、字库配置、补丁脚本等)
    def _diff_game_write(args: dict[str, Any], tctx: HubToolContext) -> str:
        root = _resolve_game_root(args, tctx)
        rel = str(args.get("path") or "").strip()
        target = _resolve_game_target(root, rel, state_dir=state_dir, must_exist=False)
        old_text = target.read_text(encoding="utf-8-sig", errors="replace") if target.is_file() else ""
        new_text = str(args.get("content") or "")
        return _unified_diff(old_text, new_text, rel)

    def _t_game_write(args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        root = _resolve_game_root(args, tctx)
        rel = str(args.get("path") or "").strip()
        overwrite = as_bool(args.get("overwrite"), name="overwrite", default=False)
        target = _resolve_game_target(root, rel, state_dir=state_dir, must_exist=False)
        existed = target.is_file()
        if existed and not overwrite:
            raise ValueError(f"文件已存在：{rel}（如需覆盖请显式传 overwrite=true，或改用 game_patch 局部补丁）")
        new_text = str(args.get("content") or "")
        if len(new_text.encode("utf-8")) > _MAX_WRITE_BYTES:
            raise ValueError("写入内容超过 2 MiB 上限")
        old_text = target.read_text(encoding="utf-8-sig", errors="replace") if existed else ""
        rel_norm = target.resolve().relative_to(root.resolve()).as_posix()
        if as_bool(args.get("syntax_check"), name="syntax_check", default=True):
            syn_err = _syntax_verify(rel_norm, new_text, old_text, target)
            if syn_err:
                return {"ok": False, "error": f"语法校验失败，已拒绝写入：{syn_err}"}
        bak = _backup_game_file(state_dir, root, target, tool="game_write")
        _atomic_write_text(target, new_text)
        return {
            "ok": True,
            "path": rel_norm,
            "created": not existed,
            "overwritten": existed,
            "backup_id": bak["backup_id"],
            "bytes": len(new_text.encode("utf-8")),
        }

    # 6. list_workspace_backups & restore_workspace_backup
    def _t_list_backups(args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        lim = max(1, min(100, as_int(args.get("limit"), name="limit", default=20)))
        rows = list_workspace_backups(state_dir, limit=lim)
        return {"ok": True, "count": len(rows), "backups": rows}

    def _t_restore_backup(args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        bid = str(args.get("backup_id") or "").strip()
        return restore_workspace_backup(state_dir, bid)

    # 7. extractor_read_code & extractor_write_code（针对游戏源码直接读写/定制提取器）
    def _t_extractor_read(args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        eid = check_id(str(args.get("extractor_id") or "").strip(), "提取器 id")
        meta = get_extractor(state_dir, eid)
        edir = Path(meta.path)
        yml_text = (edir / ENTRY_FILE).read_text(encoding="utf-8", errors="replace")
        entry_path = edir / meta.entry
        code_text = entry_path.read_text(encoding="utf-8", errors="replace")
        return {
            "ok": True,
            "meta": meta.as_dict(),
            "extractor_yaml": yml_text[:6000],
            "entry": meta.entry,
            "code": code_text[:20_000],
            "truncated": len(code_text) > 20_000,
        }

    def _diff_extractor_write(args: dict[str, Any], _tctx: HubToolContext) -> str:
        eid = check_id(str(args.get("extractor_id") or "").strip(), "提取器 id")
        code = str(args.get("code") or "")
        edir = _extractor_root(state_dir) / eid
        entry = str(args.get("entry") or "run.py").strip() or "run.py"
        old_code = ""
        if (edir / entry).is_file():
            old_code = (edir / entry).read_text(encoding="utf-8", errors="replace")
        else:
            try:
                cur_meta = get_extractor(state_dir, eid)
                p = Path(cur_meta.path) / cur_meta.entry
                if p.is_file():
                    old_code = p.read_text(encoding="utf-8", errors="replace")
            except ExtractionError:
                pass
        return _unified_diff(old_code, code, f"extractors/{eid}/{entry}")

    def _t_extractor_write(args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        eid = check_id(str(args.get("extractor_id") or "").strip(), "提取器 id")
        code = str(args.get("code") or "")
        if not code.strip():
            raise ValueError("提取器脚本 code 不能为空")
        entry = str(args.get("entry") or "run.py").strip()
        if "/" in entry or "\\" in entry or ".." in entry or not entry.endswith(".py"):
            raise ValueError("entry 必须是单级 .py 文件名（如 run.py）")
        # 落盘前硬过 Python 语法编译检查
        try:
            compile(code, f"<extractor:{eid}/{entry}>", "exec")
        except SyntaxError as exc:
            return {"ok": False, "error": f"提取器 Python 语法错误（第 {exc.lineno} 行）：{exc.msg}"}

        edir = _extractor_root(state_dir) / eid
        edir.mkdir(parents=True, exist_ok=True)
        yml_path = edir / ENTRY_FILE
        script_path = edir / entry

        # 若已存在则把旧版归档到 .backup/
        backup_tag = ""
        if script_path.is_file():
            backup_tag = time.strftime("%Y%m%d-%H%M%S")
            bdir = edir / ".backup" / backup_tag
            bdir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(script_path, bdir / entry)
            if yml_path.is_file():
                shutil.copy2(yml_path, bdir / ENTRY_FILE)

        # 合并或新建 extractor.yaml
        meta_data: dict[str, Any] = {}
        if yml_path.is_file():
            try:
                loaded = yaml.safe_load(yml_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta_data = loaded
            except yaml.YAMLError:
                meta_data = {}
        meta_data["id"] = eid
        meta_data["entry"] = entry
        meta_data["name"] = str(args.get("name") or meta_data.get("name") or eid)
        meta_data["engine"] = str(args.get("engine") or meta_data.get("engine") or "custom")
        meta_data["desc"] = str(args.get("desc") or meta_data.get("desc") or "由 Agent 中台针对游戏源码定制")
        meta_data["version"] = str(args.get("version") or meta_data.get("version") or "1.0.0")
        meta_data.pop("builtin", None)
        if isinstance(args.get("args_schema"), list):
            meta_data["args"] = args["args_schema"]

        _atomic_write_text(script_path, code)
        _atomic_write_text(yml_path, yaml.safe_dump(meta_data, allow_unicode=True, sort_keys=False))
        (edir / ".agent").write_text("hub\n", encoding="utf-8")

        return {
            "ok": True,
            "extractor_id": eid,
            "path": str(edir),
            "entry": entry,
            "backup": backup_tag or None,
            "note": "自定义提取器已写入并覆盖同 id 内置提取器（如有）。可接着调用 run_software_tool(tool='extract') 试跑验证。",
        }

    # 注册 9 个工作区与提取器工具
    hub_tools.register(HubToolSpec(
        name="game_tree",
        description="浏览已绑定游戏目录（或指定 game_dir）的文件树结构，帮助了解游戏引擎与资源布局。",
        parameters={
            "type": "object",
            "properties": {
                "game_dir": {"type": "string", "description": "可选：游戏根目录绝对路径（省略则用当前会话绑定目录）"},
                "subdir": {"type": "string", "description": "可选：只看某个相对子目录（如 www/data）"},
                "max_depth": {"type": "integer", "description": "最大深度（1~6，默认 3）"},
                "limit": {"type": "integer", "description": "最多返回条目数（10~500，默认 200）"},
            },
        },
        risk_fn=lambda _a, _c: ("L0", "浏览游戏目录结构"),
        handler=_t_game_tree,
        subagent_allowed=True,
        category="workspace",
    ))
    hub_tools.register(HubToolSpec(
        name="game_read",
        description="按行号切片读取游戏目录内的源码、脚本或数据文件（自动脱敏并拦截敏感文件）。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对于游戏根目录的文件路径"},
                "game_dir": {"type": "string", "description": "可选：游戏根目录绝对路径"},
                "start_line": {"type": "integer", "description": "起始行号（从 1 开始，默认 1）"},
                "max_lines": {"type": "integer", "description": "读取行数（1~300，默认 120）"},
            },
            "required": ["path"],
        },
        risk_fn=lambda a, _c: ("L0", f"读取游戏文件：{a.get('path', '')}"),
        handler=_t_game_read,
        subagent_allowed=True,
        category="workspace",
    ))
    hub_tools.register(HubToolSpec(
        name="local_read_file",
        description="按绝对路径只读切片读取游戏目录之外的本机说明文档/README/脚本/日志（自动脱敏并硬拒 settings.json/.env/密钥/数据库）。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "本机文件绝对路径（如 C:\\Projects\\...\\README.md）"},
                "start_line": {"type": "integer", "description": "起始行号（从 1 开始，默认 1）"},
                "max_lines": {"type": "integer", "description": "读取行数（1~300，默认 150）"},
            },
            "required": ["path"],
        },
        risk_fn=lambda a, _c: ("L0", f"只读本机文档：{a.get('path', '')}"),
        handler=_t_local_read_file,
        subagent_allowed=True,
        category="workspace",
    ))
    hub_tools.register(HubToolSpec(
        name="game_search",
        description="在游戏目录内按文本或正则搜索源码、脚本与数据文件。",
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索关键字或正则表达式"},
                "game_dir": {"type": "string", "description": "可选：游戏根目录绝对路径"},
                "ext": {"type": "string", "description": "可选：仅搜索指定后缀（如 .js / .json / .lua / .py）"},
                "regex": {"type": "boolean", "description": "是否按正则匹配，默认 false"},
                "case_sensitive": {"type": "boolean", "description": "是否区分大小写，默认 false"},
                "limit": {"type": "integer", "description": "最多返回命中数（1~60，默认 25）"},
            },
            "required": ["query"],
        },
        risk_fn=lambda a, _c: ("L0", f"搜索游戏源码：{a.get('query', '')}"),
        handler=_t_game_search,
        subagent_allowed=True,
        category="workspace",
    ))
    hub_tools.register(HubToolSpec(
        name="game_patch",
        description="对游戏目录中的已有文本/代码/配置文件做精准局部替换（审批卡展示 Unified Diff，写前自动快照备份至 .ptz-state/agent_backups/ 并过语法校验）。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对于游戏根目录的文件路径"},
                "edits": {
                    "type": "array",
                    "description": "替换项列表，每项含 old_text / new_text / 可选 replace_all",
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
                "game_dir": {"type": "string", "description": "可选：游戏根目录绝对路径"},
                "syntax_check": {"type": "boolean", "description": "落盘前是否做语法校验（JSON/Py/JS/Lua，默认 true）"},
            },
            "required": ["path", "edits"],
        },
        risk_fn=lambda a, _c: ("L2", f"局部修改游戏文件：{a.get('path', '')}（写前自动备份）"),
        diff_fn=_diff_game_patch,
        handler=_t_game_patch,
        subagent_allowed=False,
        category="workspace",
    ))
    hub_tools.register(HubToolSpec(
        name="game_write",
        description="在游戏目录内新建（或经 overwrite=true 覆写）汉化辅助文件，例如字体配置、换行插件、加载钩子或本地化补丁（审批卡展示 Diff，写前自动快照备份）。",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "相对于游戏根目录的文件路径"},
                "content": {"type": "string", "description": "完整 UTF-8 文本内容"},
                "overwrite": {"type": "boolean", "description": "文件已存在时是否覆盖（默认 false）"},
                "game_dir": {"type": "string", "description": "可选：游戏根目录绝对路径"},
                "syntax_check": {"type": "boolean", "description": "落盘前是否做语法校验（默认 true）"},
            },
            "required": ["path", "content"],
        },
        risk_fn=lambda a, _c: (
            "L2",
            f"{'覆写' if as_bool(a.get('overwrite'), name='overwrite', default=False) else '新建'}游戏文件：{a.get('path', '')}（写前自动备份）",
        ),
        diff_fn=_diff_game_write,
        handler=_t_game_write,
        subagent_allowed=False,
        category="workspace",
    ))
    hub_tools.register(HubToolSpec(
        name="list_workspace_backups",
        description="列出 Agent 对游戏目录写入前自动保存的快照备份清单，便于按 backup_id 随时还原。",
        parameters={
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "最多返回条数，默认 20"}},
        },
        risk_fn=lambda _a, _c: ("L0", "查看工作区写入备份清单"),
        handler=_t_list_backups,
        subagent_allowed=True,
        category="workspace",
    ))
    hub_tools.register(HubToolSpec(
        name="restore_workspace_backup",
        description="按 backup_id 一键还原 Agent 之前修改或新建的游戏目录文件。",
        parameters={
            "type": "object",
            "properties": {"backup_id": {"type": "string", "description": "备份 ID"}},
            "required": ["backup_id"],
        },
        risk_fn=lambda a, _c: ("L2", f"还原游戏工作区备份：{a.get('backup_id', '')}"),
        handler=_t_restore_backup,
        subagent_allowed=False,
        category="workspace",
    ))
    hub_tools.register(HubToolSpec(
        name="extractor_read_code",
        description="读取指定提取器（内置/导入/Agent 生成）的 extractor.yaml 与入口脚本源码，便于针对游戏结构精准改造。",
        parameters={
            "type": "object",
            "properties": {"extractor_id": {"type": "string", "description": "提取器 ID（如 rpgmaker-mv / generic-json / 自定义 id）"}},
            "required": ["extractor_id"],
        },
        risk_fn=lambda a, _c: ("L0", f"读取提取器源码：{a.get('extractor_id', '')}"),
        handler=_t_extractor_read,
        subagent_allowed=True,
        category="extraction",
    ))
    hub_tools.register(HubToolSpec(
        name="extractor_write_code",
        description="新建或直接改写本地自定义提取器脚本（落盘到 .ptz-state/extractors/<id>/，同 id 可覆盖内置提取器；写前强制过 Python 语法预检并归档旧版到 .backup/）。",
        parameters={
            "type": "object",
            "properties": {
                "extractor_id": {"type": "string", "description": "提取器 ID（字母/数字/-/_）"},
                "code": {"type": "string", "description": "完整的入口 Python 脚本源码"},
                "name": {"type": "string", "description": "显示名称"},
                "engine": {"type": "string", "description": "目标引擎标识"},
                "desc": {"type": "string", "description": "简短说明"},
                "entry": {"type": "string", "description": "入口脚本名，默认 run.py"},
            },
            "required": ["extractor_id", "code"],
        },
        risk_fn=lambda a, _c: ("L2", f"写入/改写本地提取器脚本：{a.get('extractor_id', '')}"),
        diff_fn=_diff_extractor_write,
        handler=_t_extractor_write,
        subagent_allowed=False,
        category="extraction",
    ))
