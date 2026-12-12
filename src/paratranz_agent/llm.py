"""LLM 通道：OpenAI 兼容 chat/completions。

- `json_mode` 的 response_format **要跟网关协商**：标准 OpenAI 认
  `{"type": "json_object"}`，而部分中转站只认 `{"type": "json_schema"}`
  且强制 `strict: true`，给 `json_object` 直接回 400。协商顺序
  `object → schema → none`，学到的结果缓存在实例上，后续批次不再撞同一个墙；
  每次降级都记进 `json_warnings`，由调用方写进任务报表（不允许静默）；
- 返回做围栏剥离与 JSON 修复；
- 并发用线程池（httpx.Client 线程安全，单 client 复用连接池）；
- 429 / 5xx / 超时走指数退避；
- **没有 api_key 时不降级**：返回 `UnavailableLLM`，调用即报错，避免"看起来在跑其实没翻"。
"""
from __future__ import annotations

import contextvars
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

import httpx

from .config import LLMCfg


class LLMError(RuntimeError):
    pass


class _ResponseFormatRejected(LLMError):
    """网关明确拒绝了这个 response_format 传法 —— 可以换一档再试，不算调用失败。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class _ToolsUnsupported(LLMError):
    """网关明确不支持 OpenAI 原生 tools / tool_calls 参数 —— 降级走 JSON 动作协议。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class _ReasoningEffortRejected(LLMError):
    """网关明确拒绝当前 reasoning_effort 参数或档位值 —— 可自动降档/去掉并记入告警。"""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


@dataclass
class ToolCall:
    """一次工具调用请求（兼容原生 tool_calls 与 JSON 降级协议）。"""

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    raw_arguments: str = ""
    parse_error: str = ""
    extra_content: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "arguments": self.arguments,
        }
        if self.parse_error:
            d["parse_error"] = self.parse_error
        if self.extra_content:
            d["extra_content"] = self.extra_content
        return d


@dataclass
class ToolTurn:
    """一次带工具能力的模型响应。"""

    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    protocol: str = "native"  # native | json_fallback
    raw_message: dict[str, Any] = field(default_factory=dict)
    reasoning_content: str = ""
    malformed: bool = False
    malformed_reason: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0


# 匹配 DeepSeek DSML / Qwen / 聚合网关偶发泄露到正文里的内部工具控制标签
# 实测案例：`</｜DSML｜ parameter>\n</｜DSML｜ invoke>`（兼容全角 ｜ U+FF5C 与半角 |）
_DSML_INVOKE_BLOCK_RE = re.compile(
    r"<\s*[｜|]\s*DSML\s*[｜|]\s*invoke\s+name\s*=\s*['\"]([^'\"]+)['\"][^>]*>([\s\S]*?)<\s*/\s*[｜|]\s*DSML\s*[｜|]\s*invoke\s*>",
    re.I,
)
_DSML_PARAM_RE = re.compile(
    r"<\s*[｜|]\s*DSML\s*[｜|]\s*parameter\s+name\s*=\s*['\"]([^'\"]+)['\"]([^>]*)>([\s\S]*?)<\s*/\s*[｜|]\s*DSML\s*[｜|]\s*parameter\s*>",
    re.I,
)
_DSML_STRING_TRUE_RE = re.compile(r"\bstring\s*=\s*['\"]?true['\"]?", re.I)
_TOOL_CALL_TAG_BLOCK_RE = re.compile(
    r"<tool_call>\s*([\s\S]*?)\s*</tool_call>",
    re.I,
)
_UNCLOSED_TOOL_MARKUP_RE = re.compile(
    r"(?:<\s*[｜|]\s*DSML\s*[｜|]\s*(?:invoke|function_calls|parameter)\b|<\s*tool_call\b|<\s*[｜|]\s*tool[▁_ ]calls?[▁_ ]begin\s*[｜|]\s*>)",
    re.I,
)
_LEAKED_CONTROL_TAG_RE = re.compile(
    r"(?:"
    r"<\s*/?\s*[｜|]\s*DSML\s*[｜|][^>]*>"
    r"|<\s*[｜|]\s*tool[▁_ ]calls?[▁_ ](?:begin|end|sep)\s*[｜|]\s*>"
    r"|<\s*/?\s*(?:tool_call|function_calls|antml:invoke|antml:parameter)\b[^>]*>"
    r"|<\s*\|(?:im_end|im_start|endoftext|eot_id)\|\s*>"
    r")",
    re.I,
)


def extract_leaked_tool_calls(content: str) -> tuple[list[ToolCall], str]:
    """从模型正文泄露的完整 DSML / `<tool_call>` 块中尝试无损恢复工具调用。

    成熟 Harness 容错策略：部分推理模型/聚合网关会把原本该进 `tool_calls` 的调用
    泄露成 `<tool_call>{...}</tool_call>` 或 `<｜DSML｜invoke name="...">...</｜DSML｜invoke>`。
    完整块可直接恢复为合法 `ToolCall`，并把控制块从正文中剥离。
    """
    text = content or ""
    if not text:
        return [], ""
    recovered: list[ToolCall] = []
    cleaned = text

    def _repl_tool_call(m: re.Match[str]) -> str:
        body = (m.group(1) or "").strip()
        try:
            obj = extract_json(body)
        except LLMError:
            return m.group(0)
        if not isinstance(obj, dict):
            return m.group(0)
        name = str(obj.get("name") or "").strip()
        if not name:
            return m.group(0)
        raw_args = obj.get("arguments", obj.get("parameters", {}))
        args, err = _parse_tool_arguments(raw_args)
        recovered.append(
            ToolCall(
                id=str(obj.get("id") or f"call_rec_{len(recovered) + 1}"),
                name=name,
                arguments=args,
                raw_arguments=raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False),
                parse_error=err,
            )
        )
        return ""

    cleaned = _TOOL_CALL_TAG_BLOCK_RE.sub(_repl_tool_call, cleaned)

    def _repl_dsml(m: re.Match[str]) -> str:
        name = (m.group(1) or "").strip()
        inner = m.group(2) or ""
        if not name:
            return m.group(0)
        args: dict[str, Any] = {}
        for pm in _DSML_PARAM_RE.finditer(inner):
            pname = (pm.group(1) or "").strip()
            pattrs = pm.group(2) or ""
            pval_raw = (pm.group(3) or "").strip()
            if not pname:
                continue
            if _DSML_STRING_TRUE_RE.search(pattrs):
                args[pname] = pval_raw
            else:
                try:
                    args[pname] = json.loads(pval_raw)
                except ValueError:
                    args[pname] = pval_raw
        recovered.append(
            ToolCall(
                id=f"call_dsml_{len(recovered) + 1}",
                name=name,
                arguments=args,
                raw_arguments=json.dumps(args, ensure_ascii=False),
            )
        )
        return ""

    cleaned = _DSML_INVOKE_BLOCK_RE.sub(_repl_dsml, cleaned)
    return recovered, cleaned


def strip_leaked_protocol_markup(content: str) -> tuple[str, bool]:
    """剥离残缺的 DSML / 工具调用控制标签，返回 `(清理后正文, 是否检测到泄露)`。"""
    text = content or ""
    if not text:
        return "", False
    cleaned, count = _LEAKED_CONTROL_TAG_RE.subn("", text)
    if count == 0:
        return text, False
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, True


