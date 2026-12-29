"""确定性 QA：不依赖模型的可判定规则。

这些规则是"自动校对"的地基——模型二审之前，先把机器能判死的错误拦住。
规则集针对游戏文本（RPG Maker MV / Ren'Py / Unity 常见形态）设计，
每条规则返回 Severity + 定位 + 建议，便于回写 stage=2（有疑问）并留评论。
"""
from __future__ import annotations

import re
import threading
from collections import Counter
from dataclasses import dataclass, field
from enum import IntEnum
from functools import lru_cache
from typing import Any


class Severity(IntEnum):
    INFO = 0
    WARN = 1
    ERROR = 2

    @classmethod
    def parse(cls, name: str) -> "Severity":
        return {"info": cls.INFO, "warn": cls.WARN, "error": cls.ERROR}.get(name.lower(), cls.ERROR)


@dataclass
class Issue:
    rule: str
    severity: Severity
    message: str
    hint: str = ""

    def as_dict(self) -> dict:
        return {
            "rule": self.rule,
            "severity": int(self.severity),
            "severity_name": self.severity.name.lower(),
            "message": self.message,
            "hint": self.hint,
        }


@dataclass
class QAReport:
    ok: bool = True
    issues: list[Issue] = field(default_factory=list)
    max_severity: Severity = Severity.INFO

    def add(self, issue: Issue) -> None:
        self.issues.append(issue)
        self.max_severity = max(self.max_severity, issue.severity)

    def finalize(self, block_on: Severity) -> "QAReport":
        # `block_on=INFO` 的语义是「有任何问题就不通过」，而不是「连零问题也不通过」：
        # `max_severity` 在无 issue 时就是 INFO(0)，直接比大小会让**每一条**译文
        # 都被打回（review.block_on=info 时全项目 100% 不通过）。
        if not self.issues:
            self.ok = True
        else:
            self.ok = self.max_severity < block_on
        return self


# ---------------------------------------------------------------- 占位符/控制符
# RPG Maker MV 控制符: \N[1] \V[1] \C[2] \I[3] \FS[20] \PX[10] \. \| \! \{ \} \\ 
RM_TOKENS = re.compile(r"\\[A-Za-z]+\[\d+\]|\\[.|!|{|}|\\<>]|\\\\")
# SugarCube/Twee 链接宏 `<<link [[显示文本|目标]]>>`（及单尖括号变体）：
# 要求：宏名精确小写 `link`、显示文本非空且不含嵌套标记/花括号/方括号/换行、必须含 `|` 目标分隔符。
# 必须排在 `<[^<>"']{1,20}>` 之前，避免中文译文缩短至内层 ≤20 字符时被抢先整段吞成
# `<link [[无视|$passage]]>`，与原文 `[[…|$passage]]` 失配。
_LINK_MACRO_DOUBLE_PAT = r"<<link\s+\[\[[^\[\]<>{}|\n]*\S[^\[\]<>{}|\n]*\|[^\[\]<>{}\n]+\]\]>>"
_LINK_MACRO_SINGLE_PAT = r"(?<!<)<link\s+\[\[[^\[\]<>{}|\n]*\S[^\[\]<>{}|\n]*\|[^\[\]<>{}\n]+\]\]>(?!>)"
_LINK_MACRO_NORM_RE = re.compile(
    r"^(<<?)link\s+\[\[[^\[\]<>{}|\n]*\S[^\[\]<>{}|\n]*\|([^\[\]<>{}\n]+)\]\]>(>?)$"
)
# 通用占位符: {0} {name} %s %d %1$s ${x} {{x}} <<link [[...|...]]>> <b> [tag]
_LEGACY_GENERIC_TOKENS = re.compile(
    # 标签内**不允许引号**：`<b>`、`<color=red>` 要保护，
    # 但 Twee/SugarCube 的 `<link "Back">` 里引号内是可译文本，不能整体当占位符；
    # `\$\{(?!\{)[^}]*\}` 排除 `$` 后紧跟 `{{` 的写法（如 `${{external.cost}}` = 美元符号 + Mustache 变量），
    # 否则从左向右扫描会先命中 `\$\{` 把它截断成畸形的 `${{external.cost}`。
    r"\{\{[^}]+\}\}|\{[^{}]*\}"
    r"|\$\{(?!\{)[^}]*\}|%[\d$]*[sdfioxX%]|%\{\w+\}"
    r"|<[^<>\"']{1,20}>"
    r"|\[\[[^\]]+\]\]"
    r"|\[[^\[\]\n]{1,40}\]"
)
GENERIC_TOKENS = re.compile(
    r"\{\{[^}]+\}\}|\{[^{}]*\}"
    r"|\$\{(?!\{)[^}]*\}|%[\d$]*[sdfioxX%]|%\{\w+\}"
    rf"|{_LINK_MACRO_DOUBLE_PAT}"
    rf"|{_LINK_MACRO_SINGLE_PAT}"
    r"|<[^<>\"']{1,20}>"
    # `[[…]]` 必须排在单层方括号之前：正则按「最左 + 分支先后」匹配，
    # 顺序反了会把 `[[显示文本|Passage]]` 拆成两个单层标签，译文一改动就误报。
    r"|\[\[[^\]]+\]\]"
    # 单层方括号标签（Unity 富文本 / Yarn / Ink 的 `[wave]`、`[/wave]`）：
    # 注释里一直写着要保护 `[tag]`，但正则只写了 `[[…]]`，于是译文丢了标签也不报。
    # 不许跨行：真正的标签不会断行，允许换行只会把正文当成标签吞掉。
    r"|\[[^\[\]\n]{1,40}\]"
)
# SugarCube/Twee 的变量与宏名：可译文本之外必须原样保留。
# 三个坑都在真实项目里踩到了：
# ① 标识符必须按 ASCII 界定 —— Python 的 `\w` 匹配 CJK，`<<He>>_looks很急切`
#    会被整体当成 token `_looks很急切`（228 条误报）；
# ② `_x` 临时变量必须是**独立词** —— 否则 `$worn.handheld.cn_name_cap` 里的
#    `_name_cap` 会被当成多出来的临时变量（117 条误报）；
# ③ 但「独立」只能按 **ASCII** 判定 —— 用 `\w` 会把中文当成前导字符，
#    `你的_hand` 里的 `_hand` 就被判成丢失（这一条是反例，差点写错）。
TWEE_VAR = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*|(?<![A-Za-z0-9_.])_[A-Za-z][A-Za-z0-9_]*")
COLOR_TAGS = re.compile(r"</?[a-zA-Z][^<>]{0,30}>")

