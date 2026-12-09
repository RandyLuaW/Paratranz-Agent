"""通用 JSON 词条提取器（融合声明式规则过滤、同级上下文与 RFC 6901 JSON Pointer）。

兼容两种工作方式（同一套实现，不拆两份）：
1. 简单模式（默认）：沿用 `glob` / `paths`（fnmatch）/ `skip_keys` / `min_len` / `max_len`，
   向后兼容所有既有配置；遇到键名含 `.` / `[` / `]` / `/` 或与行号撞名时自动升级为
   RFC 6901 JSON Pointer，确保 100% 可被 `writeback` 手术式写回。
2. 规则模式：传入 `--opt rules=path/to/rules.json` 或 `--opt include_patterns=...` /
   `exclude_patterns=...` / `exclude_values=...`，启用声明式路径白/黑名单与值正则门禁，
   并把同级辅助字段（speaker/type/id/action 等）自动拼进 `context`。
"""
from __future__ import annotations

import argparse
import fnmatch
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any


def _load_stdlib_helper(rel_parts: tuple[str, ...], mod_name: str, fallback_pkg: str):
    """直接加载包内纯标准库模块，避免拉起 FastAPI/Pydantic 拖慢子进程冷启动。"""
    pkg_root = Path(__file__).resolve().parents[2]
    target = pkg_root.joinpath(*rel_parts)
    if target.is_file():
        spec = importlib.util.spec_from_file_location(mod_name, str(target))
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            return mod
    return importlib.import_module(fallback_pkg)


_LOCATOR = _load_stdlib_helper(
    ("writeback", "locator.py"), "_ptz_ext_locator", "paratranz_agent.writeback.locator"
)
_RULES = _load_stdlib_helper(
    ("server", "extraction", "json_rules.py"),
    "_ptz_ext_json_rules",
    "paratranz_agent.server.extraction.json_rules",
)

DEFAULT_SKIP_KEYS: frozenset[str] = _RULES.DEFAULT_SKIP_KEYS
RuleEngine = _RULES.RuleEngine
build_sibling_context = _RULES.build_sibling_context
iter_string_leaves = _RULES.iter_string_leaves
normalize_pattern = _RULES.normalize_pattern
format_json_locator = _LOCATOR.format_json_locator
steps_to_locator = _LOCATOR.steps_to_locator


def parse_args() -> dict[str, Any]:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--opt", action="append", default=[])
    ns = ap.parse_args()
    opts: dict[str, str] = {}
    for raw in ns.opt:
        if "=" in raw:
            k, v = raw.split("=", 1)
            opts[k.strip()] = v.strip()
    return {"input": ns.input, "output": ns.output, "opts": opts}


def _split_csv(raw: str) -> list[str]:
    return [x.strip() for x in raw.split(",") if x.strip()]


def _legacy_match_path(dot_path: str, patterns: list[str]) -> bool:
    if not patterns:
        return True
    tail = dot_path.rsplit(".", 1)[-1]
    for p in patterns:
        if fnmatch.fnmatch(dot_path, p) or fnmatch.fnmatch(tail, p):
            return True
    return False


def _load_rules_file(path_str: str) -> dict[str, Any]:
    p = Path(path_str).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"规则文件不存在：{p}")
    data = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(f"规则文件顶层必须是 JSON 对象：{p}")
    return data


