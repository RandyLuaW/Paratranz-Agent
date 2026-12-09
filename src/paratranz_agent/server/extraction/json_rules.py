"""JSON 路径模式、声明式规则过滤与同级上下文拼装（纯标准库，唯一实现）。

提炼自 `game-localization-scripts` 的 `json_kv_pipeline.py`，并与 `paratranz-agent`
的定位符契约打通：
- 目录画像（`analyze.inspect_json_dir`）用这里的路径归一化与叶子遍历；
- 内置 `generic-json` 提取器用这里的 `RuleEngine` 与同级上下文拼装；
- RFC 6901 JSON Pointer 编解码统一复用 `writeback.locator`，不在本模块抄第二份。
"""
from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

# 与旧版 generic-json 兼容的默认跳过键
DEFAULT_SKIP_KEYS: frozenset[str] = frozenset({
    "id", "type", "iconIndex", "animationId", "battlerName", "faceName",
    "characterName", "characterIndex", "note", "meta", "uuid", "version",
})

# 目录探测（inspect）用来标出「疑似控制键」的启发式键名表（仅作提示，不强行拦截）
CONTROL_KEY_HINTS: frozenset[str] = DEFAULT_SKIP_KEYS | frozenset({
    "key", "action", "next", "nextnode", "next_node", "target", "jump",
    "jumptarget", "jump_target", "condition", "script", "sprite", "image",
    "img", "icon", "audio", "bgm", "bgs", "se", "me", "sfx", "sound",
    "font", "color", "colour", "style", "cssclass", "css_class", "class",
    "classname", "href", "url", "uri", "src", "path", "file", "filename",
    "asset", "prefab", "shader", "tag", "flag", "flags", "switch", "var",
    "variable", "trigger", "event", "callback", "handler", "route", "slug",
})

# 默认同级上下文键（提取时把同一对象的角色/类型/动作拼进 context，帮助译者分辨语境）
DEFAULT_CONTEXT_SIBLING_KEYS: tuple[str, ...] = (
    "speaker", "character", "name", "type", "id", "action",
)

# 常见的非译值模式（供 inspect 启发式标注，也可供规则文件参考）
_ASSET_PATH_RE = re.compile(
    r"^[\w./\\-]+\.(?:png|jpg|jpeg|webp|gif|bmp|svg|ogg|mp3|wav|m4a|mp4|webm|"
    r"json|js|ts|lua|py|css|html|ttf|otf|woff2?)$",
    re.IGNORECASE,
)
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{3,8}$")
_URL_RE = re.compile(r"^(?:https?|mailto|file)://\S+$", re.IGNORECASE)
# 至少含一个下划线的内部 snake_case 标识符（绝不匹配 "ok"/"yes"/"save" 等单词按钮）
_SNAKE_ID_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def split_pattern(pattern: str) -> list[str]:
    """按未转义的 `.` 拆分路径模式，支持 `\\.` 转义键名里的真实点号。"""
    tokens: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern) and pattern[i + 1] in (".", "\\"):
            buf.append(pattern[i + 1])
            i += 2
            continue
        if ch == ".":
            tokens.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    tokens.append("".join(buf))
    return tokens


def normalize_pattern(parts: tuple[str | int, ...]) -> str:
    """把具体 JSON 路径归一成通配模式。

    例：`('scenes', 0, 'choices', 1, 'label')` → `'scenes.[*].choices.[*].label'`。
    键名本身的 `.` 与 `\\` 会做转义，避免与路径分隔符混淆。
    """
    segs = [
        "[*]" if isinstance(p, int) else str(p).replace("\\", "\\\\").replace(".", "\\.")
        for p in parts
    ]
    return ".".join(segs)


def compile_pattern(pattern: str | Sequence[str]) -> list[str]:
    """把 `'scenes.[*].choices.[*].label'` 或分段序列编译为分段 token 列表。"""
    if isinstance(pattern, str):
        return split_pattern(pattern)
    return [str(x) for x in pattern]


