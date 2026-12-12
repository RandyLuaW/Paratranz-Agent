"""Agent 中台上下文工程与会话卫生引擎。

借鉴成熟 Harness（Codex / Claude Code / DeepSeek Harness / Zcode / Antigravity）的核心实践：
1. **Artifact 卸载**：超长工具输出原样落盘到 `<state_dir>/hub_artifacts/<session_id>/`，
   对话上下文仅保留紧凑预览与 `_artifact_id`，模型可用 `read_tool_artifact` 按行回看；
2. **Tier 1 微压缩（Micro-Compaction）**：发送给模型前，仅保留最近 N 条工具返回全文，
   更早的历史工具结果就地折叠为结构化摘要存根（SQLite 中的 UI 原文保持完整）；
3. **Tier 2 滚动摘要压缩（Auto / Manual Compaction）**：达到软阈值或用户手动触发时，
   将较早轮次压缩并滚动合并进 `hub_sessions.summary`，记录 `compacted_until_id`；
   模型不可用时自动回落确定性抽取摘要，永不静默丢史；
4. **结构化任务计划（Task Plan）**：跨轮次、跨压缩、跨重启持久化的任务状态板，
   确保用户说「继续」时模型明确知道原始目标、已完成步骤与下一步动作；
5. **序列卫生与硬不变量（Hard Invariants）**：
   - 严格保证 `assistant.tool_calls` 与 `role=tool` 1:1 配对（缺失自动补取消存根、孤立剔除）；
   - 过滤 `exclude_from_llm=True` 的残缺/异常消息，避免坏输出滚雪球污染后续轮次；
   - **绝不丢弃当前轮 `user` 消息，绝不向模型发送不含任何 `user` 消息的畸形请求**。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ...llm import strip_leaked_protocol_markup

# 大工具输出落盘阈值（超过后存 Artifact，上下文只留截断预览 + artifact 指针）
ARTIFACT_THRESHOLD_CHARS = 24_000
# Tier 1 微压缩保留最近工具返回全文条数
KEEP_RECENT_TOOL_RESULTS = 10
# 低于该长度的旧工具返回不压缩（避免存根比原文还长）
MICRO_COMPACT_MIN_CHARS = 480
# 中英混排估算字符/Token 比（接口未返回实测 prompt_tokens 时的兜底估算）
EST_CHARS_PER_TOKEN = 3.2
# 默认模型上下文窗口（模型页未填 context_window 且无法从名称推断时的现代基线）
DEFAULT_CONTEXT_WINDOW_TOKENS = 128_000
# 自动滚动压缩软阈值占比（默认占当前模型窗口 75%，硬保护上限 90%）
SOFT_COMPACT_RATIO = 0.75
HARD_WINDOW_RATIO = 0.90
# Tier 2 滚动自动压缩默认软阈值（128K × 75% = 96K tok；模型配了更大窗口时按真实窗口动态放开）
SOFT_COMPACT_CHARS = int(DEFAULT_CONTEXT_WINDOW_TOKENS * SOFT_COMPACT_RATIO * EST_CHARS_PER_TOKEN)
_DEFAULT_SOFT_COMPACT_CHARS = SOFT_COMPACT_CHARS
SOFT_COMPACT_MESSAGES = 120
# 兜底硬字符上限（128K × 90% ≈ 115K tok；动态窗口更大时按真实窗口 90% 放开）
HARD_WINDOW_CHARS = int(DEFAULT_CONTEXT_WINDOW_TOKENS * HARD_WINDOW_RATIO * EST_CHARS_PER_TOKEN)
_DEFAULT_HARD_WINDOW_CHARS = HARD_WINDOW_CHARS
# 单条工具返回在极端紧急压缩下的保底截断上限
_EMERGENCY_TOOL_CHARS = 2400

_EXPLICIT_WINDOW_RE = re.compile(r"(?:^|[-_/@:\s])(\d+(?:\.\d+)?)\s*([mk])(?:$|[-_/@:\s])", re.I)


def infer_model_context_window(model_id: str = "", configured_window: int = 0) -> tuple[int, str]:
    """解析当前模型生效的上下文窗口（tokens）与来源（model_cfg / inferred / default）。

    优先级：
    1. 模型页用户显式填写的 `context_window`（> 0 时严格尊重，如 128000 / 200000 / 1000000）；
    2. 模型 ID 中显式标注的窗口后缀（如 `-1m` / `-256k` / `-128k`）；
    3. 常见主流模型家族的已知窗口基线；
    4. 未知模型回落现代通用基线 `128,000` tokens。
    """
    if configured_window and int(configured_window) > 0:
        return max(4096, int(configured_window)), "model_cfg"
    mid = (model_id or "").strip().lower()
    if not mid:
        return DEFAULT_CONTEXT_WINDOW_TOKENS, "default"
    m = _EXPLICIT_WINDOW_RE.search(mid)
    if m:
        num = float(m.group(1))
        unit = m.group(2).lower()
        toks = int(num * (1_000_000 if unit == "m" else 1_000))
        if 4096 <= toks <= 10_000_000:
            return toks, "inferred"
    if "gemini" in mid or "gpt-4.1" in mid:
        return 1_000_000, "inferred"
    if any(k in mid for k in ("gpt-5", "o3", "o4")):
        return 400_000, "inferred"
    if "claude" in mid:
        return 200_000, "inferred"
    if any(k in mid for k in ("deepseek", "qwen", "kimi", "glm-4", "glm-5", "minimax", "gpt-4o")):
        return 128_000, "inferred"
    return DEFAULT_CONTEXT_WINDOW_TOKENS, "default"

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")
_VALID_PLAN_STATUSES = ("pending", "in_progress", "completed", "blocked")

COMPACT_SYSTEM_PROMPT = """你是 Agent 中台的上下文压缩与交接记录员。
请把给定的较早对话历史与（可选的）已有历史摘要合并，产出一份高信息密度、可直接用于续作任务的中文交接摘要。