# `{...}` / `[[...]]` 这类容器里的**可译文本**要先抹掉再比对骨架：
# TweeScript 的 `{ _textarray.push(`台词`) }` 和 Twee 链接 `[[显示文本|Passage]]`
# 里本来就该翻译，逐字比对会把正确译文判成「占位符丢失 + 多出」。
_TEMPLATE_LIT = re.compile(r"`(?:[^`\\]|\\.)*`")
_DQUOTED = re.compile(r'"[^"]*"')
_SQUOTED = re.compile(r"'[^']*'")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]+")


def _norm_token(tok: str) -> str:
    """把容器 token 里的可译内容抹平，只留下必须原样保留的骨架。"""
    if tok.startswith("{") and tok.endswith("}"):
        t = _TEMPLATE_LIT.sub("`…`", tok)
        t = _DQUOTED.sub('"…"', t)
        t = _SQUOTED.sub("'…'", t)
        return _CJK_RUN.sub("…", t)
    if tok.startswith("<") and tok.endswith(">"):
        m = _LINK_MACRO_NORM_RE.match(tok)
        if m and len(m.group(1)) == (2 if m.group(3) else 1):
            return f"{m.group(1)}link [[…|{m.group(2)}]]>{m.group(3)}"
        return tok
    if tok.startswith("[[") and tok.endswith("]]"):
        inner = tok[2:-2]
        if "|" in inner:  # [[显示文本|Passage]]：只有 Passage 名不可变
            left, right = inner.split("|", 1)
            return f"[[…|{right}]]"
        return tok
    return tok

ASCII_WORD = re.compile(r"[A-Za-z]{2,}")
# 「像自然语言」的判定：至少有两个相邻的小写单词。
# 用来把 `delay += 1500;` / `taker: "pc",` 这类**本来就不该翻译**的代码行
# 与真正漏翻的英文句子区分开（项目实测：229 条 identical 全是代码行）。
PROSE_RUN = re.compile(r"[a-z]{2,}\s+[a-z]{2,}")
CJK = re.compile(r"[\u4e00-\u9fff]")
BAD_PUNCT = [
    (re.compile(r"\.\.\."), "英文省略号 ..."),
    (re.compile(r"(?<=[\u4e00-\u9fff]),"), "中文后接半角逗号"),
    (re.compile(r"(?<=[\u4e00-\u9fff])\."), "中文后接半角句号"),
    (re.compile(r"(?<=[\u4e00-\u9fff])!"), "中文后接半角叹号"),
    (re.compile(r"(?<=[\u4e00-\u9fff])\?"), "中文后接半角问号"),
    (re.compile(r"(?<=[\u4e00-\u9fff]):"), "中文后接半角冒号"),
    (re.compile(r"(?<=[\u4e00-\u9fff]);"), "中文后接半角分号"),
]


def _token_multiset(pattern: re.Pattern[str], text: str, *, norm=None) -> dict[str, int]:
    out: dict[str, int] = {}
    for m in pattern.findall(text):
        key = norm(m) if norm else m
        out[key] = out.get(key, 0) + 1
    return out


# ---------------------------------------------------------------- Layer 1 热插拔定制规则
_CUSTOM_LOCK = threading.RLock()
_CUSTOM_EXTRA_PLACEHOLDERS: list[tuple[str, re.Pattern[str]]] = []
_CUSTOM_IGNORE_TOKENS: set[str] = set()
_CUSTOM_IGNORE_PATTERNS: list[re.Pattern[str]] = []
_CUSTOM_FORBIDDEN: list[tuple[re.Pattern[str], Severity, str, str]] = []


