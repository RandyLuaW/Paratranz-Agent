"""定位符解析：把 key 里的 `<locator>` 归一成「结构化路径」。

三个内置提取器产出的定位符分两族：

**JSON 路径族**（走 `json_path` 写回器）
    data/Actors.json::[12].name            → steps=(12, 'name')
    data/x.json::a.b[0].c                  → steps=('a', 'b', 0, 'c')
    data/System.json::gameTitle            → steps=('gameTitle',)
    data/System.json::terms.basic[0]       → steps=('terms', 'basic', 0)
    data/ui.json::/scenes/0/btn~1label     → pointer=('scenes', '0', 'btn/label')  # RFC 6901

RFC 6901 JSON Pointer（以 `/` 开头）天然免疫键名含 `.`、`[`、`]`、`/`、`~`、空格或
与行号撞名（如 `"L123"`），与传统点号路径完全正交，共享同一套手术式 `json_path` 写回器。

其中 rpgmaker-mv 用了五个**紧凑标签**，必须先展开成真实路径才能定位：

    ev<e>p<p>[<i>]  → ('events', e, 'pages', p, 'list', i, 'parameters', 0)
    ce[<i>]         → ('list', i, 'parameters', 0)            # 单对象 CommonEvent
    ce<e>[<i>]      → (e, 'list', i, 'parameters', 0)         # 数组 CommonEvents.json
    tp<p>[<i>]      → ('pages', p, 'list', i, 'parameters', 0)# 单对象 Troop
    tp<e>p<p>[<i>]  → (e, 'pages', p, 'list', i, 'parameters', 0) # 数组 Troops.json

**行号族**（走 `line` 写回器）
    locale/zh.txt::L123      → 行 123 的第一个命中
    locale/zh.txt::L123#2    → 行 123 的第 3 个命中（0 基）

解析失败一律抛 `LocatorError`，由 pipeline 记进 `missing`/`unsupported`，绝不猜测写入位置。
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

# 行号族：L<行> 或 L<行>#<序号>。#0 不会出现（0 基无后缀），但写出来也接受。
_LINE_RE = re.compile(r"^L(\d+)(?:#(\d+))?$")

# rpgmaker-mv 的紧凑标签（同时兼容单对象形态与真实的数组顶层形态）
_EV_PAGE_RE = re.compile(r"^ev(\d+)p(\d+)\[(\d+)\]$")
_CE_RE = re.compile(r"^ce\[(\d+)\]$")
_CE_ARR_RE = re.compile(r"^ce(\d+)\[(\d+)\]$")
_TP_RE = re.compile(r"^tp(\d+)\[(\d+)\]$")
_TP_ARR_RE = re.compile(r"^tp(\d+)p(\d+)\[(\d+)\]$")

# JSON 路径片段：`.key` 或 `[idx]`；key 允许除 `.` `[` `]` 外的字符
_JSON_TOKEN_RE = re.compile(r"\.([^.\[\]]+)|\[(\d+)\]")

# RFC 6901 非法转义检查：~ 后只允许跟 0 或 1
_BAD_PTR_ESCAPE_RE = re.compile(r"~(?![01])")


class LocatorError(ValueError):
    """定位符无法解析。"""


@dataclass(frozen=True)
class ParsedLocator:
    family: str                       # "json" | "line"
    steps: tuple[Any, ...] = ()       # json 族传统路径（str 键 / int 索引）
    pointer: tuple[str, ...] = ()     # json 族 RFC 6901 JSON Pointer 分段（已解码）
    line: int = 0                     # line 族：1-based 行号
    index: int = 0                    # line 族：该行内第几个命中（0 基）


def escape_json_pointer(token: str) -> str:
    """RFC 6901 单段转义：`~` → `~0`，`/` → `~1`。"""
    return token.replace("~", "~0").replace("/", "~1")


def unescape_json_pointer(token: str) -> str:
    """RFC 6901 单段反转义；遇到非 `~0`/`~1` 的非法转义抛 `LocatorError`。"""
    if _BAD_PTR_ESCAPE_RE.search(token):
        raise LocatorError(f"JSON Pointer 含非法转义序列：{token!r}")
    return token.replace("~1", "/").replace("~0", "~")


def encode_json_pointer(steps: Sequence[str | int]) -> str:
    """路径步序列 → RFC 6901 JSON Pointer（如 `('a', 0, 'b/c')` → `'/a/0/b~1c'`）。"""
    if not steps:
        return ""
    return "/" + "/".join(escape_json_pointer(str(p)) for p in steps)


def parse_json_pointer(locator: str) -> tuple[str, ...]:
    """RFC 6901 JSON Pointer → 解码后的分段元组。"""
    if not locator or not locator.startswith("/"):
        raise LocatorError(f"JSON Pointer 必须以 '/' 开头：{locator!r}")
    return tuple(unescape_json_pointer(seg) for seg in locator[1:].split("/"))


def parse_locator(locator: str) -> ParsedLocator:
    """把定位符解析成 `ParsedLocator`；两边都不认就抛 `LocatorError`。"""
    raw = locator or ""
    if raw.startswith("/"):
        return ParsedLocator(family="json", pointer=parse_json_pointer(raw))
    loc = raw.strip()
    if not loc:
        raise LocatorError("定位符为空")

    if loc.startswith("/"):
        return ParsedLocator(family="json", pointer=parse_json_pointer(loc))

    m = _LINE_RE.match(loc)
    if m:
        line = int(m.group(1))
        if line < 1:
            raise LocatorError(f"行号必须从 1 开始：{loc}")
        return ParsedLocator(family="line", line=line, index=int(m.group(2) or 0))

    return ParsedLocator(family="json", steps=parse_json_path(loc))


def parse_json_path(locator: str) -> tuple[Any, ...]:
    """JSON 路径定位符 → 路径步元组。认不出来就抛 `LocatorError`。"""
    loc = (locator or "").strip()
    if not loc:
        raise LocatorError("JSON 路径为空")

    m = _EV_PAGE_RE.match(loc)
    if m:
        e, p, i = (int(x) for x in m.groups())
        return ("events", e, "pages", p, "list", i, "parameters", 0)
    m = _CE_RE.match(loc)
    if m:
        return ("list", int(m.group(1)), "parameters", 0)
    m = _CE_ARR_RE.match(loc)
    if m:
        e, i = (int(x) for x in m.groups())
        return (e, "list", i, "parameters", 0)
    m = _TP_RE.match(loc)
    if m:
        p, i = (int(x) for x in m.groups())
        return ("pages", p, "list", i, "parameters", 0)
    m = _TP_ARR_RE.match(loc)
    if m:
        e, p, i = (int(x) for x in m.groups())
        return (e, "pages", p, "list", i, "parameters", 0)

    steps: list[Any] = []
    # 头部可以省略（数组根定位符 `[12].name`），也可以是裸键（`gameTitle`）
    head = re.match(r"^[^.\[\]]+", loc)
    pos = 0
    if head:
        steps.append(head.group(0))
        pos = head.end()
    elif not loc.startswith("["):
        raise LocatorError(f"JSON 路径必须以键或 [索引] 开头：{loc}")
    while pos < len(loc):
        m = _JSON_TOKEN_RE.match(loc, pos)
        if not m:
            raise LocatorError(f"JSON 路径在位置 {pos} 无法解析（{loc[pos:pos + 12]!r}）：{loc}")
        if m.group(1) is not None:
            steps.append(m.group(1))
        else:
            steps.append(int(m.group(2)))
        pos = m.end()
    if not steps:
        raise LocatorError(f"JSON 路径为空：{loc}")
    return tuple(steps)


def steps_to_locator(steps: tuple[Any, ...]) -> str:
    """路径步元组 → 可读定位符（报告与调试用）。"""
    out = ""
    for s in steps:
        out += f"[{s}]" if isinstance(s, int) else (f".{s}" if out else str(s))
    return out


def format_json_locator(steps: Sequence[str | int], *, prefer_pointer: bool = False) -> str:
    """把 JSON 路径步格式化为保证可无损回写往返的定位符。

    - `prefer_pointer=True`：一律输出 RFC 6901 JSON Pointer（`/a/0/b`）。
    - `prefer_pointer=False`（默认 auto）：常规路径保持传统点号形态（兼容既有项目），
      一旦键名含 `.`/`[`/`]`/`/`、首尾空白、空键名，或与行号/RPGM 紧凑标签撞名
      （如顶层键叫 `"L123"`），自动升级为 RFC 6901 JSON Pointer，确保 100% 可回写。
    """
    if not steps:
        raise LocatorError("JSON 路径为空")
    if prefer_pointer:
        return encode_json_pointer(steps)
    for s in steps:
        if isinstance(s, str):
            if not s or s != s.strip() or any(ch in s for ch in ".[]/\r\n"):
                return encode_json_pointer(steps)
    dot = steps_to_locator(tuple(steps))
    try:
        parsed = parse_locator(dot)
    except LocatorError:
        return encode_json_pointer(steps)
    if parsed.family == "json" and not parsed.pointer and parsed.steps == tuple(steps):
        return dot
    return encode_json_pointer(steps)