必须严格按以下 Markdown 结构输出（禁止编造历史中不存在的路径、数字或结论）：
### 1. 用户原始目标与硬约束
- 简述用户的核心任务意图、目标游戏/项目与明确要求。

### 2. 已查证的关键事实与文件路径
- 列出已读取/核实的关键文件绝对或相对路径、数据结构、平台进度、提取器信息、发现的缺口或根因。

### 3. 已完成的操作与产物
- 列出已执行的修改、命令、任务 ID、补丁/备份 ID 或审批结论（无则写「尚无写操作，处于调研阶段」）。

### 4. 当前进度与明确下一步
- 清晰说明中断前进行到哪一步、待解决的问题以及继续执行时应立刻推进的下一步。

要求：精炼、保留具体路径/ID/数字，总长度控制在 2500 字以内。"""


def _safe_token(raw: str, prefix: str = "id") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (raw or "").strip()).strip("._")
    if not cleaned:
        cleaned = f"{prefix}_{uuid.uuid4().hex[:8]}"
    return cleaned[:96]


class ArtifactStore:
    """会话级大工具输出落盘仓库（统一过 redactor 脱敏，防路径穿越）。"""

    def __init__(
        self,
        state_dir: Path,
        *,
        redactor: Callable[[str], str] | None = None,
    ) -> None:
        self.root = (Path(state_dir) / "hub_artifacts").resolve()
        self._redact = redactor
        self._lock = threading.RLock()

    def _clean(self, text: str) -> str:
        if not text or self._redact is None:
            return text or ""
        return self._redact(text)

    def _session_dir(self, session_id: str) -> Path:
        sid = _safe_token(session_id, "sess")
        d = (self.root / sid).resolve()
        if not d.is_relative_to(self.root):
            raise ValueError("非法会话标识")
        return d

    def save(
        self,
        session_id: str,
        *,
        call_id: str,
        tool_name: str,
        content: str,
    ) -> dict[str, Any]:
        clean = self._clean(content or "")
        sdir = self._session_dir(session_id)
        aid = f"{_safe_token(tool_name, 'tool')[:32]}_{_safe_token(call_id, 'call')[:28]}_{uuid.uuid4().hex[:6]}"
        target = (sdir / f"{aid}.txt").resolve()
        if not target.is_relative_to(sdir):
            raise ValueError("非法 Artifact 路径")
        with self._lock:
            sdir.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".art-", suffix=".tmp", dir=str(sdir))
            tmp = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
                    fp.write(clean)
                os.replace(tmp, target)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
        total_lines = clean.count("\n") + (1 if clean else 0)
        return {
            "artifact_id": aid,
            "tool_name": tool_name,
            "total_chars": len(clean),
            "total_lines": total_lines,
        }

    def read_lines(
        self,
        session_id: str,
        artifact_id: str,
        *,
        start_line: int = 1,
        max_lines: int = 120,
        char_offset: int = 0,
    ) -> dict[str, Any]:
        aid = (artifact_id or "").strip()
        if not aid or not _SAFE_ID_RE.match(aid) or ".." in aid or "/" in aid or "\\" in aid:
            raise ValueError(f"非法 artifact_id：{artifact_id}")
        sdir = self._session_dir(session_id)
        target = (sdir / f"{aid}.txt").resolve()
        if not target.is_relative_to(sdir) or not target.is_file():
            raise FileNotFoundError(f"未找到工具输出归档：{aid}")
        raw = target.read_text(encoding="utf-8", errors="replace")
        lines = raw.splitlines()
        total = len(lines)
        start = max(1, int(start_line or 1))
        limit = max(1, min(400, int(max_lines or 120)))
        end = min(total, start + limit - 1)
        chunk = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
        full_slice = "\n".join(chunk)
        offset = max(0, int(char_offset or 0))
        slice_cap = 14_000
        sliced = full_slice[offset : offset + slice_cap]
        next_char_offset: int | None = None
        if offset + slice_cap < len(full_slice):
            next_char_offset = offset + slice_cap
            sliced += (
                f"\n... [当前行段过长已按字符切片；继续读取请传 start_line={start}, "
                f"max_lines={limit}, char_offset={next_char_offset}]"
            )
        return {
            "ok": True,
            "artifact_id": aid,
            "start_line": start,
            "end_line": end,
            "total_lines": total,
            "total_chars": len(raw),
            "char_offset": offset,
            "next_char_offset": next_char_offset,
            "next_line": end + 1 if end < total else None,
            "content": sliced,
        }

    def delete_session(self, session_id: str) -> None:
        try:
            sdir = self._session_dir(session_id)
        except ValueError:
            return
        with self._lock:
            if sdir.is_dir():
                shutil.rmtree(sdir, ignore_errors=True)


_ANCHOR_SCALAR_KEYS = (
    "path", "rel_path", "game_dir", "subdir", "extractor_id", "job_id",
    "tool", "status", "backup_id", "patch_id", "subagent_id", "role",
    "total", "count", "total_matched", "pending_count", "total_lines",
    "start_line", "end_line", "next_line", "truncated", "exit_code",
    "stdout_bytes", "stderr_bytes", "project_id", "error",
)


def _extract_anchor_meta(data: Any) -> dict[str, Any]:
    """从原始工具返回对象提取轻量关键锚点，确保截断/微压缩后不丢路径与状态。"""
    if not isinstance(data, dict):
        return {}
    anchors: dict[str, Any] = {}
    for key in _ANCHOR_SCALAR_KEYS:
        val = data.get(key)
        if val not in (None, ""):
            anchors[key] = val[:160] if isinstance(val, str) else val
    if isinstance(data.get("meta"), dict):
        mt = data["meta"]
        m_sub = {k: mt.get(k) for k in ("id", "name", "engine", "version") if mt.get(k)}
        if m_sub:
            anchors["meta"] = m_sub
    return anchors


def _format_artifact_text(data: Any, compact_text: str) -> str:
    """将归档全文格式化为易于按行号切片阅读的多行文本。"""
    try:
        pretty = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    except Exception:  # noqa: BLE001
        return compact_text
    if isinstance(data, dict):
        raw_sections: list[str] = []
        for k in ("content", "code", "stdout", "stderr", "diff"):
            v = data.get(k)
            if isinstance(v, str) and len(v) > 800 and "\n" in v:
                raw_sections.append(f"\n=== RAW FIELD: {k} ({len(v)} chars) ===\n{v}")
        if raw_sections:
            return pretty + "\n" + "\n".join(raw_sections)
    return pretty


def offload_tool_output(
    data: Any,
    *,
    artifact_store: ArtifactStore | None,
    session_id: str,
    call_id: str,
    tool_name: str,
    max_chars: int = ARTIFACT_THRESHOLD_CHARS,
) -> tuple[str, dict[str, Any]]:
    """序列化工具结果；若超长则将全文卸载到 ArtifactStore，上下文只留截断预览与句柄。"""
    text = json.dumps(data, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return text, {"raw_chars": len(text)}

    art_meta: dict[str, Any] = {"raw_chars": len(text), "truncated": True}
    anchors = _extract_anchor_meta(data)
    if anchors:
        art_meta["anchors"] = anchors
    hint = f"\n... [输出已截断，原始长度 {len(text)} 字符]"
    if artifact_store is not None and session_id:
        try:
            archive_body = _format_artifact_text(data, text)
            saved = artifact_store.save(
                session_id,
                call_id=call_id,
                tool_name=tool_name,
                content=archive_body,
            )
            aid = saved["artifact_id"]
            art_meta["artifact_id"] = aid
            art_meta["artifact_lines"] = saved["total_lines"]
            hint = (
                f"\n... [完整输出共 {len(text)} 字符 / {saved['total_lines']} 行已归档："
                f"artifact_id={aid}，需要查看后半部分请调用 read_tool_artifact(artifact_id='{aid}', start_line=1)]"
            )
        except Exception as exc:  # noqa: BLE001 - 归档失败不应阻断工具返回，但留痕不静默
            art_meta["archive_error"] = f"{type(exc).__name__}: {exc}"[:200]
    keep = max(400, max_chars - len(hint) - 16)
    return text[:keep] + hint, art_meta


def normalize_task_plan(
    steps: Any,
    *,
    goal: str = "",
    notes: str = "",
) -> dict[str, Any]:
    """标准化会话级结构化任务计划（类 Codex update_plan / Claude Code TodoWrite）。"""
    clean_steps: list[dict[str, str]] = []
    if isinstance(steps, list):
        for idx, item in enumerate(steps[:30], 1):
            if isinstance(item, str):
                title = item.strip()[:200]
                if not title:
                    continue
                clean_steps.append({
                    "id": f"s{idx}",
                    "title": title,
                    "status": "pending",
                    "detail": "",
                })
                continue
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("step") or item.get("content") or "").strip()[:200]
            if not title:
                continue
            st = str(item.get("status") or "pending").strip().lower()
            if st not in _VALID_PLAN_STATUSES:
                st = "pending"
            sid = str(item.get("id") or f"s{idx}").strip()[:32] or f"s{idx}"
            detail = str(item.get("detail") or item.get("note") or "").strip()[:240]
            clean_steps.append({
                "id": sid,
                "title": title,
                "status": st,
                "detail": detail,
            })
    return {
        "goal": str(goal or "").strip()[:400],
        "steps": clean_steps,
        "notes": str(notes or "").strip()[:800],
        "updated_at": time.time(),
    }


def format_task_plan_for_prompt(plan: Any) -> str:
    """把会话任务计划渲染为注入 System Prompt 的精炼状态块。"""
    if not isinstance(plan, dict):
        return ""
    goal = str(plan.get("goal") or "").strip()
    steps = plan.get("steps") if isinstance(plan.get("steps"), list) else []
    notes = str(plan.get("notes") or "").strip()
    if not goal and not steps and not notes:
        return ""
    marks = {
        "completed": "[x]",
        "in_progress": "[>]",
        "blocked": "[!]",
        "pending": "[ ]",
    }
    lines: list[str] = []
    if goal:
        lines.append(f"目标：{goal}")
    for st in steps:
        if not isinstance(st, dict):
            continue
        mark = marks.get(str(st.get("status") or "pending"), "[ ]")
        sid = str(st.get("id") or "")
        title = str(st.get("title") or "")
        detail = str(st.get("detail") or "")
        row = f"- {mark} ({sid}) {title}" if sid else f"- {mark} {title}"
        if detail:
            row += f" — {detail}"
        lines.append(row)
    if notes:
        lines.append(f"备注：{notes}")
    return "\n".join(lines)


def micro_compact_tool_content(
    tool_name: str,
    content: str,
    meta: dict[str, Any] | None = None,
) -> str:
    """Tier 1 微压缩：把较早的长工具返回折叠为高保真结构化存根（零 LLM 成本）。"""
    raw = content or ""
    if len(raw) <= MICRO_COMPACT_MIN_CHARS:
        return raw
    m = meta if isinstance(meta, dict) else {}
    aid = str(m.get("artifact_id") or "")
    ok_flag = m.get("ok")

    summary: dict[str, Any] = {
        "_compacted": True,
        "tool": tool_name or "tool",
        "orig_chars": int(m.get("raw_chars") or len(raw)),
    }
    if ok_flag is not None:
        summary["ok"] = bool(ok_flag)
    if aid:
        summary["artifact_id"] = aid

    # 尝试解析 JSON（即使被截断也能从开头提取关键元信息）
    parsed: Any = None
    try:
        parsed = json.loads(raw)
    except ValueError:
        parsed = None

    if isinstance(parsed, dict):
        if "ok" in parsed:
            summary["ok"] = bool(parsed["ok"])
        if parsed.get("error"):
            summary["error"] = str(parsed["error"])[:240]
        # 保留对定位与续作最关键的标量锚点
        for key in (
            "path", "rel_path", "game_dir", "subdir", "extractor_id", "job_id",
            "tool", "status", "backup_id", "patch_id", "subagent_id", "role",
            "total", "count", "total_matched", "pending_count", "total_lines",
            "start_line", "end_line", "next_line", "truncated", "exit_code",
            "stdout_bytes", "stderr_bytes", "project_id",
        ):
            if key in parsed and parsed[key] not in (None, ""):
                val = parsed[key]
                summary[key] = val[:160] if isinstance(val, str) else val
        if isinstance(parsed.get("project"), dict):
            pj = parsed["project"]
            summary["project"] = {k: pj.get(k) for k in ("id", "name", "game_version", "project_version") if pj.get(k) not in (None, "")}
        if isinstance(parsed.get("progress"), dict):
            summary["progress"] = parsed["progress"]
        if isinstance(parsed.get("meta"), dict):
            mt = parsed["meta"]
            summary["meta"] = {k: mt.get(k) for k in ("id", "name", "engine", "version") if mt.get(k)}
        if isinstance(parsed.get("conclusion"), str) and parsed["conclusion"]:
            summary["conclusion_preview"] = parsed["conclusion"][:360]
        # 列表字段保留数量 + 前几条关键名
        for list_key in ("entries", "files", "items", "extractors", "jobs", "matches", "dirs"):
            lv = parsed.get(list_key)
            if isinstance(lv, list):
                sample: list[str] = []
                for it in lv[:6]:
                    if isinstance(it, dict):
                        lbl = it.get("path") or it.get("name") or it.get("id") or it.get("key") or it.get("dir")
                        if lbl:
                            sample.append(str(lbl)[:64])
                    elif isinstance(it, str):
                        sample.append(it[:64])
                summary[f"{list_key}_count"] = len(lv)
                if sample:
                    summary[f"{list_key}_sample"] = sample
        if isinstance(parsed.get("content"), str) and parsed["content"]:
            head = parsed["content"].strip().splitlines()[:4]
            summary["content_head"] = "\n".join(head)[:260]
    else:
        # 截断 JSON 或纯文本：先回填卸载时保留的精确锚点，再补浅层正则抽取 + 开头可读预览
        saved_anchors = m.get("anchors")
        if isinstance(saved_anchors, dict):
            for ak, av in saved_anchors.items():
                if ak not in summary and av not in (None, ""):
                    summary[ak] = av
        for sk in ("path", "rel_path", "game_dir", "subdir", "extractor_id", "job_id", "error"):
            if sk not in summary:
                hit = re.search(rf'"{sk}"\s*:\s*"((?:\\.|[^"\\]){{1,160}})"', raw[:2000])
                if hit:
                    try:
                        summary[sk] = json.loads(f'"{hit.group(1)}"')
                    except ValueError:
                        summary[sk] = hit.group(1)
        head = raw[:280].replace("\r\n", "\n")
        summary["preview"] = head

    if aid:
        summary["hint"] = f"完整原文已归档，如需细节请调用 read_tool_artifact(artifact_id='{aid}')"
    else:
        summary["hint"] = "较早工具输出已微压缩以节省上下文；如需原文可按原路径重新读取"

    compact_str = json.dumps(summary, ensure_ascii=False, default=str)
    # 若存根反而比原文长，退回原文
    return compact_str if len(compact_str) < len(raw) else raw


def sanitize_conversation(raw_msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """清洗并修复对话序列，保证 100% 符合 OpenAI / DeepSeek / Claude 工具调用协议不变量。

    修复规则：
    1. 丢弃非 user/assistant/tool 及带 `meta.exclude_from_llm=True` 的污染消息；
    2. 遇到带 `tool_calls` 的 assistant 时，配对紧随其后的 `role=tool` 消息；
       缺失的 `tool_call_id` 自动补全一条合成中断存根，彻底杜绝 API 400；
    3. 任何未匹配到前置 `assistant.tool_calls` 的孤立 `role=tool` 一律丢弃；
    4. 丢弃空内容的普通 assistant 消息（无 content 且无 tool_calls）。
    """
    filtered = [
        m for m in raw_msgs
        if m.get("role") in ("user", "assistant", "tool")
        and not bool((m.get("meta") or {}).get("exclude_from_llm"))
    ]
    out: list[dict[str, Any]] = []
    i = 0
    n = len(filtered)
    while i < n:
        m = filtered[i]
        role = m["role"]
        if role == "user":
            out.append(dict(m))
            i += 1
            continue
        if role == "tool":
            # 孤立 tool 消息（前一条不是对应的 assistant tool_calls），直接丢弃
            i += 1
            continue
        # role == "assistant"
        tcs = m.get("tool_calls") if isinstance(m.get("tool_calls"), list) else []
        if not tcs:
            raw_c = str(m.get("content") or "")
            cleaned_c, leaked = strip_leaked_protocol_markup(raw_c)
            if cleaned_c.strip():
                copy_m = dict(m)
                if leaked:
                    copy_m["content"] = cleaned_c
                out.append(copy_m)
            i += 1
            continue

        # 收集紧随其后的连续 tool 消息
        expected_ids: list[tuple[str, str]] = []
        fixed_tcs: list[dict[str, Any]] = []
        for idx, tc in enumerate(tcs, 1):
            if not isinstance(tc, dict):
                continue
            tid = str(tc.get("id") or f"call_{m.get('id', 0)}_{idx}")
            tname = str(tc.get("name") or "tool")
            tc_copy = dict(tc)
            tc_copy["id"] = tid
            tc_copy["name"] = tname
            fixed_tcs.append(tc_copy)
            expected_ids.append((tid, tname))

        if not fixed_tcs:
            if (m.get("content") or "").strip():
                copy_m = dict(m)
                copy_m["tool_calls"] = []
                out.append(copy_m)
            i += 1
            continue

        j = i + 1
        by_id: dict[str, dict[str, Any]] = {}
        unmatched_tools: list[dict[str, Any]] = []
        expected_set = {tid for tid, _ in expected_ids}
        while j < n and filtered[j]["role"] == "tool":
            tm = filtered[j]
            tid = str(tm.get("tool_call_id") or "")
            if tid and tid in expected_set and tid not in by_id:
                by_id[tid] = dict(tm)
            else:
                unmatched_tools.append(dict(tm))
            j += 1

        am = dict(m)
        am["tool_calls"] = fixed_tcs
        out.append(am)

        for tid, tname in expected_ids:
            if tid in by_id:
                tm = by_id[tid]
                tm["tool_call_id"] = tid
                if not tm.get("tool_name"):
                    tm["tool_name"] = tname
                out.append(tm)
            elif unmatched_tools:
                # 兜底按顺序匹配旧数据中 tool_call_id 缺失的 tool 返回
                tm = unmatched_tools.pop(0)
                tm["tool_call_id"] = tid
                if not tm.get("tool_name"):
                    tm["tool_name"] = tname
                out.append(tm)
            else:
                # 中途停止/崩溃导致工具未执行完：补齐合成存根，保持序列协议合法
                out.append({
                    "id": -(int(m.get("id") or 0) * 100 + len(out)),
                    "role": "tool",
                    "tool_call_id": tid,
                    "tool_name": tname,
                    "content": json.dumps(
                        {
                            "ok": False,
                            "interrupted": True,
                            "note": "该工具调用因会话停止或服务中断未能完成，后续步骤请重新确认状态。",
                        },
                        ensure_ascii=False,
                    ),
                    "meta": {"ok": False, "synthetic": True},
                })
        i = j

    # 剥离最前面非 user 消息（绝不以孤立 assistant 开头）
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out


def _group_into_turns(conv: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """按用户消息切成完整轮次，每个轮次必定以 role=='user' 开头。"""
    turns: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    for m in conv:
        if m["role"] == "user":
            if cur:
                turns.append(cur)
            cur = [m]
        else:
            if not cur:
                continue
            cur.append(m)
    if cur:
        turns.append(cur)
    return turns


def _message_char_len(m: dict[str, Any]) -> int:
    total = len(str(m.get("content") or ""))
    tcs = m.get("tool_calls")
    if isinstance(tcs, list) and tcs:
        total += len(json.dumps(tcs, ensure_ascii=False, default=str))
    return total


@dataclass
class ContextStats:
    raw_chars: int = 0
    sent_chars: int = 0
    est_tokens: int = 0
    measured_prompt_tokens: int = 0
    display_tokens: int = 0
    tokens_measured: bool = False
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS
    window_source: str = "default"
    soft_budget_tokens: int = int(DEFAULT_CONTEXT_WINDOW_TOKENS * SOFT_COMPACT_RATIO)
    usage_ratio: float = 0.0
    window_ratio: float = 0.0
    total_messages: int = 0
    active_messages: int = 0
    micro_compacted_tools: int = 0
    dropped_old_turns: int = 0
    has_summary: bool = False
    summary_chars: int = 0
    compacted_until_id: int = 0
    needs_auto_compact: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "raw_chars": self.raw_chars,
            "sent_chars": self.sent_chars,
            "est_tokens": self.est_tokens,
            "measured_prompt_tokens": self.measured_prompt_tokens,
            "display_tokens": self.display_tokens,
            "tokens_measured": self.tokens_measured,
            "context_window_tokens": self.context_window_tokens,
            "window_source": self.window_source,
            "soft_budget_tokens": self.soft_budget_tokens,
            "usage_ratio": round(self.usage_ratio, 3),
            "window_ratio": round(self.window_ratio, 3),
            "total_messages": self.total_messages,
            "active_messages": self.active_messages,
            "micro_compacted_tools": self.micro_compacted_tools,
            "dropped_old_turns": self.dropped_old_turns,
            "has_summary": self.has_summary,
            "summary_chars": self.summary_chars,
            "compacted_until_id": self.compacted_until_id,
            "needs_auto_compact": self.needs_auto_compact,
        }


@dataclass
class ContextBuildResult:
    messages: list[dict[str, Any]] = field(default_factory=list)
    stats: ContextStats = field(default_factory=ContextStats)


def find_initial_user_goal(raw_msgs: list[dict[str, Any]]) -> str:
    """提取会话最初的用户任务目标（作为永不漂移的锚点）。"""
    for m in raw_msgs:
        if m.get("role") == "user":
            txt = (m.get("content") or "").strip()
            if txt:
                return txt[:600]
    return ""


def build_context_window(
    *,
    sess: dict[str, Any],
    raw_msgs: list[dict[str, Any]],
    system_prompt: str,
    keep_recent_tools: int | None = None,
    soft_compact_chars: int | None = None,
    hard_window_chars: int | None = None,
    context_window_tokens: int = 0,
    window_source: str = "default",
    require_user: bool = False,
) -> ContextBuildResult:
    """构建发送给 LLM 的最终 messages 数组与上下文健康度遥测。

    硬不变量保证：
    - 当 `require_user=True`（实际发往 LLM 时），只要 `raw_msgs` 中存在至少一条有效 `user` 消息，
      输出 `messages` 中必定包含至少一条 `user` 消息；
    - `assistant.tool_calls` 与 `role=tool` 永远 1:1 成对出现；
    - Tier 1 微压缩优先折叠旧工具返回，保留完整对话逻辑与用户指令。
    """
    eff_window_tokens = (
        max(4096, int(context_window_tokens))
        if context_window_tokens and int(context_window_tokens) > 0
        else DEFAULT_CONTEXT_WINDOW_TOKENS
    )
    eff_keep_tools = KEEP_RECENT_TOOL_RESULTS if keep_recent_tools is None else keep_recent_tools
    if soft_compact_chars is not None:
        eff_soft_chars = soft_compact_chars
    elif SOFT_COMPACT_CHARS != _DEFAULT_SOFT_COMPACT_CHARS:
        eff_soft_chars = SOFT_COMPACT_CHARS
    else:
        eff_soft_chars = int(eff_window_tokens * SOFT_COMPACT_RATIO * EST_CHARS_PER_TOKEN)

    if hard_window_chars is not None:
        eff_hard_chars = hard_window_chars
    elif HARD_WINDOW_CHARS != _DEFAULT_HARD_WINDOW_CHARS:
        eff_hard_chars = HARD_WINDOW_CHARS
    else:
        eff_hard_chars = max(
            eff_soft_chars + 16_000,
            int(eff_window_tokens * HARD_WINDOW_RATIO * EST_CHARS_PER_TOKEN),
        )
    extra = sess.get("extra") if isinstance(sess.get("extra"), dict) else {}
    summary = str(sess.get("summary") or "").strip()
    compacted_until_id = int(extra.get("compacted_until_id") or 0) if summary else 0

    # 若已有滚动摘要，只取摘要截止点之后的消息；
    # 若手动压缩了全部已完成轮次（空闲态下 sliced 为空），保持空窗口使遥测如实反映压缩收益；
    # 仅在 require_user=True（准备真正调用 LLM）且无 user 消息时兜底回退到最近一条 user。
    if compacted_until_id > 0:
        sliced = [m for m in raw_msgs if int(m.get("id") or 0) > compacted_until_id]
        if require_user and not any(m.get("role") == "user" for m in sliced):
            last_u_idx = -1
            for idx, m in enumerate(raw_msgs):
                if m.get("role") == "user":
                    last_u_idx = idx
            sliced = raw_msgs[last_u_idx:] if last_u_idx >= 0 else raw_msgs
    else:
        sliced = raw_msgs

    conv = sanitize_conversation(sliced)
    raw_chars = sum(_message_char_len(m) for m in conv)

    # Tier 1 微压缩：除最近 eff_keep_tools 条 tool 返回外，更早的长 tool 输出折叠为结构化存根
    tool_indices = [idx for idx, m in enumerate(conv) if m["role"] == "tool"]
    protected_tool_idx = set(tool_indices[-max(0, eff_keep_tools):]) if eff_keep_tools > 0 else set()
    micro_compacted = 0
    for idx in tool_indices:
        if idx in protected_tool_idx:
            continue
        m = conv[idx]
        orig = str(m.get("content") or "")
        compact = micro_compact_tool_content(
            str(m.get("tool_name") or "tool"),
            orig,
            m.get("meta") if isinstance(m.get("meta"), dict) else None,
        )
        if compact != orig:
            m["content"] = compact
            micro_compacted += 1

    # 按完整用户轮次做硬上限保护：绝不丢弃最后一轮（当前轮）
    turns = _group_into_turns(conv)
    dropped_old_turns = 0
    total_chars = sum(_message_char_len(m) for t in turns for m in t)

    while total_chars > eff_hard_chars and len(turns) > 1:
        dropped = turns.pop(0)
        total_chars -= sum(_message_char_len(m) for m in dropped)
        dropped_old_turns += 1

    # 若单个当前轮次本身仍超过硬上限（例如连续几十步大工具调用）：
    # 进一步微压缩该轮内较早的工具返回（仅保留最后 2 条全文），绝不删除 user 消息！
    if total_chars > eff_hard_chars and turns:
        cur_turn = turns[-1]
        cur_tool_idxs = [idx for idx, m in enumerate(cur_turn) if m["role"] == "tool"]
        keep_last_two = set(cur_tool_idxs[-2:])
        for idx in cur_tool_idxs:
            if idx in keep_last_two:
                continue
            m = cur_turn[idx]
            orig = str(m.get("content") or "")
            compact = micro_compact_tool_content(
                str(m.get("tool_name") or "tool"),
                orig,
                m.get("meta") if isinstance(m.get("meta"), dict) else None,
            )
            if compact != orig:
                m["content"] = compact
                micro_compacted += 1
        total_chars = sum(_message_char_len(m) for t in turns for m in t)

        # 极端兜底：如果单轮内最后几条工具依然过大，仅按单条硬截断 tool 文本，不动 user 与配对
        if total_chars > eff_hard_chars:
            for idx in cur_tool_idxs:
                if total_chars <= eff_hard_chars:
                    break
                m = cur_turn[idx]
                c = str(m.get("content") or "")
                if len(c) > _EMERGENCY_TOOL_CHARS:
                    trimmed = c[:_EMERGENCY_TOOL_CHARS] + "\n... [紧急上下文预算截断，请用 read_tool_artifact 或重新切片读取]"
                    total_chars -= (len(c) - len(trimmed))
                    m["content"] = trimmed

    final_conv = [m for t in turns for m in t]
    # 找到最后一条 user 在 final_conv 中的位置，用于决定是否回传 reasoning_content
    last_user_pos = -1
    for idx, m in enumerate(final_conv):
        if m["role"] == "user":
            last_user_pos = idx

    out: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for idx, m in enumerate(final_conv):
        role = m["role"]
        if role == "assistant" and m.get("tool_calls"):
            tc_list = []
            for tc in m["tool_calls"]:
                item_tc: dict[str, Any] = {
                    "id": tc.get("id") or f"call_{m.get('id', idx)}",
                    "type": "function",
                    "function": {
                        "name": tc.get("name") or "",
                        "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                    },
                }
                if isinstance(tc.get("extra_content"), dict) and tc["extra_content"]:
                    item_tc["extra_content"] = tc["extra_content"]
                tc_list.append(item_tc)
            msg_obj: dict[str, Any] = {
                "role": "assistant",
                "content": m.get("content") or "",
                "tool_calls": tc_list,
            }
            # 仅在当前用户轮次内的工具步回传 reasoning_content（兼容 DeepSeek Thinking Tool-Use 规范）
            if idx > last_user_pos:
                rc = str((m.get("meta") or {}).get("reasoning_content") or "")
                if rc:
                    msg_obj["reasoning_content"] = rc
            out.append(msg_obj)
        elif role == "tool":
            out.append({
                "role": "tool",
                "tool_call_id": m.get("tool_call_id") or "",
                "name": m.get("tool_name") or "tool",
                "content": m.get("content") or "",
            })
        else:
            out.append({"role": role, "content": m.get("content") or ""})

    sent_chars = len(system_prompt) + sum(_message_char_len(m) for m in final_conv)
    est_tokens = max(1, int(sent_chars / EST_CHARS_PER_TOKEN))
    soft_budget_tokens = max(1, int(eff_soft_chars / EST_CHARS_PER_TOKEN))

    # 优先用接口最近一次返回的真实 prompt_tokens（含增量修正），压缩切换后自动回落估算
    measured_prompt_tokens = 0
    display_tokens = est_tokens
    tokens_measured = False
    last_usage = extra.get("last_usage") if isinstance(extra.get("last_usage"), dict) else None
    if last_usage:
        lu_prompt = int(last_usage.get("prompt_tokens") or 0)
        lu_chars = int(last_usage.get("sent_chars") or 0)
        lu_until = int(last_usage.get("compacted_until_id") or 0)
        if lu_prompt > 0 and lu_chars > 0 and lu_until == compacted_until_id:
            measured_prompt_tokens = lu_prompt
            delta_chars = sent_chars - lu_chars
            if abs(delta_chars) <= max(4000, int(sent_chars * 0.6)):
                display_tokens = max(1, lu_prompt + int(delta_chars / EST_CHARS_PER_TOKEN))
                tokens_measured = True

    stats = ContextStats(
        raw_chars=raw_chars,
        sent_chars=sent_chars,
        est_tokens=est_tokens,
        measured_prompt_tokens=measured_prompt_tokens,
        display_tokens=display_tokens,
        tokens_measured=tokens_measured,
        context_window_tokens=eff_window_tokens,
        window_source=window_source or "default",
        soft_budget_tokens=soft_budget_tokens,
        usage_ratio=display_tokens / max(1, soft_budget_tokens),
        window_ratio=display_tokens / max(1, eff_window_tokens),
        total_messages=len(raw_msgs),
        active_messages=len(final_conv),
        micro_compacted_tools=micro_compacted,
        dropped_old_turns=dropped_old_turns,
        has_summary=bool(summary),
        summary_chars=len(summary),
        compacted_until_id=compacted_until_id,
        needs_auto_compact=(
            (
                display_tokens >= soft_budget_tokens
                or sent_chars >= eff_soft_chars
                or len(final_conv) >= SOFT_COMPACT_MESSAGES
            )
            and len(turns) >= 2
        ),
    )
    return ContextBuildResult(messages=out, stats=stats)


def _format_transcript_for_compaction(msgs: list[dict[str, Any]], max_chars: int = 40_000) -> str:
    """把待压缩的历史消息整理成高信噪比文本，交给压缩模型生成交接摘要。"""
    lines: list[str] = []
    used = 0
    for m in msgs:
        role = m.get("role")
        if role == "user":
            block = f"[用户] {(m.get('content') or '').strip()}"
        elif role == "assistant":
            parts: list[str] = []
            txt = (m.get("content") or "").strip()
            if txt:
                parts.append(txt[:1600])
            tcs = m.get("tool_calls") if isinstance(m.get("tool_calls"), list) else []
            if tcs:
                calls = ", ".join(
                    f"{tc.get('name', '')}({json.dumps(tc.get('arguments') or {}, ensure_ascii=False)[:180]})"
                    for tc in tcs if isinstance(tc, dict)
                )
                parts.append(f"调用工具: {calls}")
            block = "[助手] " + " | ".join(parts)
        elif role == "tool":
            stub = micro_compact_tool_content(
                str(m.get("tool_name") or "tool"),
                str(m.get("content") or ""),
                m.get("meta") if isinstance(m.get("meta"), dict) else None,
            )
            block = f"[工具:{m.get('tool_name') or 'tool'}] {stub[:800]}"
        else:
            continue
        if used + len(block) > max_chars:
            lines.append("... [更早片段因压缩预算已略过]")
            break
        lines.append(block)
        used += len(block) + 1
    return "\n".join(lines)


def deterministic_extract_summary(
    msgs: list[dict[str, Any]],
    *,
    previous_summary: str = "",
    plan: dict[str, Any] | None = None,
) -> str:
    """确定性兜底摘要：当压缩 LLM 失败或不可用时提取不丢失关键锚点的结构化交接摘要。"""
    users: list[str] = []
    tools_seen: list[str] = []
    assistants: list[str] = []
    for m in msgs:
        role = m.get("role")
        if role == "user":
            txt = (m.get("content") or "").strip()
            if txt:
                users.append(txt[:260])
        elif role == "tool":
            stub = micro_compact_tool_content(
                str(m.get("tool_name") or "tool"),
                str(m.get("content") or ""),
                m.get("meta") if isinstance(m.get("meta"), dict) else None,
            )
            tools_seen.append(f"- `{m.get('tool_name') or 'tool'}`: {stub[:220]}")
        elif role == "assistant":
            txt = (m.get("content") or "").strip()
            if txt:
                assistants.append(txt[:320])

    parts: list[str] = []
    if previous_summary.strip():
        parts.append("### 历史摘要延续\n" + previous_summary.strip()[:2400])
    if users:
        parts.append("### 1. 用户目标与指令\n" + "\n".join(f"- {u}" for u in users[:6]))
    if tools_seen:
        parts.append("### 2. 已执行的查证与操作\n" + "\n".join(tools_seen[-12:]))
    if assistants:
        parts.append("### 3. 阶段性结论\n" + "\n".join(f"- {a}" for a in assistants[-4:]))
    plan_txt = format_task_plan_for_prompt(plan)
    if plan_txt:
        parts.append("### 4. 任务计划快照\n" + plan_txt)
    return "\n\n".join(parts)[:6000]


def compact_conversation_history(
    *,
    sess: dict[str, Any],
    raw_msgs: list[dict[str, Any]],
    llm: Any | None,
    keep_recent_turns: int = 1,
    manual: bool = False,
) -> dict[str, Any] | None:
    """执行 Tier 2 滚动摘要压缩，返回 `{summary, compacted_until_id, compacted_count, method}`。

    若可压缩的旧消息不足则返回 `None`（不改动现状）。
    """
    extra = sess.get("extra") if isinstance(sess.get("extra"), dict) else {}
    prev_summary = str(sess.get("summary") or "").strip()
    prev_until = int(extra.get("compacted_until_id") or 0) if prev_summary else 0

    unsummarized = [m for m in raw_msgs if int(m.get("id") or 0) > prev_until]
    conv = sanitize_conversation(unsummarized)
    turns = _group_into_turns(conv)

    to_compact: list[dict[str, Any]] = []
    if len(turns) > keep_recent_turns:
        older_turns = turns[:-keep_recent_turns] if keep_recent_turns > 0 else turns
        to_compact = [m for t in older_turns for m in t]
    elif manual and len(turns) == 1 and len(turns[0]) >= 2:
        # 手动压缩单轮已完成对话：整轮打包进交接摘要（不切半截，避免残留尾部无 user 前导而在下轮丢失）
        t0 = turns[0]
        if t0[-1].get("role") == "assistant" and not t0[-1].get("tool_calls"):
            to_compact = list(t0)

    # 找到真实落库的最后一条正数消息 id 作为新截止点
    real_ids = [int(m.get("id") or 0) for m in to_compact if int(m.get("id") or 0) > 0]
    if not to_compact or not real_ids:
        return None
    new_until_id = max(real_ids)
    if new_until_id <= prev_until:
        return None

    plan = extra.get("task_plan") if isinstance(extra.get("task_plan"), dict) else None
    transcript = _format_transcript_for_compaction(to_compact)
    user_payload_parts: list[str] = []
    if prev_summary:
        user_payload_parts.append(f"[已有较早对话摘要]\n{prev_summary}")
    plan_txt = format_task_plan_for_prompt(plan)
    if plan_txt:
        user_payload_parts.append(f"[当前结构化任务计划]\n{plan_txt}")
    user_payload_parts.append(f"[新增待合并的对话记录（共 {len(to_compact)} 条）]\n{transcript}")
    user_payload = "\n\n".join(user_payload_parts)

    method = "llm"
    new_summary = ""
    if llm is not None and getattr(llm, "available", lambda: False)():
        try:
            new_summary = str(
                llm.chat(
                    [
                        {"role": "system", "content": COMPACT_SYSTEM_PROMPT},
                        {"role": "user", "content": user_payload},
                    ],
                    json_mode=False,
                    temperature=0.2,
                )
                or ""
            ).strip()
        except Exception:  # noqa: BLE001 - 压缩模型失败自动降级确定性摘要，不阻断对话
            new_summary = ""

    if len(new_summary) < 40:
        method = "deterministic"
        new_summary = deterministic_extract_summary(
            to_compact,
            previous_summary=prev_summary,
            plan=plan,
        )

    return {
        "summary": new_summary[:12_000],
        "compacted_until_id": new_until_id,
        "compacted_count": len(to_compact),
        "method": method,
    }