def _parse_tool_arguments(raw: Any) -> tuple[dict[str, Any], str]:
    """解析工具入参（允许 dict 或 JSON 字符串），解析失败返回错误信息给模型纠错。

    实测兼容：
    - Gemini 等模型经 OpenAI 兼容网关调用无参工具时，常把 `function.arguments`
      序列化为字符串 `"null"` / `"None"` / `""`，此时等价于空参数 `{}`，不是错误；
    - 部分中转站会对 `arguments` 做双重 JSON 编码（如 `"\"{\\\"limit\\\": 10}\""`），
      解包一层后再按 JSON 对象处理。
    """
    if raw is None or raw == "":
        return {}, ""
    if isinstance(raw, dict):
        return raw, ""
    if isinstance(raw, str):
        s = raw.strip()
        if not s or s.lower() in ("null", "none", "undefined"):
            return {}, ""
        try:
            parsed = extract_json(s)
            if parsed is None:
                return {}, ""
            if isinstance(parsed, str):
                inner = parsed.strip()
                if not inner or inner.lower() in ("null", "none", "undefined"):
                    return {}, ""
                parsed = extract_json(inner)
                if parsed is None:
                    return {}, ""
            if isinstance(parsed, dict):
                return parsed, ""
            return {}, f"工具参数应为 JSON 对象，实际得到 {type(parsed).__name__}"
        except LLMError as exc:
            return {}, str(exc)[:240]
    return {}, f"不支持的工具参数类型：{type(raw).__name__}"


def _format_tools_for_json_protocol(tools: Sequence[dict[str, Any]]) -> str:
    lines: list[str] = []
    for t in tools:
        fn = t.get("function") if isinstance(t, dict) else None
        if not isinstance(fn, dict):
            continue
        name = str(fn.get("name") or "").strip()
        desc = str(fn.get("description") or "").strip()
        params = fn.get("parameters") or {}
        props = params.get("properties") if isinstance(params, dict) else {}
        req = set(params.get("required") or []) if isinstance(params, dict) else set()
        if isinstance(props, dict) and props:
            p_desc = ", ".join(
                f"{k}{'*' if k in req else ''}:{(v.get('type') if isinstance(v, dict) else 'any')}"
                for k, v in props.items()
            )
            lines.append(f"- {name}({p_desc}): {desc}")
        else:
            lines.append(f"- {name}(): {desc}")
    return "\n".join(lines)


def _flatten_messages_for_json_protocol(messages: Sequence[dict[str, Any]]) -> list[dict[str, str]]:
    """把含 `role=tool` / `tool_calls` 的多轮消息折叠成纯 text 对话，兼容不支持原生 tools 的网关。

    合并连续同角色消息（如多条工具返回折成 `user` 时），避免严格交替角色的网关返回 400。
    """
    out: list[dict[str, str]] = []

    def _push(role: str, content: str) -> None:
        if out and role in ("user", "assistant") and out[-1]["role"] == role:
            prev = out[-1]["content"]
            out[-1]["content"] = (prev + "\n\n" + content) if (prev and content) else (prev or content)
        else:
            out.append({"role": role, "content": content})

    for m in messages:
        role = str(m.get("role") or "user")
        content = str(m.get("content") or "")
        if role == "tool":
            tname = str(m.get("name") or "tool")
            tid = str(m.get("tool_call_id") or "")
            _push("user", f"[工具返回 {tname}#{tid}]\n{content}")
        elif role == "assistant" and m.get("tool_calls"):
            calls_summary = []
            for tc in m.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                calls_summary.append(
                    f"{fn.get('name', '')}({fn.get('arguments', '{}')})"
                )
            txt = content
            if calls_summary:
                txt = (txt + "\n" if txt else "") + "[调用工具] " + "; ".join(calls_summary)
            _push("assistant", txt)
        else:
            _push(role if role in ("system", "user", "assistant") else "user", content)
    return out


_SILENT_TOOLS_DROPPED_RE = re.compile(
    r"(?:未挂载|没有挂载|未提供|无法直接访问|无法调用|没有.{0,12}(?:直连)?工具|不支持.{0,8}工具|"
    r"工具调用(?:额度|次数)(?:已)?耗尽|可用工具调用次数已耗尽|未下发(?:可用的)?工具声明|"
    r"(?:单轮)?工具预算.{0,10}(?:耗尽|不足|为\s*0)|(?:工具|调用).{0,16}剩余\s*`?0`?\s*次|"
    r"no\s+tools?\s+(?:are\s+)?(?:mounted|available|provided)|"
    r"no\s+(?:available\s+)?tool\s+declarations?\s+(?:were\s+)?(?:provided|sent|passed)|"
    r"tool\s+call\s+(?:quota|limit|budget)\s+(?:is\s+)?(?:exhausted|exceeded|reached|0)|"
    r"don['’]t\s+have\s+access\s+to.{0,24}tools?|"
    r"cannot\s+(?:call|invoke|access).{0,24}tools?)",
    re.I,
)

# 匹配网页逆向通道（如 Gemini Web 逆向）绕过中台本机工具、触发自带云端沙箱/Workspace 扩展的特征
_WEB_SANDBOX_LEAK_RE = re.compile(
    r"(?:\?code_reference&code_event_index=|"
    r"\?code_stdout&code_event_index=|"
    r"CWD:\s*/home/bard\b|"
    r"(?<![A-Za-z0-9_])/home/bard(?:/|\b)|"
    r"首先[，,]\s*您需要连接至\s*Workspace|"
    r"need\s+to\s+connect\s+to\s+(?:Google\s+)?Workspace)",
    re.I,
)


def _detect_upstream_tool_anomaly(content: str) -> str:
    """识别上游静默丢弃 tools / 触发云端沙箱或逆向宿主额度耗尽的异常纯文本回复。

    返回可读原因字符串；正常回复返回空串。
    """
    txt = (content or "").strip()
    if not txt:
        return ""
    if _WEB_SANDBOX_LEAK_RE.search(txt[:2500]):
        return "模型触发了上游自带云端沙箱（/home/bard）或 Workspace 扩展，疑似网关静默忽略了原生 tools 参数"
    if _SILENT_TOOLS_DROPPED_RE.search(txt[:500]):
        return "模型声称未挂载工具或工具调用额度已耗尽，疑似网关静默忽略 tools 或混池到受限节点"
    return ""


def _looks_like_tools_stripped(content: str) -> bool:
    """判断网关是否 200 OK 静默丢弃了 OpenAI 原生 `tools` 参数或混池到受限逆向节点。"""
    return bool(_detect_upstream_tool_anomaly(content))