def _build_engine(opts: dict[str, str]) -> tuple[RuleEngine, list[str], bool]:
    """根据参数构建统一规则引擎，返回 `(engine, legacy_paths, prefer_pointer)`。"""
    rules_path = (opts.get("rules") or "").strip()
    rules_data: dict[str, Any] = {}
    has_rules_file = bool(rules_path)
    if has_rules_file:
        rules_data = _load_rules_file(rules_path)

    # file_globs：命令行 glob 显式给出时优先；否则用规则文件的 file_globs
    raw_glob = (opts.get("glob") or "").strip()
    if raw_glob:
        rules_data["file_globs"] = _split_csv(raw_glob)
    elif not rules_data.get("file_globs"):
        rules_data["file_globs"] = ["**/*.json"]

    if opts.get("exclude_files"):
        existing_exc = list(rules_data.get("exclude_files") or [])
        rules_data["exclude_files"] = existing_exc + _split_csv(opts["exclude_files"])

    if opts.get("include_patterns"):
        existing_inc = list(rules_data.get("include_patterns") or [])
        rules_data["include_patterns"] = existing_inc + _split_csv(opts["include_patterns"])

    if opts.get("exclude_patterns"):
        existing_exp = list(rules_data.get("exclude_patterns") or [])
        rules_data["exclude_patterns"] = existing_exp + _split_csv(opts["exclude_patterns"])

    extra_skip = _split_csv(opts.get("skip_keys") or "")
    if has_rules_file:
        # 规则文件显式掌控 exclude_key_names；skip_keys 叠加到黑名单键
        existing_keys = list(rules_data.get("exclude_key_names") or [])
        rules_data["exclude_key_names"] = existing_keys + extra_skip
    else:
        # 传统模式保持「跳过整棵子树」（note/meta 等祖先键及其下所有叶子）
        rules_data["exclude_ancestor_keys"] = sorted(DEFAULT_SKIP_KEYS | set(extra_skip))

    if opts.get("exclude_values"):
        existing_vrx = list(rules_data.get("exclude_value_regexes") or [])
        extra_vrx = [x.strip() for x in opts["exclude_values"].split("||") if x.strip()]
        rules_data["exclude_value_regexes"] = existing_vrx + extra_vrx

    raw_ctx = opts.get("context_keys")
    if raw_ctx is not None:
        if raw_ctx.strip().lower() in ("none", "off", "0", "-"):
            rules_data["context_sibling_keys"] = []
        elif raw_ctx.strip():
            rules_data["context_sibling_keys"] = _split_csv(raw_ctx)

    engine = RuleEngine(rules_data)

    # 只有在未提供结构化 include_patterns 且未提供规则文件时，才沿用传统 fnmatch `paths`
    use_structured = bool(engine.include_patterns) or has_rules_file
    legacy_paths = [] if use_structured else _split_csv(opts.get("paths") or "")

    key_format = (opts.get("key_format") or "auto").strip().lower()
    if key_format not in ("auto", "pointer"):
        raise ValueError(f"不支持的 key_format：{key_format}（仅支持 auto 或 pointer）")
    prefer_pointer = key_format == "pointer" or (has_rules_file and "key_format" not in opts)
    return engine, legacy_paths, prefer_pointer


def main() -> int:
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    a = parse_args()
    root = Path(a["input"]).resolve()
    out_path = Path(a["output"])
    opts = a["opts"]

    try:
        engine, legacy_paths, prefer_pointer = _build_engine(opts)
        min_len = int(opts.get("min_len") or 2)
        max_len = int(opts.get("max_len") or 5000)
        if min_len < 0 or max_len < min_len:
            raise ValueError(f"长度区间无效：min_len={min_len}, max_len={max_len}")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"规则配置无效：{exc}", file=sys.stderr)
        return 2

    encoding = (opts.get("encoding") or "utf-8-sig").strip() or "utf-8-sig"
    if encoding.lower() == "utf-8":
        encoding = "utf-8-sig"

    # 若规则指定了非 .json 扩展名（如 .jsonc / .arb / .mcmeta），扫描全文件由 RuleEngine 过滤
    raw_globs = [g.pattern for g in engine.file_globs]
    json_only = all(p.lower().endswith(r"\.json$") for p in raw_globs)
    candidates = sorted(root.rglob("*.json" if json_only else "*"))

    files = 0
    blocked_rule = 0
    entries: list[dict[str, str]] = []

    for p in candidates:
        if not p.is_file():
            continue
        if any(
            part in (".git", "node_modules", "__pycache__", ".venv", ".idea")
            for part in p.relative_to(root).parts
        ):
            continue
        rel = str(p.relative_to(root)).replace(os.sep, "/")
        if not engine.matches_file(rel):
            continue
        try:
            data = json.loads(p.read_text(encoding=encoding, errors="replace"))
        except (json.JSONDecodeError, OSError, LookupError) as exc:
            print(f"[skip] {rel}: {exc}", file=sys.stderr)
            continue
        files += 1

        for parts, val, parent in iter_string_leaves(data):
            if not parts:
                continue
            s = val.strip()
            if not (min_len <= len(s) <= max_len):
                continue
            if not any(ch.isalpha() for ch in s):
                continue
            ok, _reason = engine.should_extract(parts, s)
            if not ok:
                blocked_rule += 1
                continue
            if legacy_paths:
                dot_path = steps_to_locator(parts)
                if not _legacy_match_path(dot_path, legacy_paths):
                    continue
            locator = format_json_locator(parts, prefer_pointer=prefer_pointer)
            norm = normalize_pattern(parts)
            ctx = (
                build_sibling_context(
                    rel,
                    parent,
                    engine.context_sibling_keys,
                    norm,
                    self_key=parts[-1] if isinstance(parts[-1], str) else "",
                )
                if engine.context_sibling_keys
                else rel
            )
            entries.append({
                "key": f"{rel}::{locator}",
                "original": s,
                "context": ctx,
            })

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")

    print(
        f"扫描 {files} 个文件，提取 {len(entries)} 条（规则过滤 {blocked_rule} 条）",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