def match_pattern(parts: tuple[str | int, ...], pat_tokens: Sequence[str]) -> bool:
    """按路径分段逐级匹配：支持 `*`/`[*]`（单段）与 `**`（零或多段）。

    天然免疫键名含 `.` 或 `/`；`[*]` 同时兼容列表下标与任意单段，与原技能契约一致。
    """
    n, m = len(parts), len(pat_tokens)
    dp = [[False] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = True
    for j in range(1, m + 1):
        if pat_tokens[j - 1] == "**":
            dp[0][j] = dp[0][j - 1]
    for i in range(1, n + 1):
        seg = parts[i - 1]
        for j in range(1, m + 1):
            tok = pat_tokens[j - 1]
            if tok == "**":
                dp[i][j] = dp[i][j - 1] or dp[i - 1][j]
            elif tok in ("*", "[*]"):
                dp[i][j] = dp[i - 1][j - 1]
            elif "*" in tok or "?" in tok:
                dp[i][j] = dp[i - 1][j - 1] and fnmatch.fnmatchcase(str(seg), tok)
            else:
                dp[i][j] = dp[i - 1][j - 1] and (str(seg) == tok)
    return dp[n][m]


def glob_to_regex(glob_pat: str, *, ignore_case: bool = os.name == "nt") -> re.Pattern[str]:
    """支持标准 `**/` 零或多层目录匹配的 POSIX 路径匹配。"""
    pat = glob_pat.replace("\\", "/").lstrip("./")
    parts = [p for p in pat.split("/") if p != ""]
    out: list[str] = ["^"]
    for i, seg in enumerate(parts):
        if seg == "**":
            if i == 0 and len(parts) == 1:
                out.append(".*")
            elif i == 0:
                out.append("(?:.+/)?")
            elif i == len(parts) - 1:
                out.append("/.*")
            else:
                out.append("(?:/.+)?/")
        else:
            if i > 0 and parts[i - 1] != "**":
                out.append("/")
            seg_rx = re.escape(seg).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
            out.append(seg_rx)
    out.append("$")
    flags = re.IGNORECASE if ignore_case else 0
    return re.compile("".join(out), flags)


def iter_string_leaves(
    node: Any,
    parts: tuple[str | int, ...] = (),
    parent: dict[str, Any] | None = None,
) -> Iterator[tuple[tuple[str | int, ...], str, dict[str, Any] | None]]:
    """递归遍历 JSON，产出 `(路径步元组, 字符串值, 直接父对象字典或 None)`。"""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from iter_string_leaves(v, parts + (str(k),), node)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from iter_string_leaves(v, parts + (i,), None)
    elif isinstance(node, str):
        yield parts, node, parent


def is_likely_control_value(value: str) -> bool:
    """启发式判断一个字符串值是否更像内部控制值（资源路径/色值/URL/UUID/snake_case ID）。"""
    s = value.strip()
    if not s:
        return True
    if not any(ch.isalpha() for ch in s):
        return True
    return bool(
        _ASSET_PATH_RE.match(s)
        or _HEX_COLOR_RE.match(s)
        or _URL_RE.match(s)
        or _UUID_RE.match(s)
        or _SNAKE_ID_RE.match(s)
    )


def is_likely_control_pattern(pattern: str, samples: Sequence[str]) -> bool:
    """启发式判断一条归一化 JSON 路径模式是否疑似控制字段（仅用于探测报告标注）。"""
    tokens = split_pattern(pattern)
    last_key = next((t for t in reversed(tokens) if t and t != "[*]"), "")
    if last_key.lower() in CONTROL_KEY_HINTS:
        return True
    non_empty = [s for s in samples if s.strip()]
    if non_empty and all(is_likely_control_value(s) for s in non_empty):
        return True
    return False


def build_sibling_context(
    rel: str,
    parent: dict[str, Any] | None,
    sibling_keys: Sequence[str],
    norm_pattern: str,
    *,
    self_key: str = "",
) -> str:
    """把文件路径、路径模式与同级辅助字段（如 speaker/type/id/action）拼成译者上下文。"""
    parts = [rel]
    if norm_pattern:
        parts.append(norm_pattern)
    if isinstance(parent, dict) and sibling_keys:
        hints: list[str] = []
        for sk in sibling_keys:
            if sk == self_key or sk not in parent:
                continue
            val = parent[sk]
            if isinstance(val, (str, int, float, bool)) and val != "":
                text = " ".join(str(val).split())
                if len(text) > 60:
                    text = text[:60] + "…"
                hints.append(f"{sk}={text}")
        if hints:
            parts.append(", ".join(hints))
    return " | ".join(parts)


def _as_list(raw: dict[str, Any], field: str, default: Sequence[Any] = ()) -> list[Any]:
    """拒绝把裸字符串当列表逐字符展开（与 routing.fallback 同类坑）。"""
    val = raw.get(field)
    if val is None:
        return list(default)
    if isinstance(val, (str, bytes)) or not isinstance(val, Sequence):
        raise ValueError(f"规则字段 {field} 必须是数组，不能是 {type(val).__name__}")
    return list(val)


class RuleEngine:
    """声明式 JSON 提取/过滤规则引擎（兼容 `json_rules_sample.json` 全部字段）。"""

    def __init__(self, rules: dict[str, Any] | None = None) -> None:
        raw = rules or {}
        if not isinstance(raw, dict):
            raise ValueError("JSON 规则必须是对象（dict）")
        file_globs = _as_list(raw, "file_globs", ["**/*.json"])
        self.file_globs = [glob_to_regex(str(g)) for g in (file_globs or ["**/*.json"])]
        self.exclude_files = [glob_to_regex(str(g)) for g in _as_list(raw, "exclude_files")]
        self.include_patterns = [compile_pattern(p) for p in _as_list(raw, "include_patterns")]
        self.exclude_patterns = [compile_pattern(p) for p in _as_list(raw, "exclude_patterns")]
        self.exclude_key_names: set[str] = {str(k) for k in _as_list(raw, "exclude_key_names")}
        self.exclude_ancestor_keys: set[str] = {
            str(k) for k in _as_list(raw, "exclude_ancestor_keys")
        }
        self.exclude_value_regexes: list[re.Pattern[str]] = []
        for idx, pat in enumerate(_as_list(raw, "exclude_value_regexes")):
            try:
                self.exclude_value_regexes.append(re.compile(str(pat)))
            except re.error as exc:
                raise ValueError(f"exclude_value_regexes[{idx}] 正则无效（{pat!r}）：{exc}") from exc
        sibs = _as_list(raw, "context_sibling_keys", DEFAULT_CONTEXT_SIBLING_KEYS)
        self.context_sibling_keys: list[str] = [str(k) for k in sibs]
        self.ignore_empty: bool = bool(raw.get("ignore_empty", True))

    def matches_file(self, rel_path: str | Path) -> bool:
        rel_posix = (
            rel_path.as_posix() if isinstance(rel_path, Path) else str(rel_path).replace("\\", "/")
        ).lstrip("./")
        if any(rx.match(rel_posix) for rx in self.exclude_files):
            return False
        return any(rx.match(rel_posix) for rx in self.file_globs)

    def should_extract(self, parts: tuple[str | int, ...], value: str) -> tuple[bool, str]:
        if self.ignore_empty and not value.strip():
            return False, "empty"
        if self.exclude_ancestor_keys:
            for p in parts:
                if isinstance(p, str) and p in self.exclude_ancestor_keys:
                    return False, f"exclude_ancestor:{p}"
        last_key = next((p for p in reversed(parts) if isinstance(p, str)), "")
        if last_key in self.exclude_key_names:
            return False, f"exclude_key:{last_key}"
        if any(match_pattern(parts, pat) for pat in self.exclude_patterns):
            return False, "exclude_pattern"
        if self.include_patterns and not any(
            match_pattern(parts, pat) for pat in self.include_patterns
        ):
            return False, "not_in_include"
        for vrx in self.exclude_value_regexes:
            if vrx.search(value):
                return False, f"exclude_value:{vrx.pattern}"
        return True, "ok"