def _chat_tools_via_json(
    llm: "BaseLLM",
    messages: Sequence[dict[str, Any]],
    tools: Sequence[dict[str, Any]],
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> ToolTurn:
    """结构化 JSON 降级协议：在不支持原生 OpenAI tools 或静默丢弃 tools 的网关上运行多步工具循环。"""
    tool_catalog = _format_tools_for_json_protocol(tools)
    protocol_note = (
        "\n\n[工具调用协议（JSON 动作模式 · 已全部挂载可执行）]\n"
        "注意：下列工具已经全部在用户本机后端真实挂载并可直接执行！请不要说「未挂载工具」「无法访问本地文件」或「工具调用额度耗尽」。\n"
        "严禁调用模型自带的云端代码解释器/Linux 沙箱（如 `/home/bard`、`?code_reference`）或 Google Workspace 等内置网页扩展去读写本机路径——"
        "目标文件只存在于用户本机，必须通过下方 JSON `tool_calls` 调用本机工具（如 `local_read_file`、`game_read`、`run_local_command`）。\n"
        "如需调用一个或多个工具，请直接输出严格 JSON 对象（不要在 JSON 外写长篇方案）：\n"
        '{"reply": "<给用户的简短说明或留空>", "tool_calls": [{"name": "<工具名>", "arguments": {<参数对象>}}]}\n'
        "若已完成全部工具调用、无需再调工具，请直接输出自然语言总结，或输出 {\"reply\": \"<最终完整回答>\", \"tool_calls\": []}。\n"
        "可用工具：\n" + tool_catalog
    )
    flat = _flatten_messages_for_json_protocol(messages)
    if flat and flat[0]["role"] == "system":
        flat[0] = {"role": "system", "content": flat[0]["content"] + protocol_note}
    else:
        flat.insert(0, {"role": "system", "content": protocol_note.strip()})

    raw = llm.chat(flat, json_mode=False, temperature=temperature, max_tokens=max_tokens)
    pt, ct, cached = llm.last_call_usage()
    parsed: Any = None
    try:
        parsed = extract_json(raw)
    except LLMError:
        # 容错：模型可能在正文里夹带了一个 ```json {...} ``` 代码块
        m = re.search(r"```(?:json|JSON)?\s*(\{[\s\S]*?\})\s*```", raw)
        if m:
            try:
                parsed = extract_json(m.group(1))
            except LLMError:
                parsed = None
    if not isinstance(parsed, dict):
        rec_calls, rec_clean = extract_leaked_tool_calls(raw)
        if rec_calls:
            clean_txt, _ = strip_leaked_protocol_markup(rec_clean)
            return ToolTurn(
                content=clean_txt,
                tool_calls=rec_calls,
                protocol="json_fallback",
                prompt_tokens=pt,
                completion_tokens=ct,
                cached_tokens=cached,
            )
        has_unclosed_invoke = bool(_UNCLOSED_TOOL_MARKUP_RE.search(raw or ""))
        clean_txt, leaked = strip_leaked_protocol_markup(raw)
        if (leaked and (not clean_txt or len(clean_txt) < 40)) or has_unclosed_invoke:
            return ToolTurn(
                content="",
                tool_calls=[],
                protocol="json_fallback",
                malformed=True,
                malformed_reason="模型输出泄露了残缺的 DSML/工具调用控制标签",
                prompt_tokens=pt,
                completion_tokens=ct,
                cached_tokens=cached,
            )
        if not clean_txt.strip():
            return ToolTurn(
                content="",
                tool_calls=[],
                protocol="json_fallback",
                malformed=True,
                malformed_reason="模型返回空内容且未调用工具",
                prompt_tokens=pt,
                completion_tokens=ct,
                cached_tokens=cached,
            )
        anomaly = _detect_upstream_tool_anomaly(clean_txt)
        if anomaly:
            return ToolTurn(
                content="",
                tool_calls=[],
                protocol="json_fallback",
                malformed=True,
                malformed_reason=anomaly,
                prompt_tokens=pt,
                completion_tokens=ct,
                cached_tokens=cached,
            )
        return ToolTurn(
            content=clean_txt,
            tool_calls=[],
            protocol="json_fallback",
            prompt_tokens=pt,
            completion_tokens=ct,
            cached_tokens=cached,
        )
    reply = str(parsed.get("reply") or parsed.get("content") or "")
    raw_calls = parsed.get("tool_calls")
    # 兼容单条简写 {"name": "xxx", "arguments": {...}}
    if raw_calls is None and parsed.get("name"):
        raw_calls = [{"name": parsed.get("name"), "arguments": parsed.get("arguments") or {}}]
    calls: list[ToolCall] = []
    if isinstance(raw_calls, list):
        for idx, item in enumerate(raw_calls, 1):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            args, err = _parse_tool_arguments(item.get("arguments"))
            calls.append(
                ToolCall(
                    id=str(item.get("id") or f"call_json_{idx}"),
                    name=name,
                    arguments=args,
                    raw_arguments=json.dumps(item.get("arguments") or {}, ensure_ascii=False),
                    parse_error=err,
                )
            )
    if not calls and not reply.strip():
        # 显式返回 {"reply": "", "tool_calls": []} 属于空动作响应，应触发自愈重试而非把原始 JSON 回显给用户
        if "reply" in parsed or "content" in parsed or "tool_calls" in parsed:
            return ToolTurn(
                content="",
                tool_calls=[],
                protocol="json_fallback",
                malformed=True,
                malformed_reason="模型返回空回复且未调用工具",
                prompt_tokens=pt,
                completion_tokens=ct,
                cached_tokens=cached,
            )
        reply = raw
    has_unclosed_reply = bool(_UNCLOSED_TOOL_MARKUP_RE.search(reply or ""))
    clean_reply, leaked = strip_leaked_protocol_markup(reply)
    if not calls and ((leaked and (not clean_reply or len(clean_reply) < 40)) or has_unclosed_reply):
        return ToolTurn(
            content="",
            tool_calls=[],
            protocol="json_fallback",
            malformed=True,
            malformed_reason="模型输出泄露了残缺的 DSML/工具调用控制标签",
            prompt_tokens=pt,
            completion_tokens=ct,
            cached_tokens=cached,
        )
    if not calls:
        anomaly_reply = _detect_upstream_tool_anomaly(clean_reply if leaked else reply)
        if anomaly_reply:
            return ToolTurn(
                content="",
                tool_calls=[],
                protocol="json_fallback",
                malformed=True,
                malformed_reason=anomaly_reply,
                prompt_tokens=pt,
                completion_tokens=ct,
                cached_tokens=cached,
            )
    return ToolTurn(
        content=clean_reply if leaked else reply,
        tool_calls=calls,
        protocol="json_fallback",
        prompt_tokens=pt,
        completion_tokens=ct,
        cached_tokens=cached,
    )


@dataclass
class UsageEvent:
    """一次模型调用的用量快照，供成本统计消费。"""

    model: str
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int = 0
    latency_ms: int = 0
    ok: bool = True


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    # 命中提示缓存的 input token：按 token 汇总成本时不带这一项，
    # 会把「缓存价」当「原价」算，系统性高估花费
    cached_tokens: int = 0

    def add(self, other: "Usage") -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.calls += other.calls
        self.cached_tokens += other.cached_tokens

    def as_dict(self) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cached_tokens": self.cached_tokens,
            "calls": self.calls,
        }


def strip_fences(text: str) -> str:
    t = text.strip()
    m = re.match(r"^```(?:json|JSON)?\s*(.*?)\s*```$", t, re.S)
    if m:
        return m.group(1).strip()
    return t