def set_custom_qa_rules(rules: dict[str, Any] | None) -> None:
    """加载或清空 Layer 1 热插拔自定义 QA 规则（由定制层唯一入口调用）。

    支持三类声明式规则：
    - `extra_placeholders`: 额外占位符正则列表（如 `["@\\\\[[^\\\\]]+\\\\]"]`），要求原译文重数一致；
    - `ignore_placeholders`: 免检占位符精确值或 `re:<正则>` 列表（用于排除特定游戏误报）；
    - `forbidden_patterns`: 译文禁用模式列表 `[{pattern, message, severity?, hint?}]`。
    """
    extra: list[tuple[str, re.Pattern[str]]] = []
    ign_exact: set[str] = set()
    ign_re: list[re.Pattern[str]] = []
    forbid: list[tuple[re.Pattern[str], Severity, str, str]] = []

    if isinstance(rules, dict):
        for idx, raw_pat in enumerate(rules.get("extra_placeholders") or [], 1):
            s = str(raw_pat or "").strip()
            if not s:
                continue
            try:
                extra.append((f"custom{idx}", re.compile(s)))
            except re.error:
                continue
        for raw_ign in rules.get("ignore_placeholders") or []:
            s = str(raw_ign or "").strip()
            if not s:
                continue
            if s.startswith("re:"):
                try:
                    ign_re.append(re.compile(s[3:]))
                except re.error:
                    continue
            else:
                ign_exact.add(s)
        for item in rules.get("forbidden_patterns") or []:
            if not isinstance(item, dict):
                continue
            pat_s = str(item.get("pattern") or "").strip()
            if not pat_s:
                continue
            try:
                rx = re.compile(pat_s)
            except re.error:
                continue
            sev = Severity.parse(str(item.get("severity") or "warn"))
            msg = str(item.get("message") or f"译文命中自定义禁用模式: {pat_s}")
            hint = str(item.get("hint") or "来自项目 Layer 1 自定义 QA 规则")
            forbid.append((rx, sev, msg, hint))

    with _CUSTOM_LOCK:
        _CUSTOM_EXTRA_PLACEHOLDERS.clear()
        _CUSTOM_EXTRA_PLACEHOLDERS.extend(extra)
        _CUSTOM_IGNORE_TOKENS.clear()
        _CUSTOM_IGNORE_TOKENS.update(ign_exact)
        _CUSTOM_IGNORE_PATTERNS.clear()
        _CUSTOM_IGNORE_PATTERNS.extend(ign_re)
        _CUSTOM_FORBIDDEN.clear()
        _CUSTOM_FORBIDDEN.extend(forbid)


def _is_ignored_placeholder(tok: str) -> bool:
    if tok in _CUSTOM_IGNORE_TOKENS:
        return True
    return any(rx.search(tok) for rx in _CUSTOM_IGNORE_PATTERNS)


def check_custom_rules(src: str, dst: str) -> list[Issue]:
    """执行 Layer 1 自定义禁用模式规则（异常隔离，不影响内置规则）。"""
    with _CUSTOM_LOCK:
        forbid = list(_CUSTOM_FORBIDDEN)
    if not forbid or not dst:
        return []
    issues: list[Issue] = []
    for rx, sev, msg, hint in forbid:
        if rx.search(dst):
            issues.append(Issue("custom_forbidden", sev, msg, hint))
    return issues