def _strip_trailing_commas(frag: str) -> str:
    """删掉 `,}` / `,]` 这种尾逗号，**只动结构、不动字符串内容**。

    以前用正则 `re.sub(r",\\s*([}\\]])", r"\\1")`：它不懂字符串状态，
    `{"translation":"配置示例 {a,} 就这样"}` 会被改成 `{a}` —— 解析成功、
    内容被悄悄改了、还没有任何告警。这里走同一套"是否在字符串内"的扫描。
    """
    out: list[str] = []
    in_string = False
    i, n = 0, len(frag)
    while i < n:
        ch = frag[i]
        if ch == "\\" and in_string:
            out.append(frag[i : i + 2])
            i += 2
            continue
        if ch == '"':
            in_string = not in_string
            out.append(ch)
            i += 1
            continue
        if not in_string and ch == ",":
            j = i + 1
            while j < n and frag[j] in " \t\r\n":
                j += 1
            if j < n and frag[j] in "}]":
                i += 1          # 丢掉这个逗号，保留后面的空白与括号
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _repair_json_strings(frag: str) -> str:
    """把模型输出里"不是合法 JSON、但意图明确"的字符串修补成合法 JSON。

    实测四类（都能让整批解析失败，而根因是模型没转义）：
    1. **值里未转义的半角引号**：`"reason":"原文是"递过衣物篮"，译文…"` ——
       模型把中文引号打成了 `"`；
    2. **游戏控制符里的非法转义**：`"translation":"你好 \\N[1] 再见"` —— JSON 只认
       `\\" \\\\ \\/ \\b \\f \\n \\r \\t \\uXXXX`，`\\N` / `\\V` 直接报
       `Invalid \\escape`。**这是本项目的主场景**（RPG Maker 的 `\\N[1] \\V[2] \\C[3]`）；
    3. **字符串内的字面换行/制表符**：多行译文会被模型原样写成真换行，JSON 不允许；
    4. 其它 `\\u` 后面不是四位十六进制的半截转义。

    做法：一次扫描，维护"是否在字符串内"。
    - 字符串内遇到 `"`：向后看第一个非空白字符，若是 `,` `}` `]` `:` 或到结尾才算结束，
      否则补反斜杠（规则 1）；
    - 字符串内遇到 `\\`：后面不是合法转义序列就把它当成字面反斜杠，补成 `\\\\`（规则 2/4）；
    - 字符串内遇到控制字符：转成 `\\n` / `\\r` / `\\t` / `\\uXXXX`（规则 3）；
    - 字符串外的字符原样保留（那里的空白本来就是合法分隔）。
    """
    out: list[str] = []
    in_string = False
    i, n = 0, len(frag)
    valid_simple = '"\\/bfnrt'
    while i < n:
        ch = frag[i]
        if not in_string:
            if ch == '"':
                in_string = True
            out.append(ch)
            i += 1
            continue
        # —— 以下都在字符串内部 ——
        if ch == "\\":
            nxt = frag[i + 1] if i + 1 < n else ""
            if nxt and nxt in valid_simple:
                out.append(frag[i : i + 2])
                i += 2
                continue
            if nxt == "u" and re.fullmatch(r"[0-9a-fA-F]{4}", frag[i + 2 : i + 6] or ""):
                out.append(frag[i : i + 6])
                i += 6
                continue
            # 非法转义（`\N` `\V` `\C` 或半截 `\u`）：按字面反斜杠处理
            out.append("\\\\")
            i += 1
            continue
        if ch == '"':
            j = i + 1
            while j < n and frag[j] in " \t\r\n":
                j += 1
            nxt = frag[j] if j < n else ""
            if nxt in ",}]:" or nxt == "":
                in_string = False
                out.append(ch)
            else:
                out.append('\\"')
            i += 1
            continue
        if ch == "\n":
            out.append("\\n")
            i += 1
            continue
        if ch == "\r":
            out.append("\\r")
            i += 1
            continue
        if ch == "\t":
            out.append("\\t")
            i += 1
            continue
        if ord(ch) < 0x20:
            out.append(f"\\u{ord(ch):04x}")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def extract_json(text: str) -> Any:
    """尽力从模型输出里抠出 JSON：先去围栏，再取首个 {...} / [...] 片段。

    失败时把**最后一次解析错误的原因**一起报出来：`Unterminated string`
    / `Unterminated object` 通常意味着输出被 max_tokens 截断（该调大上限或分批），
    而 `Invalid \\escape` / `Expecting ',' delimiter` 才是模型把 JSON 写坏了。
    以前只报"无法解析 + 原文前 300 字"，两种情况的处置完全不同却长得一样。
    """
    t = strip_fences(text)
    last_reason = ""
    try:
        return json.loads(t)
    except json.JSONDecodeError as exc:
        last_reason = str(exc)
    for opener, closer in (("{", "}"), ("[", "]")):
        start = t.find(opener)
        end = t.rfind(closer)
        if start != -1 and end > start:
            frag = t[start : end + 1]
            try:
                return json.loads(frag)
            except json.JSONDecodeError as exc:
                last_reason = str(exc)
                # 常见病分两步治，**不要合并**：先只删尾逗号试一次
                # （`{"t": "it's",}` 这种输出只差尾逗号，把单引号也一起替换会
                # 反而把它改坏，然后报「模型输出无法解析」——原因指向模型却是这里的锅）
                # 注意：删尾逗号也走字符串状态机 —— 用正则会把**字符串内容**里的
                # `{a,}` 改成 `{a}`（解析成功、内容被改坏、没有任何告警）。
                fixed = _strip_trailing_commas(frag)
                try:
                    return json.loads(fixed)
                except json.JSONDecodeError as exc2:
                    last_reason = str(exc2)
                # 再治「字符串内容不合 JSON 规矩」：未转义引号、`\N[1]` 这类
                # 非法转义、字面换行。详见 `_repair_json_strings` 的四类场景。
                repaired = _repair_json_strings(fixed)
                if repaired != fixed:
                    try:
                        return json.loads(repaired)
                    except json.JSONDecodeError as exc3:
                        last_reason = str(exc3)
                try:
                    return json.loads(fixed.replace("'", '"'))
                except json.JSONDecodeError as exc4:
                    last_reason = str(exc4)
                    continue
    hint = ""
    # 只有"Unterminated"才说明是被截断。`Expecting value` 在位置 0 是"这压根不是
    # JSON"，混在一起会给用户指错方向（去调 max_tokens 而不是换模型/改提示词）。
    if "Unterminated" in last_reason:
        hint = "（输出像是被截断了：可能是 max_tokens 太小或一次塞的条目太多）"
    raise LLMError(
        f"无法从模型输出解析 JSON{hint}：{last_reason or '未知原因'}；"
        f"原文前 300 字：{text[:300]}"
    )


def build_messages(system: str, payload: Any) -> list[dict]:
    """组装 OpenAI 兼容的 system + user 消息。

    所有环节都是「system 给规则，user 给 JSON 载荷」这一种形状，原先在 7 个模块里
    各写了一遍（`[{"role":"system"...},{"role":"user", json.dumps(payload)}]`）。
    统一到这里之后，将来要加 system 缓存标记、加 tool_calls、换协议都只改这一处。

    `payload` 传 str 视为已序列化（少数环节直接给文本）。
    中文不转义：`ensure_ascii=True` 会把每个汉字变成 6 字节的 `\\uXXXX`，
    在这些 payload 上实测能让输入 token 翻 2~3 倍，纯属浪费。

    system 原样透传（**不做 strip**）：调用方各自构造的 system 可能带尾随换行
    （如 `extractor_agent.SYSTEM_PROMPT`），这里再处理一次就等于把 prompt
    悄悄改了——重构不该顺手改提示词。
    """
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return [
        {"role": "system", "content": system or ""},
        {"role": "user", "content": body},
    ]


class BaseLLM:
    name = "base"

    def __init__(self) -> None:
        self.usage = Usage()
        self._lock = threading.Lock()
        # 由 server 层注册：把每次调用的用量交给成本统计
        self.on_usage: Callable[[UsageEvent], None] | None = None
        # 与网关协商出来的 json 传输方式（"object" / "schema" / "none"）。
        # 空串 = 还没试过。学一次就固定，避免每批都先撞一次 400。
        # **按阶梯分开存**：带 schema 的调用点（翻译）与不带 schema 的调用点
        # （校对/术语/规范）能试的档位不同，共用一个值会让不带 schema 的调用
        # 学到 "none" 之后把翻译的 schema 档永久废掉（那正是唯一能用的档）。
        self.json_kind_schema: str = ""
        self.json_kind_plain: str = ""
        # 协商过程中发生的降级说明。**必须被上层消费**（写进报表/日志），
        # 否则"网关不支持 json_object"这件事就只剩一个看不见的默认值。
        self.json_warnings: list[str] = []
        # 工具调用协议协商结果（"" 未试过 / "native" 原生 tools / "json_fallback" JSON 降级）
        self.tools_mode: str = ""
        # 思考档位协商结果（None 未降级 / "" 已学习网关不支持 / "high" 等已降档）
        self.reasoning_effort_override: str | None = None
        # 线程隔离记录最近一次请求的实测 token 用量，供上层遥测使用
        self._tls = threading.local()

    def last_call_usage(self) -> tuple[int, int, int]:
        """返回当前线程最近一次成功调用的 `(prompt_tokens, completion_tokens, cached_tokens)`。"""
        val = getattr(self._tls, "last_usage", None)
        if isinstance(val, tuple) and len(val) == 3:
            return int(val[0]), int(val[1]), int(val[2])
        return 0, 0, 0

    def _emit(self, ev: UsageEvent) -> None:
        if self.on_usage is None:
            return
        try:
            self.on_usage(ev)
        except Exception:  # noqa: BLE001 - 统计失败不能影响翻译
            pass

    def available(self) -> bool:
        return True

    def chat(
        self,
        messages: Sequence[dict],
        *,
        json_mode: bool = False,
        json_schema: dict | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        raise NotImplementedError

    def chat_json(
        self, messages: Sequence[dict], *, json_schema: dict | None = None, **kw: Any
    ) -> Any:
        return extract_json(
            self.chat(messages, json_mode=True, json_schema=json_schema, **kw)
        )

    def chat_tools(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        force_json_protocol: bool = False,
    ) -> ToolTurn:
        """带工具调用的对话轮次。默认走 JSON 降级协议，OpenAICompatLLM 优先走原生 tools。"""
        if not tools:
            txt = self.chat(messages, temperature=temperature, max_tokens=max_tokens)
            return ToolTurn(content=txt, tool_calls=[], protocol="native")
        return _chat_tools_via_json(
            self, messages, tools, temperature=temperature, max_tokens=max_tokens
        )

    def map_concurrent(
        self,
        items: Iterable[Any],
        fn: Callable[[Any], Any],
        *,
        concurrency: int = 4,
        on_done: Callable[[int, int], None] | None = None,
    ) -> list[Any]:
        """保序并发。异常按位置返回 Exception，由调用方决定如何处理。

        注意：`contextvars` **不会**自动传播到新线程。这里显式
        `copy_context()` 再 `run`，否则上层用来标记「当前任务」的
        ContextVar（成本归因靠它）在子线程里会读到默认值，
        用量就全部挂到空 job_id 上。

        `on_done(已完成数, 总数)` 每完成一项回调一次：9000 条校对要跑几十批，
        没有进度输出时人和 Agent 都分不清「在跑」还是「挂了」（真实踩过：
        一次全量校对静默 20 分钟，被当成卡死中断）。
        """
        items = list(items)
        if not items:
            return []
        results: list[Any] = [None] * len(items)
        # 必须在**主线程**复制上下文：worker 线程里 copy_context() 复制到的是
        # 它自己的空上下文。每个任务一份，避免同一个 Context 被多线程同时 enter。
        contexts = [contextvars.copy_context() for _ in items]

        def worker(idx: int, item: Any) -> None:
            try:
                results[idx] = contexts[idx].run(fn, item)
            except Exception as exc:  # noqa: BLE001 - 单条失败不拖垮整批
                results[idx] = exc

        total = len(items)
        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            futures = [pool.submit(worker, i, it) for i, it in enumerate(items)]
            for done, f in enumerate(futures, start=1):
                f.result()
                if on_done is not None:
                    on_done(done, total)
        return results


# 单次 HTTP 响应体最大允许字节数（2 MiB）：正常 40 条译文 JSON 仅数 KB 到数十 KB，
# 防止网关异常保活持续吐空白字符或无限输出导致请求长期挂死与内存膨胀
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class OpenAICompatLLM(BaseLLM):
    name = "openai-compat"

    def __init__(self, cfg: LLMCfg):
        super().__init__()
        self.cfg = cfg
        # 源级自定义头先铺，`Authorization` / `Content-Type` 最后写：
        # 自定义头可以让网关加标识、换 header 名，但不应该悄悄顶掉我们自己的密钥。
        headers = {k: str(v) for k, v in (cfg.headers or {}).items()}
        headers["Authorization"] = f"Bearer {cfg.api_key}"
        headers["Content-Type"] = "application/json"
        conc = max(1, int(cfg.concurrency or 4))
        base_timeout = max(1.0, float(cfg.timeout or 120.0))
        limits = httpx.Limits(
            max_connections=max(20, conc * 4),
            max_keepalive_connections=max(10, conc * 2),
        )
        timeout = httpx.Timeout(
            connect=min(30.0, base_timeout),
            read=base_timeout,
            write=min(30.0, base_timeout),
            pool=min(30.0, base_timeout),
        )
        self._client = httpx.Client(
            base_url=cfg.base_url.rstrip("/"),
            timeout=timeout,
            limits=limits,
            headers=headers,
            # 留空 = 直连。设置页填了代理就必须真的走代理：
            # 只把值存下来、连接时不用，等于「代理已配置」是 UI 幻觉。
            proxy=(cfg.proxy or None),
        )

    def available(self) -> bool:
        return bool(self.cfg.api_key)

    def close(self) -> None:
        self._client.close()

    def chat(
        self,
        messages: Sequence[dict],
        *,
        json_mode: bool = False,
        json_schema: dict | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        base: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": list(messages),
            "temperature": self.cfg.temperature if temperature is None else temperature,
        }
        mt = max_tokens if max_tokens is not None else (self.cfg.max_tokens or 0)
        if mt:
            base["max_tokens"] = mt
        # 模型级自定义参数最后合并，允许覆盖上面的默认值
        if self.cfg.extra_params:
            base.update(self.cfg.extra_params)

        # 用户自己在 `extra_params` 里写了 response_format → 那是他的明确选择，
        # 协商一律让路（否则"配置了但不生效"比没有这个开关更糟）。
        manual_rf = "response_format" in (self.cfg.extra_params or {})
        attempts = ("",) if manual_rf else self._json_attempts(json_mode, json_schema)
        for i, kind in enumerate(attempts):
            body = dict(base)
            rf = self._response_format(kind, json_schema)
            if rf is not None:
                body["response_format"] = rf
            try:
                out = self._post(body)
            except _ResponseFormatRejected as rej:
                nxt = attempts[i + 1] if i + 1 < len(attempts) else ""
                if i + 1 >= len(attempts):
                    # 没有下一档可退：报错，绝不"降级成假装成功"
                    raise LLMError(
                        f"网关拒绝了所有 response_format 传法（最后一档 {kind or '无'}）：{rej.detail}"
                    ) from None
                self._note_downgrade(kind, nxt, rej.detail, bool(json_schema))
                continue
            if json_mode and kind:
                self._remember_kind(kind, bool(json_schema))
            return out
        raise LLMError("模型调用失败：response_format 协商没有可用方案")

    # 网关对 response_format 的支持不一致（实测：某中转站只认 json_schema，
    # 且强制 strict:true，给 json_object 直接回 400）。协商逻辑只在这里，
    # 别处不要再判断"这个网关支持什么"。
    _AUTO_LADDER = ("object", "none")
    _AUTO_LADDER_SCHEMA = ("object", "schema", "none")

    def _remember_kind(self, kind: str, has_schema: bool) -> None:
        if has_schema:
            self.json_kind_schema = kind
        else:
            self.json_kind_plain = kind

    def _json_attempts(self, json_mode: bool, json_schema: dict | None) -> tuple[str, ...]:
        """本次调用依次尝试的 response_format 传法。"""
        if not json_mode or self.cfg.json_mode == "off":
            return ("",)
        has_schema = bool(json_schema)
        want = self.cfg.json_mode
        if want == "object":
            return ("object",)
        if want == "schema":
            if has_schema:
                return ("schema",)
            # 配了 schema 但调用点没给 —— 说清楚，不要静默退成 object
            note = "llm.json_mode=schema，但这个调用点没有提供 json_schema，已按 json_object 处理"
            with self._lock:
                if note not in self.json_warnings:
                    self.json_warnings.append(note)
            return ("object",)
        ladder = self._AUTO_LADDER_SCHEMA if has_schema else self._AUTO_LADDER
        learned = self.json_kind_schema if has_schema else self.json_kind_plain
        # 已经协商出结果：直接从那一档开始，不必每批都先撞一次 400
        if learned and learned in ladder:
            return ladder[ladder.index(learned) :]
        return ladder

    def _note_downgrade(self, kind: str, nxt: str, detail: str, has_schema: bool) -> None:
        self._remember_kind(nxt, has_schema)
        # 提示里用协议里的真名（json_object / json_schema），别用内部档位名：
        # 用户会拿这句话去搜文档、去问网关方。
        wire = {"object": "json_object", "schema": "json_schema", "none": "无", "": "无"}
        target = {
            "object": "json_object",
            "schema": "json_schema(strict)",
            "none": "不传 response_format（仅靠提示词约束 JSON）",
            "": "不传 response_format（仅靠提示词约束 JSON）",
        }.get(nxt, nxt)
        note = f"网关不接受 response_format={wire.get(kind, kind)}（{detail[:120]}），已改用 {target}"
        with self._lock:
            if note not in self.json_warnings:
                self.json_warnings.append(note)

    @staticmethod
    def _response_format(kind: str, schema: dict | None) -> dict | None:
        if kind == "object":
            return {"type": "json_object"}
        if kind == "schema":
            # strict:true 是硬要求，缺它网关直接 400（实测）
            return {
                "type": "json_schema",
                "json_schema": {"name": "payload", "strict": True, "schema": schema},
            }
        return None

    def chat_tools(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        force_json_protocol: bool = False,
    ) -> ToolTurn:
        """原生 OpenAI tools 优先；若网关拒绝或静默丢弃 tools 参数则记忆降级为 JSON 动作协议。"""
        if not tools:
            txt = self.chat(messages, temperature=temperature, max_tokens=max_tokens)
            return ToolTurn(content=txt, tool_calls=[], protocol="native")
        if force_json_protocol or self.tools_mode == "json_fallback":
            return _chat_tools_via_json(
                self, messages, tools, temperature=temperature, max_tokens=max_tokens
            )
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": list(messages),
            "temperature": self.cfg.temperature if temperature is None else temperature,
            "tools": list(tools),
            "tool_choice": "auto",
        }
        mt = max_tokens if max_tokens is not None else (self.cfg.max_tokens or 0)
        if mt:
            body["max_tokens"] = mt
        if self.cfg.extra_params:
            for k, v in self.cfg.extra_params.items():
                if k != "response_format":
                    body[k] = v
        try:
            msg = self._post_with_effort_fallback(body, allow_tools_fallback=True)
        except _ToolsUnsupported as exc:
            self.tools_mode = "json_fallback"
            note = f"网关不支持原生 tools 参数（{exc.detail[:120]}），Agent 中台已自动切为 JSON 动作协议"
            with self._lock:
                if note not in self.json_warnings:
                    self.json_warnings.append(note)
            return _chat_tools_via_json(
                self, messages, tools, temperature=temperature, max_tokens=max_tokens
            )
        content = str(msg.get("content") or "")
        reasoning_content = str(msg.get("reasoning_content") or "")
        calls: list[ToolCall] = []
        raw_tcs = msg.get("tool_calls") or []
        if isinstance(raw_tcs, list):
            for idx, tc in enumerate(raw_tcs, 1):
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                name = str(fn.get("name") or "").strip()
                if not name:
                    continue
                raw_args = fn.get("arguments")
                args, err = _parse_tool_arguments(raw_args)
                extra_c = tc.get("extra_content") if isinstance(tc.get("extra_content"), dict) else None
                calls.append(
                    ToolCall(
                        id=str(tc.get("id") or f"call_{idx}"),
                        name=name,
                        arguments=args,
                        raw_arguments=raw_args if isinstance(raw_args, str) else json.dumps(raw_args or {}, ensure_ascii=False),
                        parse_error=err,
                        extra_content=extra_c,
                    )
                )
        if not calls and content:
            rec_calls, rec_clean = extract_leaked_tool_calls(content)
            if rec_calls:
                calls = rec_calls
                content = rec_clean
        has_unclosed_invoke = (not calls) and bool(_UNCLOSED_TOOL_MARKUP_RE.search(content or ""))
        cleaned_content, leaked_markup = strip_leaked_protocol_markup(content)
        if leaked_markup:
            content = cleaned_content
        anomaly = _detect_upstream_tool_anomaly(content) if not calls else ""
        if anomaly:
            self.tools_mode = "json_fallback"
            note = f"模型 {self.cfg.model}（{anomaly}），Agent 中台已自动切为 JSON 动作协议并重试"
            with self._lock:
                if note not in self.json_warnings:
                    self.json_warnings.append(note)
            return _chat_tools_via_json(
                self, messages, tools, temperature=temperature, max_tokens=max_tokens
            )
        if not calls and ((leaked_markup and (not content.strip() or len(content.strip()) < 40)) or has_unclosed_invoke):
            pt, ct, cached = self.last_call_usage()
            return ToolTurn(
                content="",
                tool_calls=[],
                protocol="native",
                raw_message=msg,
                reasoning_content=reasoning_content,
                malformed=True,
                malformed_reason="模型输出泄露了残缺的 DSML/工具调用控制标签",
                prompt_tokens=pt,
                completion_tokens=ct,
                cached_tokens=cached,
            )
        if not calls and not content.strip():
            pt, ct, cached = self.last_call_usage()
            return ToolTurn(
                content="",
                tool_calls=[],
                protocol="native",
                raw_message=msg,
                reasoning_content=reasoning_content,
                malformed=True,
                malformed_reason="模型返回空内容且未调用工具",
                prompt_tokens=pt,
                completion_tokens=ct,
                cached_tokens=cached,
            )
        if calls:
            self.tools_mode = "native"
        pt, ct, cached = self.last_call_usage()
        return ToolTurn(
            content=content,
            tool_calls=calls,
            protocol="native",
            raw_message=msg,
            reasoning_content=reasoning_content,
            prompt_tokens=pt,
            completion_tokens=ct,
            cached_tokens=cached,
        )

    def _post(self, body: dict[str, Any]) -> str:
        msg = self._post_with_effort_fallback(body, allow_tools_fallback=False)
        return str(msg.get("content") or "")

    def _reasoning_effort_attempts(self) -> tuple[str, ...]:
        """根据配置与已协商结果，给出本次尝试的 reasoning_effort 阶梯。"""
        with self._lock:
            learned = self.reasoning_effort_override
        if learned is not None:
            return ("",) if not learned else (learned, "")
        want = (self.cfg.reasoning_effort or "").strip().lower()
        if not want:
            return ("",)
        if want == "xhigh":
            return ("xhigh", "high", "")
        return (want, "")

    def _post_with_effort_fallback(
        self,
        body: dict[str, Any],
        *,
        allow_tools_fallback: bool = False,
    ) -> dict[str, Any]:
        """统一注入 reasoning_effort，并在网关明确 400/422 拒绝时显式降档/摘除并留痕告警。"""
        want = (self.cfg.reasoning_effort or "").strip().lower()
        if not want:
            return self._post_message(body, allow_tools_fallback=allow_tools_fallback)

        attempts = self._reasoning_effort_attempts()
        for i, eff in enumerate(attempts):
            req = dict(body)
            if eff:
                req["reasoning_effort"] = eff
            else:
                req.pop("reasoning_effort", None)
            try:
                return self._post_message(
                    req,
                    allow_tools_fallback=allow_tools_fallback,
                    allow_effort_fallback=bool(eff),
                )
            except _ReasoningEffortRejected as rej:
                nxt = attempts[i + 1] if i + 1 < len(attempts) else ""
                with self._lock:
                    self.reasoning_effort_override = nxt
                    target_desc = f"reasoning_effort={nxt}" if nxt else "不传 reasoning_effort（跟随模型默认）"
                    note = (
                        f"模型 {self.cfg.model} 所在网关不接受 reasoning_effort={eff}"
                        f"（{rej.detail[:120]}），已改为 {target_desc}"
                    )
                    if note not in self.json_warnings:
                        self.json_warnings.append(note)
                if i + 1 >= len(attempts):
                    raise LLMError(f"网关拒绝了 reasoning_effort 参数：{rej.detail}") from None
                continue
        raise LLMError("模型调用失败：reasoning_effort 协商没有可用方案")

    def _post_message(
        self,
        body: dict[str, Any],
        *,
        allow_tools_fallback: bool = False,
        allow_effort_fallback: bool = False,
    ) -> dict[str, Any]:
        self._tls.last_usage = (0, 0, 0)
        last: Exception | None = None
        t0 = time.monotonic()
        base_timeout = max(1.0, float(self.cfg.timeout or 120.0))
        # 单次请求总墙钟上限 + 整次调用（含重试）总预算：
        # 防止中转站持续发送空格保活（重置 socket read timer）或多次超长重试叠成 15~20 分钟
        attempt_wall_timeout = max(base_timeout * 1.5, base_timeout + 15.0)
        total_wall_budget = max(base_timeout * 2.5, attempt_wall_timeout + 30.0)
        for attempt in range(self.cfg.max_retries + 1):
            attempt_t0 = time.monotonic()
            if attempt > 0 and (attempt_t0 - t0) >= total_wall_budget:
                break
            try:
                with self._client.stream("POST", "/chat/completions", json=body) as resp:
                    status_code = resp.status_code
                    chunks: list[bytes] = []
                    total_bytes = 0
                    for part in resp.iter_bytes():
                        now_t = time.monotonic()
                        if now_t - attempt_t0 > attempt_wall_timeout or now_t - t0 > total_wall_budget:
                            raise httpx.ReadTimeout(
                                f"单次请求总耗时超过 {attempt_wall_timeout:.0f}s（疑似持续空字符保活）"
                            )
                        if not part:
                            continue
                        total_bytes += len(part)
                        if total_bytes > MAX_RESPONSE_BYTES:
                            raise LLMError(
                                f"模型响应体超过 {MAX_RESPONSE_BYTES // 1024}KB 上限（疑似异常保活或输出失控）"
                            )
                        chunks.append(part)
                    raw_text = b"".join(chunks).decode("utf-8", errors="replace")
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                # 用基类收：PoolTimeout / ConnectTimeout / ReadError 都是最典型的
                # 瞬时错误（恰恰最该重试），以前只写了 3 个子类，其余以裸 httpx
                # 异常穿透，`max_retries` 完全不生效，报错也只有 "PoolTimeout"。
                last = exc
                if attempt < self.cfg.max_retries and (time.monotonic() - t0) < total_wall_budget:
                    time.sleep(min(2 ** attempt, 20))
                    continue
                break

            if status_code in (429, 500, 502, 503, 504):
                last = LLMError(f"HTTP {status_code}: {raw_text[:200]}")
                # 最后一轮或已超总墙钟预算就不必再睡 20s，直接退出释放槽位
                if attempt < self.cfg.max_retries and (time.monotonic() - t0) < total_wall_budget:
                    time.sleep(min(2 ** attempt, 20))
                    continue
                break
            if status_code >= 400:
                text = raw_text[:300]
                # 只有"网关明确拒绝 response_format"才降档：限定请求体参数相关的
                # 4xx，并且要真的提到这个字段。放宽会让鉴权失败/模型不存在也
                # 被当成"换个传法就能好"，最后报一个与真实原因无关的错误。
                if status_code in (400, 422) and "response_format" in text:
                    raise _ResponseFormatRejected(f"HTTP {status_code}: {text}") from None
                if allow_effort_fallback and status_code in (400, 422):
                    low_eff = text.lower()
                    if "reasoning_effort" in low_eff or (
                        "reasoning" in low_eff
                        and any(
                            k in low_eff
                            for k in (
                                "unsupported", "invalid", "unknown", "unrecognized",
                                "extra", "not allowed", "not supported", "enum",
                            )
                        )
                    ):
                        raise _ReasoningEffortRejected(f"HTTP {status_code}: {text}") from None
                if allow_tools_fallback and status_code in (400, 422):
                    low = text.lower()
                    if any(k in low for k in ("tool", "function", "tool_choice")):
                        raise _ToolsUnsupported(f"HTTP {status_code}: {text}") from None
                raise LLMError(f"HTTP {status_code}: {text}")

            try:
                data = json.loads(raw_text)
            except ValueError as exc:
                # 网关回 200 + HTML（登录页/错误页）时，裸 JSONDecodeError 会绕过
                # 所有 LLMError 分类，上层只能看到 "Expecting value"
                raise LLMError(
                    "模型接口返回的不是 JSON（API 地址可能填错，或请求被网关拦截）："
                    + raw_text[:200].replace("\n", " ")
                ) from exc
            if not isinstance(data, dict):
                raise LLMError(f"响应结构异常: {str(data)[:200]}")
            choice = (data.get("choices") or [{}])[0]
            if not isinstance(choice, dict):
                raise LLMError(f"响应结构异常: {str(data)[:200]}")
            usage = data.get("usage") or {}
            prompt_t = int(usage.get("prompt_tokens", 0) or 0)
            completion_t = int(usage.get("completion_tokens", 0) or 0)
            cached_t = int(
                (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0
            )
            finish = choice.get("finish_reason")
            with self._lock:
                self.usage.add(
                    Usage(
                        prompt_tokens=prompt_t,
                        completion_tokens=completion_t,
                        calls=1,
                        cached_tokens=cached_t,
                    )
                )
            # 被截断 / 被内容过滤的回答不能当成功：截断的 JSON 会解析失败、
            # 截断的译文会少半句，而统计里显示 100% 成功率，没人查得出原因。
            if finish in ("length", "content_filter"):
                self._emit(
                    UsageEvent(
                        model=self.cfg.model,
                        prompt_tokens=prompt_t,
                        completion_tokens=completion_t,
                        cached_tokens=cached_t,
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        ok=False,
                    )
                )
                raise LLMError(
                    f"模型输出不完整（finish_reason={finish}）："
                    f"{str(choice.get('message', {}))[:160]}"
                )
            self._tls.last_usage = (prompt_t, completion_t, cached_t)
            self._emit(
                UsageEvent(
                    model=self.cfg.model,
                    prompt_tokens=prompt_t,
                    completion_tokens=completion_t,
                    cached_tokens=cached_t,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                )
            )
            message = choice.get("message") or {}
            if not isinstance(message, dict):
                raise LLMError(f"响应结构异常: {str(data)[:200]}")
            return message

        raise LLMError(f"LLM 重试耗尽: {last}")


class LLMNotConfigured(LLMError):
    """未配置模型 API。这是配置错误，不是运行时故障，调用方应直接暴露给用户。"""


class UnavailableLLM(BaseLLM):
    """占位实现：没有可用的 provider/model 时用它，任何调用都明确报错。

    刻意不提供「无 key 也能跑」的降级——那种产出没有意义，
    还会让人误以为翻译在正常工作。

    `message` 允许调用方给出**具体原因**（路由指向的模型被停用、源停用、
    目标不存在）。默认文案只说「尚未配置」，那在「配了但配坏了」的场景里
    是假话：用户会去重填一遍本来就在的 Key。
    """

    name = "unavailable"

    DEFAULT_MESSAGE = "尚未配置模型 API。请到「模型」页填写 API 地址、模型名与 API Key 后再执行任务。"

    def __init__(self, message: str = "") -> None:
        super().__init__()
        self.message = message or self.DEFAULT_MESSAGE

    def available(self) -> bool:
        return False

    def chat(
        self,
        messages,
        *,
        json_mode=False,
        json_schema: dict | None = None,
        temperature=None,
        max_tokens=None,
    ) -> str:
        raise LLMNotConfigured(self.message)

    def chat_json(self, messages, **kw):
        raise LLMNotConfigured(self.message)

    def chat_tools(self, messages, tools, **kw):
        raise LLMNotConfigured(self.message)


class FallbackLLM(BaseLLM):
    """按顺序尝试的模型链：**主模型运行时失败**才切下一个。

    与「隐式回退」的区别（这条区别就是它存在的理由）：
    - 主模型本身配不好（源停用 / 没 Key / 模型停用 / 目标被删）时**不进链**，
      照旧明确报错 —— 那是「配置错了」，不是「临时故障」；
    - 只有主模型真的跑失败（超时 / 429 / 5xx / 坏响应）才切，且**每次都上报**
      （`on_switch`），因为「跑的是备用模型」必须出现在任务日志里。

    链由 `routing.fallback` 显式配置，不是代码里猜的默认值。

    用量记账不用管：每个子 `LLM` 自己的 `on_usage` 已由 `_build_llm` 挂好，
    切到谁就记谁；`usage.model` 记的是真实出力的模型。
    """

    name = "fallback"

    def __init__(
        self,
        items: Sequence[tuple[str, BaseLLM]],
        on_switch: Callable[[str, str, Exception], None] | None = None,
    ) -> None:
        super().__init__()
        # items = [(ref, llm)]，ref 形如 `pid::mid`，只用于日志与报表
        self.items = [(ref, llm) for ref, llm in items if llm is not None]
        self.on_switch = on_switch
        self.used: list[str] = []  # 真正出过力的 ref（第一项是主模型）
        # `name` 会被诊断输出（`ptz doctor`）打印，给链就别只写 "fallback"
        self.name = " → ".join(ref for ref, _ in self.items) or "fallback"

    def available(self) -> bool:
        return any(llm.available() for _, llm in self.items)

    def label(self) -> str:
        """链的可读描述，例如 `a::m1 → b::m2`。"""
        return " → ".join(ref for ref, _ in self.items)

    def chat(
        self,
        messages: Sequence[dict],
        *,
        json_mode: bool = False,
        json_schema: dict | None = None,
        temperature: float | None = None,
        max_tokens: float | None = None,
    ) -> str:
        return self._run(
            "chat",
            messages,
            json_mode=json_mode,
            json_schema=json_schema,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    def chat_json(
        self, messages: Sequence[dict], *, json_schema: dict | None = None, **kw: Any
    ) -> Any:
        return self._run("chat_json", messages, json_schema=json_schema, **kw)

    def chat_tools(
        self,
        messages: Sequence[dict[str, Any]],
        tools: Sequence[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        force_json_protocol: bool = False,
    ) -> ToolTurn:
        return self._run(
            "chat_tools",
            messages,
            tools,
            temperature=temperature,
            max_tokens=max_tokens,
            force_json_protocol=force_json_protocol,
        )

    def _run(self, meth: str, *args: Any, **kwargs: Any) -> Any:
        last: Exception | None = None
        fails: list[str] = []
        for idx, (ref, llm) in enumerate(self.items):
            try:
                out = getattr(llm, meth)(*args, **kwargs)
            except LLMNotConfigured:
                # 配置类错误：换一个模型也救不了，直接暴露给用户
                raise
            except LLMError as exc:
                last = exc
                fails.append(f"{ref}: {type(exc).__name__}: {str(exc)[:120]}")
                if idx + 1 < len(self.items) and self.on_switch is not None:
                    self.on_switch(ref, self.items[idx + 1][0], exc)
                continue
            with self._lock:
                if ref not in self.used:
                    self.used.append(ref)
            self._tls.last_usage = llm.last_call_usage()
            self._sync_warnings()
            return out
        self._sync_warnings()
        if last is None:  # 空链（构造时就该被拦住，这里兜住类型）
            raise LLMNotConfigured("回退链上没有可用模型。")
        # 最终抛的是**最后一个**错误，但排障需要知道前面谁先挂的 ——
        # 用 add_note 附加而不是改写文本，异常类型与消息保持原样。
        last.add_note("回退链各段失败：" + " | ".join(fails))
        raise last

    def _sync_warnings(self) -> None:
        """把子模型的 json 协商说明汇总到自身。

        `pipeline` 用 `getattr(llm, "json_warnings", [])` 读，读的是**包装对象**
        的属性；不汇总就会把「网关不支持 json_object」这条降级说明吞掉。
        """
        with self._lock:
            merged: list[str] = list(self.json_warnings)
            for _, llm in self.items:
                for note in getattr(llm, "json_warnings", []) or []:
                    if note not in merged:
                        merged.append(note)
            self.json_warnings = merged


def build_llm(cfg: LLMCfg) -> BaseLLM:
    """有 key 用真模型，没 key 返回占位实现（调用即报错）。"""
    if not cfg.api_key:
        return UnavailableLLM()
    return OpenAICompatLLM(cfg)