def _apply_term_placeholder_renames(
    pat: re.Pattern[str],
    norm: Any,
    src: str,
    dst: str,
    miss_diff: dict[str, int],
    extra_diff: dict[str, int],
    terms: dict[str, dict] | None,
) -> None:
    """按术语表显式登记的占位符/变量改名（如 `$_fluid -> _fluidcn`）抵消成对缺失与多出。

    安全边界：
    - 仅当原词 `v` 命中 `src`、译法 `want` 出现在 `dst` 中时生效；
    - 仅当 `v` 与 `want` 在当前正则下各自产生非空净差异（占位符→占位符改名）时抵消，
      绝不把普通单词放行成任意控制标签，也不放行单向增删。
    """
    if not terms or not miss_diff or not extra_diff:
        return
    for term, meta in terms.items():
        want = str(meta.get("translation") or "").strip()
        if not want or want not in dst:
            continue
        want_toks = _token_multiset(pat, want, norm=norm)
        if not want_toks:
            continue
        variants = (term, *(meta.get("variants") or ()))
        for v in variants:
            if not v or v == want or not term_hit(src, v):
                continue
            v_toks = _token_multiset(pat, v, norm=norm)
            if not v_toks or v_toks == want_toks:
                continue
            src_only = {k: c - want_toks.get(k, 0) for k, c in v_toks.items() if c > want_toks.get(k, 0)}
            dst_only = {k: c - v_toks.get(k, 0) for k, c in want_toks.items() if c > v_toks.get(k, 0)}
            if not src_only or not dst_only:
                continue
            k = min(
                min(miss_diff.get(t, 0) // c for t, c in src_only.items()),
                min(extra_diff.get(t, 0) // c for t, c in dst_only.items()),
            )
            if k <= 0:
                continue
            for t, c in src_only.items():
                rem = miss_diff[t] - k * c
                if rem > 0:
                    miss_diff[t] = rem
                else:
                    del miss_diff[t]
            for t, c in dst_only.items():
                rem = extra_diff[t] - k * c
                if rem > 0:
                    extra_diff[t] = rem
                else:
                    del extra_diff[t]
            if not miss_diff or not extra_diff:
                return


def check_placeholders(
    src: str, dst: str, *, terms: dict[str, dict] | None = None
) -> list[Issue]:
    issues: list[Issue] = []
    with _CUSTOM_LOCK:
        extra_pats = list(_CUSTOM_EXTRA_PLACEHOLDERS)
        has_ignores = bool(_CUSTOM_IGNORE_TOKENS or _CUSTOM_IGNORE_PATTERNS)
    checks: list[tuple[str, re.Pattern[str], Any]] = [
        ("rm", RM_TOKENS, None),
        ("generic", GENERIC_TOKENS, _norm_token),
        ("twee", TWEE_VAR, None),
        *((name, pat, None) for name, pat in extra_pats),
    ]
    for name, pat, norm in checks:
        a = _token_multiset(pat, src, norm=norm)
        b = _token_multiset(pat, dst, norm=norm)
        if has_ignores:
            with _CUSTOM_LOCK:
                a = {k: v for k, v in a.items() if not _is_ignored_placeholder(k)}
                b = {k: v for k, v in b.items() if not _is_ignored_placeholder(k)}
        miss_diff = {k: v - b.get(k, 0) for k, v in a.items() if b.get(k, 0) < v}
        extra_diff = {k: v - a.get(k, 0) for k, v in b.items() if a.get(k, 0) < v}
        if terms and miss_diff and extra_diff:
            _apply_term_placeholder_renames(pat, norm, src, dst, miss_diff, extra_diff, terms)
        if miss_diff:
            issues.append(Issue(
                f"placeholder_missing_{name}", Severity.ERROR,
                f"译文丢失占位符/控制符: {', '.join(sorted(miss_diff))}",
                "占位符必须与原文逐一对应，顺序可调整但不得增删",
            ))
        if extra_diff:
            issues.append(Issue(
                f"placeholder_extra_{name}", Severity.ERROR,
                f"译文多出原文没有的占位符/控制符: {', '.join(sorted(extra_diff))}",
                "检查是否误用了 \\ 转义或残留标签",
            ))
    return issues


# 仅允许经 Agent 语义复核后省略的纯数据插值双花括号变量（例如 {{girl.pronouns.subject}}）：
# 排除控制流/块级语法（如 {{#if ...}}、{{/if}}、{{else}}、{{! ...}}）。
_OMITTABLE_INTERPOLATION = re.compile(r"^\{\{\s*[A-Za-z_][A-Za-z0-9_.-]*\s*\}\}$")
_CONTROL_KEYWORDS = {"if", "else", "elseif", "elif", "endif", "end", "for", "endfor", "each", "with"}


def _is_omittable_var(token: str) -> bool:
    if not _OMITTABLE_INTERPOLATION.match(token):
        return False
    inner = token[2:-2].strip().lower()
    return inner not in _CONTROL_KEYWORDS


def check_blocked_review_safety(
    src: str, dst: str, *, terms: dict[str, dict] | None = None
) -> list[str]:
    """Agent 拦截复核的安全硬护栏。

    返回禁止自动放行的硬原因列表（空列表 = 允许 Agent 放行）：
    - 严禁空译文；
    - 严禁任何多出/拼错/改错大小写的占位符（placeholder_extra_*）；
    - 严禁丢失 RPG Maker 控制符、Twee 变量或任何非纯双花括号插值的控制/格式标签
      （如 `{if ...}`、`{/if}`、`%s`、`<b>`、`[[...]]`、`${x}`、`{0}`）；
    - 仅允许在零 extra 的前提下，由复核 Agent 按语义确认省略纯双花括号数据插值变量
      （如中文自然表达省略重复主语/物主代词 `{{girl.pronouns.subject}}`）；
    - 与 `check_placeholders` 共享 `GENERIC_TOKENS` 与 `_norm_token`：
      `<<link [[显示文本|目标]]>>` 按骨架 `<<link [[…|目标]]>>` 比对（仍严拦目标篡改、
      单双尖括号混用、空显示文本、宏名改写及 `<</link>>` 丢失）。
    """
    reasons: list[str] = []
    if not (dst or "").strip():
        return ["译文为空"]
    with _CUSTOM_LOCK:
        extra_pats = list(_CUSTOM_EXTRA_PLACEHOLDERS)
        has_ignores = bool(_CUSTOM_IGNORE_TOKENS or _CUSTOM_IGNORE_PATTERNS)
    checks: list[tuple[str, re.Pattern[str], Any]] = [
        ("rm", RM_TOKENS, None),
        ("generic", GENERIC_TOKENS, _norm_token),
        ("twee", TWEE_VAR, None),
        *((name, pat, None) for name, pat in extra_pats),
    ]
    for name, pat, norm in checks:
        a = _token_multiset(pat, src, norm=norm)
        b = _token_multiset(pat, dst, norm=norm)
        if has_ignores:
            with _CUSTOM_LOCK:
                a = {k: v for k, v in a.items() if not _is_ignored_placeholder(k)}
                b = {k: v for k, v in b.items() if not _is_ignored_placeholder(k)}
        miss_diff = {k: v - b.get(k, 0) for k, v in a.items() if b.get(k, 0) < v}
        extra_diff = {k: v - a.get(k, 0) for k, v in b.items() if a.get(k, 0) < v}
        if terms and miss_diff and extra_diff:
            _apply_term_placeholder_renames(pat, norm, src, dst, miss_diff, extra_diff, terms)
        missing = sorted(miss_diff)
        extra = sorted(extra_diff)
        if extra:
            reasons.append(f"存在多出/大小写不匹配的占位符({name}): {', '.join(extra)}")
        if missing:
            if name != "generic":
                reasons.append(f"丢失不可省略的控制符/变量({name}): {', '.join(missing)}")
            else:
                unsafe_missing = [k for k in missing if not _is_omittable_var(k)]
                if unsafe_missing:
                    reasons.append(
                        f"丢失不可省略的控制/格式标签: {', '.join(unsafe_missing)}"
                    )
    return reasons


_LINK_GENERIC_TOK = re.compile(
    r"^<link\s+\[\[[^|\]]*\S[^|\]]*\|[^\]]+\]\]>$",
    re.IGNORECASE,
)


def is_link_localization_false_positive(
    src: str,
    dst: str,
    *,
    issues: list[Issue] | None = None,
) -> bool:
    """判断条目是否属于「旧规则下 `<link [[显示文本|目标]]>` 20 字符长度误吞」误拦。

    当前 `GENERIC_TOKENS` 已内置 `link` 宏专门归一，新译文不会再因此被拦；
    本函数用于在「待复核」页继续精准筛出升级前遗留在队列里的历史误拦记录：
    1. 在当前规则 `check_placeholders(src, dst)` 下完全通过（确保目标、开闭与其余占位符均完好）；
    2. 在未加 `link` 宏分支的旧正则 `_LEGACY_GENERIC_TOKENS` 下，差异包含 `<link [[...|...]]>` 吞并 token。
    """
    if not (src or "").strip() or not (dst or "").strip():
        return False
    ph_issues = check_placeholders(src, dst) if issues is None else issues
    if ph_issues:
        return False
    legacy_norm = lambda tok: tok if _LINK_GENERIC_TOK.match(tok) else _norm_token(tok)  # noqa: E731
    a = _token_multiset(_LEGACY_GENERIC_TOKENS, src, norm=legacy_norm)
    b = _token_multiset(_LEGACY_GENERIC_TOKENS, dst, norm=legacy_norm)
    with _CUSTOM_LOCK:
        if _CUSTOM_IGNORE_TOKENS or _CUSTOM_IGNORE_PATTERNS:
            a = {k: v for k, v in a.items() if not _is_ignored_placeholder(k)}
            b = {k: v for k, v in b.items() if not _is_ignored_placeholder(k)}
    diff_tokens = [k for k, v in a.items() if b.get(k, 0) < v] + [
        k for k, v in b.items() if a.get(k, 0) < v
    ]
    return any(_LINK_GENERIC_TOK.match(tok) for tok in diff_tokens)


def check_whitespace(src: str, dst: str) -> list[Issue]:
    issues: list[Issue] = []
    if src != src.strip() and dst == dst.strip() and dst:
        issues.append(Issue("edge_space_missing", Severity.WARN,
                            "原文首尾有空白，译文没有", "某些引擎依赖首尾空格排版"))
    if "\n" in src and "\n" not in dst:
        issues.append(Issue("newline_lost", Severity.WARN,
                            f"原文含 {src.count(chr(10))} 个换行，译文没有换行",
                            "保留换行以避免 UI 溢出"))
    return issues


def check_numbers(src: str, dst: str) -> list[Issue]:
    """数字必须**按重数**一致。

    原来用「成员判断」求缺失项：原文 `HP 10 / 10` 里有两个 `10`，译文只留一个，
    `[x for x in a if x not in b]` 得到空列表 → 一条问题都不报。多重集差才能
    同时抓到「少了重复的那个」和「多出来的数字」。
    """
    issues: list[Issue] = []
    a = re.findall(r"\d+(?:\.\d+)?", src)
    b = re.findall(r"\d+(?:\.\d+)?", dst)
    if a and not b:
        issues.append(Issue("number_lost", Severity.ERROR,
                            f"原文数字 {a} 在译文中全部消失", "数值必须保留"))
        return issues
    if a and sorted(a) != sorted(b):
        missing = sorted((Counter(a) - Counter(b)).elements())
        extra = sorted((Counter(b) - Counter(a)).elements())
        if missing:
            issues.append(Issue("number_mismatch", Severity.WARN,
                                f"数字不一致，原文有而译文缺: {missing}", "确认是否需要换算"))
        if extra:
            issues.append(Issue("number_extra", Severity.WARN,
                                f"译文多出原文没有的数字: {extra}", "确认是否是笔误"))
    return issues


def _prose_text(src: str) -> str:
    """剥掉标记/占位符/变量，只留下真正的自然语言。

    `prose` 判定必须在这上面做：`<span class="green">_nnpc.nam` 里的
    `span class` 会被误当成两个小写单词，把代码行判成英文句子。
    """
    t = COLOR_TAGS.sub(" ", src)
    t = GENERIC_TOKENS.sub(" ", t)
    t = TWEE_VAR.sub(" ", t)
    return RM_TOKENS.sub(" ", t)


def check_untranslated(
    src: str,
    dst: str,
    *,
    ascii_ratio_limit: float = 0.55,
    terms: dict[str, dict] | None = None,
) -> list[Issue]:
    issues: list[Issue] = []
    if not dst.strip():
        issues.append(Issue("empty", Severity.ERROR, "译文为空", "未翻译"))
        return issues
    prose = bool(PROSE_RUN.search(_prose_text(src)))
    if dst.strip() == src.strip():
        # 原文是代码行/专有名词时「译文=原文」是正确状态（该锁定而不是打回），
        # 降成 WARN 交给模型二审判断；真句子保持一致仍按 ERROR 打回。
        issues.append(Issue(
            "identical",
            Severity.ERROR if prose else Severity.WARN,
            "译文与原文完全相同",
            "疑似漏翻；若这里是代码/专有名词，应锁定该词条而不是留作已翻译",
        ))
        return issues
    if not CJK.search(dst):
        # 纯符号/数字/变量的原文不需要中文：`NNPC #<<print _i>>: _nnpc.nam`
        # 这类模板行没有可译自然语言，判「疑似漏翻」是误报。
        if prose:
            issues.append(Issue("no_cjk", Severity.ERROR, "译文不含任何中文", "疑似漏翻或只改了标点"))
        return issues
    check_dst = dst
    if terms:
        allowed_ascii: set[str] = set()
        for term, meta in terms.items():
            want = str(meta.get("translation") or "").strip()
            if not want or not ASCII_WORD.search(want):
                continue
            variants = (term, *(meta.get("variants") or ()))
            if any(v and term_hit(src, v) for v in variants):
                allowed_ascii.add(want)
        for want in sorted(allowed_ascii, key=len, reverse=True):
            check_dst = check_dst.replace(want, " ")
    ascii_chars = len(re.findall(r"[A-Za-z]", check_dst))
    ratio = ascii_chars / max(1, len(dst))
    if ratio > ascii_ratio_limit:
        words = ASCII_WORD.findall(check_dst)
        issues.append(Issue("too_much_ascii", Severity.WARN,
                            f"译文 ASCII 字母占比 {ratio:.0%}，残留英文词: {words[:6]}",
                            "确认是否为专有名词；否则应译出"))
    return issues


def check_length(src: str, dst: str, *, limit: float = 3.5) -> list[Issue]:
    issues: list[Issue] = []
    if len(src) < 8:
        return issues
    ratio = len(dst) / max(1, len(src))
    if ratio > limit:
        issues.append(Issue("length_bloat", Severity.WARN,
                            f"译文长度是原文的 {ratio:.1f} 倍（{len(src)}→{len(dst)}）",
                            "UI 可能溢出，考虑精简"))
    if ratio < 0.25:
        issues.append(Issue("length_shrink", Severity.WARN,
                            f"译文长度仅为原文的 {ratio:.0%}", "疑似漏译部分内容"))
    return issues


@lru_cache(maxsize=4096)
def _ascii_term_re(variant: str) -> re.Pattern[str]:
    """ASCII 术语的「整词」正则（大小写不敏感）。

    边界**只按 ASCII 字母/数字/下划线**判定，不用 `\\b`：Python 的 `\\b` 认
    Unicode 词字符，`用he` 这种中文紧邻的写法会被判成「没有边界」而漏报，
    而术语表要的是「这两侧不能紧贴英文字母」，与中文相邻恰恰该命中。

    长度 ≤3 的短术语（`he` / `art` / `a`）也必须走这里：子串匹配下
    `Start` 里的 `art`、`The` 里的 `he` 会让一条原文刷出好几条 term_violation，
    WARN 噪音直接淹没真正的问题。
    """
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(variant)}(?![A-Za-z0-9_])", re.IGNORECASE)


def term_hit(text: str, variant: str) -> bool:
    """术语是否出现在 `text` 里：ASCII 走整词，中文走子串。

    **翻译侧的术语筛选也用它**（`store.glossary_for`）。两处口径必须一致：
    校验说"没命中"、筛 prompt 说"命中"，会让原文里压根没有的术语被塞进
    批次上下文，白占 token 还干扰模型。
    """
    if not variant:
        return False
    if not variant.isascii():
        # 中文（含中文的混合术语）没有词的概念，保持子串匹配
        return variant in text
    return _ascii_term_re(variant).search(text) is not None


_NAME_NOTE = re.compile(r"^(?:【|\[)?(?:人名|姓名|角色名|人物名|character name|person name)\b", re.I)
_NAME_CONDITION = re.compile(r"仅|限定|候选|根据|视情况|例外|除外|时用|男[:：]|女[:：]|only|except|when", re.I)
_NAME_WORD = re.compile(r"[A-Za-z]+(?:[-' ][A-Za-z]+)*")
_LINK_LABEL = re.compile(r"\[\[((?:[^|\[\]\n]|\[\d+\])+)\|[^\[\]\n]+\]\]")
_LINK_WITH_LABEL = re.compile(r"<<link\s+" + _LINK_LABEL.pattern + r"\s*>>")
_MACRO = re.compile(r'''<<(\w+)\b((?:"[^"\n]*"|'[^'\n]*'|[^"'\n>]|>(?!>))*)>>''')
_LINK_FIRST_ARG = re.compile(r'''\s*(?:"([^"]*)"|'([^']*)'|\x60([^\x60]*)\x60)''')
_NAME_QUALIFIED = re.compile(r"[$_]?[a-zA-Z]\w*(?:\.\w+)+", re.ASCII)


def name_terms(terms: dict[str, dict] | None) -> dict[str, str]:
    """只收单一译名。普通名词、带条件或多种候选的备注仍交给模型按语境判断。"""
    names: dict[str, str] = {}
    conflicts: set[str] = set()
    for term, meta in (terms or {}).items():
        note = (meta.get("note") or "").strip()
        want = (meta.get("translation") or "").strip()
        # 部分项目只在备注里重复专名译法，没有「人名」标签。
        labelled = _NAME_NOTE.match(note) or meta.get("pos") in ("proper noun", "propn")
        if not labelled and not (note == want and meta.get("pos") == "noun" and term.istitle()):
            continue
        if _NAME_CONDITION.search(note) or not re.fullmatch(r"[\u3400-\u9fff·]+", want):
            continue
        for variant in (term, *(meta.get("variants") or ())):
            if not variant or not _NAME_WORD.fullmatch(variant):
                continue
            key = variant.lower()
            if names.setdefault(key, want) != want:
                conflicts.add(key)
    return {k: v for k, v in names.items() if k not in conflicts}


def _name_text(text: str) -> tuple[str, dict[str, list[str]]]:
    """只取可见正文与链接显示端。另记宏参数，避免把参数当作正文译名。"""
    args: dict[str, list[str]] = {}

    def macro(m: re.Match[str]) -> str:
        key, body = m.groups()
        if key in {"link", "note", "button"}:
            label = _LINK_FIRST_ARG.match(body)
            return " " + (next(filter(None, label.groups()), "") if label else "") + " "
        if key not in {"print", "set", "if", "elseif", "run"}:
            # 只比较独立参数，宏的完整对白字符串仍可翻译。
            args.setdefault(key, []).extend(
                token.strip("\"'") for token in re.findall(r'''"[^"]*"|'[^']*'|[^\s'"]+''', body)
            )
        return " "

    text = re.sub(r"/\*.*?\*/|<!--.*?-->", " ", text, flags=re.S)
    # 显示文本也可包含 <<his>> 等宏，先拆链接，避免把目标名误作正文。
    text = _LINK_WITH_LABEL.sub(r" \1 ", text)
    text = _MACRO.sub(macro, text)
    text = re.sub(r"<<(?:set|if|elseif|run)\b[^\n]*$", " ", text)
    text = _LINK_LABEL.sub(r" \1 ", text)
    text = re.sub(r"</?[A-Za-z][^<>\n]*>", " ", text)
    return _prose_text(_NAME_QUALIFIED.sub(" ", text)), args


def _visible_name(text: str, name: str) -> re.Match[str] | None:
    return next((m for m in _ascii_term_re(name).finditer(text) if m[0][0].isupper()), None)


def visible_names(text: str, names: dict[str, str]) -> set[str]:
    """提示词只优先列出正文命中的姓名，避免把小写普通词和宏内标识符当作译名。"""
    if not names:
        return set()
    source, _ = _name_text(text)
    return {name for name in names if _visible_name(source, name)}


def check_names(src: str, dst: str, names: dict[str, str]) -> list[Issue]:
    """有明确术语依据才拦截。英文普通小写词不套人名，所有格沿用 ASCII 整词边界。"""
    if not names:
        return []
    lower = src.lower()
    candidates = [name for name in names if name in lower]
    if not candidates:
        return []
    source, macros = _name_text(src)
    target, translated_macros = _name_text(dst)
    issues = []
    for name in candidates:
        want = names[name]
        pat = _ascii_term_re(name)
        match = _visible_name(source, name)
        if match and want not in target:
            issues.append(Issue("name_mismatch", Severity.ERROR,
                                f"正文「{match[0]}」未使用术语表译名「{want}」"))
        for key, args in macros.items():
            # 整个代词宏的省略由原占位符规则处理。此处只检查保留下来的宏内改名。
            old = Counter(a for a in args if pat.fullmatch(a))
            if not old:
                continue
            new_args = translated_macros.get(key, [])
            changed = old - Counter(new_args)
            omitted = max(0, len(args) - len(new_args)) if key.startswith("nnpc_") else 0
            if sum(changed.values()) > omitted:
                issues.append(Issue("name_argument", Severity.ERROR,
                                    f"宏内姓名参数「{next(iter(changed))}」须原样保留"))
    return issues


def check_terms(src: str, dst: str, terms: dict[str, dict]) -> list[Issue]:
    """术语一致性：原文出现术语时，译文必须使用术语表指定译法。

    命中判定见 `_ascii_term_re`：英文按整词、中文按子串。
    """
    issues: list[Issue] = []
    if not terms:
        return issues
    for term, meta in terms.items():
        variants = [term, *(meta.get("variants") or [])]
        hit = any(v and term_hit(src, v) for v in variants)
        if not hit:
            continue
        want = meta.get("translation") or ""
        if want and want not in dst:
            issues.append(Issue("term_violation", Severity.WARN,
                                f"术语「{term}」应译为「{want}」，译文未使用",
                                "按术语表统一，或先提交术语变更"))
    return issues


def check_punctuation(dst: str) -> list[Issue]:
    issues: list[Issue] = []
    for pat, desc in BAD_PUNCT:
        if pat.search(dst):
            issues.append(Issue("punct_style", Severity.INFO, f"标点不规范: {desc}",
                                "中文语境使用全角标点，省略号用「……」"))
    if re.search(r"[，。！？；：]{2,}", dst):
        issues.append(Issue("punct_duplicate", Severity.WARN, "连续重复标点", "检查是否拼接出错"))
    return issues


def check_control_balance(src: str, dst: str) -> list[Issue]:
    """花括号/百分号平衡。

    只比**相对的失衡量**，不比绝对值：多行 JS/CoffeeScript 被拆成多条词条时，
    `{name: "natural",` 这种片段天生只有一个 `{`。以前只看译文自身平衡 →
    113 条正确译文被判「花括号不配对」，全是误报。
    """
    issues: list[Issue] = []
    if dst.count("{") - dst.count("}") != src.count("{") - src.count("}"):
        issues.append(Issue("brace_unbalanced", Severity.ERROR, "花括号不配对", "检查占位符是否截断"))
    # 合法的百分数（`命中率 50%`）先摘掉再数：否则每条带百分比的中文 UI 文本
    # 都会被记一条「存在孤立的 % 号」（WARN），打回列表里全是误报。
    pct = re.sub(r"\d\s*%", "", dst)
    if pct.count("%") != len(re.findall(r"%[\d$]*[sdfioxX%]", pct)):
        issues.append(Issue("percent_stray", Severity.WARN, "存在孤立的 % 号", "若需表达百分号请用％"))
    return issues


def run_qa(
    src: str,
    dst: str,
    *,
    terms: dict[str, dict] | None = None,
    block_on: Severity = Severity.ERROR,
    length_ratio_limit: float = 3.5,
    ascii_ratio_limit: float = 0.55,
    safe_placeholders: bool = False,
) -> QAReport:
    rep = QAReport()
    ph_issues = check_placeholders(src, dst, terms=terms)
    if safe_placeholders and ph_issues and not check_blocked_review_safety(src, dst, terms=terms):
        # 已经待复核放行且通过安全硬护栏（零 extra、大小写一致、无控制/格式标签丢失）：
        # 不再因纯双花括号重复代词的自然省略重新打回 stage=2
        ph_issues = [i for i in ph_issues if i.rule != "placeholder_missing_generic"]
    for issue in (
        *ph_issues,
        *check_whitespace(src, dst),
        *check_numbers(src, dst),
        *check_untranslated(src, dst, ascii_ratio_limit=ascii_ratio_limit, terms=terms),
        *check_length(src, dst, limit=length_ratio_limit),
        *check_terms(src, dst, terms or {}),
        *check_punctuation(dst),
        *check_control_balance(src, dst),
        *check_custom_rules(src, dst),
    ):
        rep.add(issue)
    return rep.finalize(block_on)


def candidate_qa(src, dst, cfg, terms, names) -> QAReport:
    """CLI 单条与批量草稿共用的确定性检查，不授予审核状态。"""
    threshold = Severity.parse(cfg.block_on)
    report = run_qa(src, dst, terms=terms, block_on=threshold,
                    length_ratio_limit=cfg.length_ratio_limit,
                    ascii_ratio_limit=cfg.ascii_ratio_limit)
    for issue in check_names(src, dst, names):
        report.add(issue)
    return report.finalize(threshold)
