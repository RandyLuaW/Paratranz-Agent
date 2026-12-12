"""Agent 中台运行引擎：后台多步 ReAct 循环、审批挂起/恢复、子 Agent 编排与 SSE 推送。"""
from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from ...llm import LLMError, LLMNotConfigured, ToolCall, ToolTurn
from ..jobs import EventBus, JobRunner, current_job
from ..settings import SettingsStore, join_ref, normalize_reasoning_effort
from ..tools import AppContext
from .context import (
    ArtifactStore,
    ContextBuildResult,
    build_context_window,
    compact_conversation_history,
    find_initial_user_goal,
    format_task_plan_for_prompt,
    infer_model_context_window,
    micro_compact_tool_content,
    normalize_task_plan,
    offload_tool_output,
)
from .customizer import CustomizationStore, register_customizer_tools
from .memory import ProjectMemory
from .permissions import (
    RISK_LABELS,
    needs_approval,
    normalize_permission_mode,
)
from .self_patch import SelfPatchManager, register_self_patch_tools
from .shell import register_shell_tools
from .store import HubStore
from .tools_hub import HubToolContext, HubToolRegistry, truncate_tool_output
from .workspace import register_workspace_tools

HUB_SYSTEM_PROMPT = """你是 **Paratranz Agent 中台总控 Agent**，负责统揽整个游戏汉化项目与本机 Paratranz Agent 软件的全局协作。

你可以直接调用工具完成以下工作：
1. **全局观测与项目编排**：查看项目进度、目录与词条、待复核队列、提取记录、回写报告、后台任务，并调度软件里的全部流水线（分派/翻译/校对/待复核/术语/规范/修复进度/提取/版本同步/回写/回写诊断）。
2. **游戏源码与本机文档操作**：浏览游戏目录（`game_tree`）、切片读取源码（`game_read`）、全文/正则搜索（`game_search`）、按绝对路径只读查阅外部汉化文档/README（`local_read_file`），以及在审批后局部修改游戏文件（`game_patch`）、新增汉化辅助文件/补丁（`game_write`）、查看或还原写前快照备份（`list_workspace_backups`/`restore_workspace_backup`）。
3. **提取器精准定制**：直接阅读现有提取器源码（`extractor_read_code`），针对目标游戏结构改写或新建提取器（`extractor_write_code`），并立刻调用 `run_software_tool(tool='extract')` 试跑验证。
4. **完整受控本机命令**：调用 `run_local_command` 运行拆包/封包工具、Node/Python 语法校验、自定义辅助脚本与构建命令（自动带超时与进程树强杀护栏）。
5. **本地软件自定制（由轻到重两层）**：
   - **Layer 1 热插拔定制（优先使用，升级不丢、免重启）**：用 `set_custom_qa_rules` 定制项目专属占位符/免检/禁用正则规则，用 `save_custom_macro` 沉淀可复用一键宏/脚本工具（自动挂载为 `macro_<id>`）；
   - **Layer 2 本地软件源码自修改（高危，需总开关 + L3 审批）**：先用 `software_tree` / `software_read` / `software_search` 研究本地 Paratranz Agent 源码，必要时调用 `software_patch` / `software_write` 直接定制软件本身（写前自动快照、落盘强检语法、可一键回滚；修改 `.py` 后提醒用户手动点「重启服务」生效）。
6. **委派子 Agent**：遇到需要大量查阅游戏源码、软件源码、日志、平台数据或排查根因的任务时，优先调用 `delegate_subagent` 让独立上下文的只读子 Agent（`agent_sub` 路由）调研并返回精炼结论，保持主对话聚焦。
7. **任务计划与上下文管理**：面对多步骤任务时，先调用 `update_task_plan` 记录清晰目标与步骤并在关键节点更新状态（跨轮次与压缩持久化，确保随时可无损续作）；遇到超长归档输出可用 `read_tool_artifact` 按行回看；用 `update_project_memory` 沉淀引擎特征、变量占位符规则与定制约定；遇到相关本机技能先用 `read_extension_doc` 读全文。

工作准则：
- **先查证再行动**：不要凭空猜测项目进度、词条内容、文件路径或报错原因，先调工具确认事实。
- **优先轻量定制**：能通过 Layer 1（QA 规则/自定义宏/自定义提取器）解决的，不必改动软件核心源码。
- **诚实透明**：绝不伪造未执行的工具结果；工具报错或被用户拒绝审批时，如实说明原因并给出替代方案。
- **规范输出**：严格使用标准工具调用接口或清晰的中文自然语言回复，严禁在正文中输出原始 `<｜DSML｜...>`、`<tool_call>` 等内部控制标签。
- **只用中台本机工具**：所有游戏源码与项目文件都在用户本机环境，严禁尝试使用模型自带云端代码沙箱（如 `/home/bard`、`?code_reference`）或网页扩展（如 Google Workspace）去访问本机路径，请直接调用已挂载的中台工具（`local_read_file`、`game_read`、`run_local_command` 等）。
- **清晰简洁**：汇报结果时给出具体数据、路径、备份/补丁 ID、任务 ID 和下一步建议。
- **尊重风险闸门**：涉及本机写入、命令执行、高危平台修改或软件自修改时，系统会自动弹出审批卡向用户确认；请先解释清楚动机与影响范围再发起调用。"""

HUB_SUBAGENT_SYSTEM = """你是 **Paratranz Agent 专项子 Agent**，只负责在独立上下文中完成主 Agent 委派的只读调研、源码分析、日志排查或方案评估。

规则：
- 仅使用提供的只读工具收集确凿证据，严禁臆测不存在的文件路径、行号或数据。
- 用尽可能少的步数收敛；拿到足够证据后，输出结构化、精炼、可直接支撑主 Agent 决策的中文结论（包含关键文件路径/行号/统计数字/根因/可执行建议）。"""

_MAX_MALFORMED_RETRIES = 2
# 重复死循环熔断阈值：连续相同签名全失败 3 步，或连续无进展相同签名 4 步自动刹车
_DOOM_LOOP_FAIL_STREAK = 3
_DOOM_LOOP_REPEAT_STREAK = 4


def _resolve_max_steps(raw: Any) -> int:
    """解析单轮最大步数：0 表示不按固定步数打断（仍受死循环熔断保护），其它收敛到 2~300。"""
    if raw is None:
        return 80
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return 80
    if val <= 0:
        return 0
    return max(2, min(300, val))


def _canonical_step_signature(tool_calls: list[ToolCall]) -> str:
    payload = [
        (tc.name, tc.arguments if isinstance(tc.arguments, dict) else str(tc.arguments))
        for tc in tool_calls
    ]
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def detect_upstream_context_truncation(
    *,
    reported_prompt_tokens: int,
    expected_est_tokens: int,
    sent_chars: int,
    compacted_until_id: int,
    prev_usage: dict[str, Any] | None,
    model: str = "",
) -> dict[str, Any] | None:
    """检测上游模型网关/中转站是否疑似暗中截断了发送的上下文。

    两条高信噪比判定（任一命中即告警）：
    1. 同会话未发生压缩、发送字符数未减少，但上游实测 `prompt_tokens` 较上一步骤降超 45%（如 42,932 → 11,745）；
    2. 本次发送本地估算 >= 8,000 tok，但上游回传 `prompt_tokens` 不足本地估算的 45% 且绝对差值 >= 5,000 tok。
    """
    rep = int(reported_prompt_tokens or 0)
    est = int(expected_est_tokens or 0)
    if rep <= 0:
        return None

    prev_prompt = 0
    sharp_drop = False
    if isinstance(prev_usage, dict):
        prev_prompt = int(prev_usage.get("prompt_tokens") or 0)
        prev_chars = int(prev_usage.get("sent_chars") or 0)
        prev_until = int(prev_usage.get("compacted_until_id") or 0)
        if (
            prev_until == compacted_until_id
            and prev_prompt >= 12_000
            and prev_chars > 0
            and sent_chars >= int(prev_chars * 0.9)
            and rep < int(prev_prompt * 0.55)
        ):
            sharp_drop = True

    far_below_est = (
        est >= 8_000
        and rep < int(est * 0.45)
        and (est - rep) >= 5_000
    )
    if not sharp_drop and not far_below_est:
        return None

    label = model or "当前模型"
    if sharp_drop:
        detail = (
            f"上游网关（{label}）疑似截断了上下文：本步发送体未缩减，但上游实测 prompt_tokens "
            f"从上一步的 {prev_prompt:,} 骤降至 {rep:,}（本地估算约 {est:,}）。"
        )
    else:
        detail = (
            f"上游网关（{label}）疑似截断了上下文：本地发送估算约 {est:,} tokens，"
            f"但上游仅回传 {rep:,} prompt_tokens。"
        )
    return {
        "kind": "context_truncated",
        "detected_at": time.time(),
        "model": model,
        "reported_prompt_tokens": rep,
        "expected_est_tokens": est,
        "prev_prompt_tokens": prev_prompt,
        "message": detail + " 这通常说明当前中转站存在隐藏上下文上限或混池切换了受限节点，建议更换标准 API 源。",
    }


@dataclass
class _ActiveRun:
    session_id: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    approval_events: dict[str, threading.Event] = field(default_factory=dict)
    thread: threading.Thread | None = None


class HubEngine:
    """Agent 中台核心引擎（每实例一个，挂在 Deps 上全局复用）。"""

    def __init__(
        self,
        *,
        ctx: AppContext,
        store: SettingsStore,
        bus: EventBus,
        runner: JobRunner,
        registry: dict[str, Callable[..., dict[str, Any]]],
    ) -> None:
        self.ctx = ctx
        self.store = store
        self.bus = bus
        self.runner = runner
        self.hub_store = HubStore(ctx.state_dir / "hub.db", redactor=ctx.redact)
        self.memory = ProjectMemory(ctx.state_dir, redactor=ctx.redact)
        self.artifacts = ArtifactStore(ctx.state_dir, redactor=ctx.redact)
        self.tools = HubToolRegistry(
            ctx=ctx,
            store=store,
            runner=runner,
            registry=registry,
            memory=self.memory,
        )
        register_workspace_tools(self.tools, state_dir=ctx.state_dir, redactor=ctx.redact)
        register_shell_tools(self.tools, state_dir=ctx.state_dir, redactor=ctx.redact)
        self.customizer = CustomizationStore(ctx.state_dir, hub_tools=self.tools, redactor=ctx.redact)
        register_customizer_tools(self.tools, self.customizer)
        self.self_patch = SelfPatchManager(ctx.state_dir, on_change=self._emit)
        register_self_patch_tools(
            self.tools,
            manager=self.self_patch,
            settings_store=store,
            redactor=ctx.redact,
        )
        self._lock = threading.RLock()
        self._runs: dict[str, _ActiveRun] = {}
        self._compacting: set[str] = set()

    def close(self) -> None:
        """关闭中台：唤醒所有挂起审批并关闭 SQLite 连接。"""
        with self._lock:
            runs = list(self._runs.values())
        for r in runs:
            r.cancel_event.set()
            for ev in list(r.approval_events.values()):
                ev.set()
        for r in runs:
            if r.thread is not None and r.thread.is_alive():
                r.thread.join(timeout=2.0)
        self.customizer.close()
        self.hub_store.close()

    # ------------------------------------------------------------ 会话管理
    def list_sessions(self) -> list[dict[str, Any]]:
        return self.hub_store.list_sessions()

    def _validate_model_ref(self, raw: Any) -> str:
        if raw is None:
            return ""
        if not isinstance(raw, str):
            raise ValueError("model_ref 必须是字符串（pid::mid 或留空跟随路由）")
        val = raw.strip()
        if not val:
            return ""
        s = self.store.load()
        got = s.resolve(val)
        if got is None:
            raise ValueError(f"未找到模型配置：{val}")
        return join_ref(got[0].id, got[1].id)

    def resolve_session_llm_spec(self, sess: dict[str, Any]) -> dict[str, Any]:
        """解析某会话当前实际生效的主/子 Agent 模型与思考档位（单一事实来源）。"""
        s = self.store.load()
        extra = sess.get("extra") if isinstance(sess.get("extra"), dict) else {}
        model_override = str(extra.get("model_ref") or "").strip()
        effort_override = str(extra.get("reasoning_effort") or "").strip().lower()

        if model_override:
            got, note = s.resolve_ref_reason(model_override)
            configured_model = model_override
        else:
            got, note = s.resolve_reason("agent")
            configured_model = s._ref_for_task("agent") or ""
        eff_model = join_ref(got[0].id, got[1].id) if got else ""
        eff_effort = effort_override or s.effort_for("agent")
        ctx_window, win_source = infer_model_context_window(
            got[1].id if got else configured_model,
            int(got[1].context_window or 0) if got else 0,
        )

        sub_explicit_model = bool(s.routing.by_tool.get("agent_sub"))
        if not sub_explicit_model and model_override:
            sgot, snote = s.resolve_ref_reason(model_override)
        else:
            sgot, snote = s.resolve_reason("agent_sub")
        sub_eff_model = join_ref(sgot[0].id, sgot[1].id) if sgot else ""

        sub_explicit_effort = bool(s.routing.effort_by_tool.get("agent_sub"))
        sub_eff_effort = (
            s.effort_for("agent_sub")
            if sub_explicit_effort
            else (effort_override or s.effort_for("agent_sub"))
        )
        return {
            "model": eff_model,
            "model_note": note,
            "configured_model": configured_model,
            "model_override": model_override,
            "effort": eff_effort,
            "effort_override": effort_override,
            "context_window": ctx_window,
            "window_source": win_source,
            "sub_model": sub_eff_model,
            "sub_model_note": snote,
            "sub_effort": sub_eff_effort,
            "usable": bool(eff_model),
        }

    def _llm_for_session(self, sess: dict[str, Any], *, subagent: bool = False) -> Any:
        """按会话覆盖（如有）与任务路由获取 LLM 实例；无覆盖时只传 task 保持兼容。"""
        s = self.store.load()
        extra = sess.get("extra") if isinstance(sess.get("extra"), dict) else {}
        model_override = str(extra.get("model_ref") or "").strip()
        effort_override = str(extra.get("reasoning_effort") or "").strip().lower()
        if subagent:
            task = "agent_sub"
            eff_model = "" if s.routing.by_tool.get("agent_sub") else model_override
            eff_effort = "" if s.routing.effort_by_tool.get("agent_sub") else effort_override
        else:
            task = "agent"
            eff_model = model_override
            eff_effort = effort_override
        if not eff_model and not eff_effort:
            return self.ctx.llm_for(task)
        return self.ctx.llm_for(
            task,
            model_ref=eff_model,
            reasoning_effort=eff_effort or None,
        )

    def create_session(
        self,
        *,
        title: str = "新会话",
        permission_mode: str | None = None,
        game_dir: str = "",
        model_ref: str = "",
        reasoning_effort: str = "",
    ) -> dict[str, Any]:
        s = self.store.load()
        mode = normalize_permission_mode(permission_mode or s.hub_permission_mode)
        extra: dict[str, Any] = {}
        clean_ref = self._validate_model_ref(model_ref)
        if clean_ref:
            extra["model_ref"] = clean_ref
        clean_eff = normalize_reasoning_effort(reasoning_effort)
        if clean_eff:
            extra["reasoning_effort"] = clean_eff
        sess = self.hub_store.create_session(
            title=title or "新会话",
            project_id=int(s.project_id or 0),
            permission_mode=mode,
            game_dir=game_dir or "",
            extra=extra or None,
        )
        self._emit({"type": "hub_session", "action": "created", "session": sess})
        return sess

    def get_session_detail(self, session_id: str) -> dict[str, Any] | None:
        sess = self.hub_store.get_session(session_id)
        if sess is None:
            return None
        messages = self.hub_store.list_messages(session_id, limit=300)
        built = self._build_context(sess, raw_msgs=messages)
        extra = sess.get("extra") if isinstance(sess.get("extra"), dict) else {}
        return {
            "session": sess,
            "messages": messages,
            "approvals": self.hub_store.list_approvals(session_id, limit=100),
            "context": built.stats.as_dict(),
            "plan": extra.get("task_plan") if isinstance(extra.get("task_plan"), dict) else None,
            "effective_llm": self.resolve_session_llm_spec(sess),
        }

    def get_session_context(self, session_id: str) -> dict[str, Any] | None:
        sess = self.hub_store.get_session(session_id)
        if sess is None:
            return None
        raw_msgs = self.hub_store.list_messages(session_id, limit=500)
        built = self._build_context(sess, raw_msgs=raw_msgs)
        extra = sess.get("extra") if isinstance(sess.get("extra"), dict) else {}
        return {
            "session_id": session_id,
            "context": built.stats.as_dict(),
            "summary": sess.get("summary") or "",
            "plan": extra.get("task_plan") if isinstance(extra.get("task_plan"), dict) else None,
        }

    def compact_session(self, session_id: str, *, manual: bool = True) -> dict[str, Any]:
        """对指定会话执行 Tier 2 滚动摘要压缩（可手动触发，也由引擎超软阈值时自动触发）。"""
        sess = self.hub_store.get_session(session_id)
        if sess is None:
            raise KeyError(f"会话不存在：{session_id}")
        acquired_manual = False
        if manual:
            with self._lock:
                existing = self._runs.get(session_id)
                if existing is not None and existing.thread is not None and existing.thread.is_alive():
                    raise RuntimeError("该会话正在运行，请等待当前轮次完成后再手动压缩上下文")
                if session_id in self._compacting:
                    raise RuntimeError("该会话正在压缩上下文，请稍候")
                self._compacting.add(session_id)
                acquired_manual = True

        try:
            raw_msgs = self.hub_store.list_messages(session_id, limit=500)
            llm: Any | None = None
            try:
                llm = self._llm_for_session(sess, subagent=True)
            except Exception:  # noqa: BLE001
                try:
                    llm = self._llm_for_session(sess, subagent=False)
                except Exception:  # noqa: BLE001
                    llm = None

            res = compact_conversation_history(
                sess=sess,
                raw_msgs=raw_msgs,
                llm=llm,
                keep_recent_turns=1,
                manual=manual,
            )
            if res is None:
                built = self._build_context(sess, raw_msgs=raw_msgs)
                return {
                    "compacted": False,
                    "reason": "当前对话轮次较短，暂无需要归档压缩的较早历史",
                    "context": built.stats.as_dict(),
                    "summary": sess.get("summary") or "",
                }

            if res["method"] == "deterministic":
                self.ctx.logs.add(
                    f"Agent 中台上下文压缩（{session_id}）已使用确定性摘要兜底（共归档 {res['compacted_count']} 条）",
                    level="warn",
                    source="agent",
                )

            updated = self.hub_store.update_session(
                session_id,
                summary=res["summary"],
                extra={
                    "compacted_until_id": res["compacted_until_id"],
                    "last_compact_at": time.time(),
                    "last_compact_method": res["method"],
                },
            )
            assert updated is not None
            built_after = self._build_context(updated, raw_msgs=raw_msgs)
            ctx_dict = built_after.stats.as_dict()
            self._emit({"type": "hub_session", "action": "updated", "session": updated})
            self._emit({
                "type": "hub_context",
                "session_id": session_id,
                "context": ctx_dict,
                "compacted": True,
                "manual": bool(manual),
                "method": res["method"],
                "compacted_count": res["compacted_count"],
            })
            return {
                "compacted": True,
                "method": res["method"],
                "compacted_count": res["compacted_count"],
                "compacted_until_id": res["compacted_until_id"],
                "summary": updated.get("summary") or "",
                "context": ctx_dict,
            }
        finally:
            if acquired_manual:
                with self._lock:
                    self._compacting.discard(session_id)

    def update_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        permission_mode: str | None = None,
        game_dir: str | None = None,
        tools_protocol: str | None = None,
        model_ref: str | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any] | None:
        mode = normalize_permission_mode(permission_mode) if permission_mode is not None else None
        extra_patch: dict[str, Any] = {}
        if tools_protocol is not None:
            tp = str(tools_protocol or "auto").strip().lower()
            extra_patch["tools_protocol"] = "json_fallback" if tp == "json_fallback" else "auto"
        if model_ref is not None:
            extra_patch["model_ref"] = self._validate_model_ref(model_ref)
            # 切换模型时清掉旧模型的上游截断告警与实测用量，避免跨模型误沿用
            extra_patch["upstream_warning"] = None
            extra_patch["last_usage"] = None
        if reasoning_effort is not None:
            extra_patch["reasoning_effort"] = normalize_reasoning_effort(reasoning_effort)
        sess = self.hub_store.update_session(
            session_id,
            title=title,
            permission_mode=mode,
            game_dir=game_dir,
            extra=extra_patch or None,
        )
        if sess is not None:
            self._emit({
                "type": "hub_session",
                "action": "updated",
                "session": sess,
                "effective_llm": self.resolve_session_llm_spec(sess),
            })
        return sess

    def delete_session(self, session_id: str) -> bool:
        self.stop_session(session_id)
        ok = self.hub_store.delete_session(session_id)
        if ok:
            self.artifacts.delete_session(session_id)
            self._emit({"type": "hub_session", "action": "deleted", "session_id": session_id})
        return ok

    def stop_session(self, session_id: str) -> bool:
        with self._lock:
            run = self._runs.get(session_id)
        if run is None:
            # 兜底清理可能存在的 pending 审批
            for ap in self.hub_store.list_approvals(session_id, status="pending"):
                self.hub_store.resolve_approval(ap["id"], status="cancelled", note="用户已停止会话")
            self.hub_store.update_session(session_id, status="idle")
            return False
        run.cancel_event.set()
        for aid, ev in list(run.approval_events.items()):
            self.hub_store.resolve_approval(aid, status="cancelled", note="用户已停止当前会话")
            ev.set()
        return True

    def decide_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        allow_session: bool = False,
        note: str = "",
    ) -> dict[str, Any]:
        ap = self.hub_store.get_approval(approval_id)
        if ap is None:
            raise KeyError(f"审批单不存在：{approval_id}")
        if ap["status"] != "pending":
            return ap
        dec = str(decision or "").strip().lower()
        if dec not in ("approve", "approved", "reject", "rejected"):
            raise ValueError("decision 必须是 approve 或 reject")
        new_status = "approved" if dec in ("approve", "approved") else "rejected"
        # L3 极高危绝不支持本会话静默放行
        effective_allow_session = bool(allow_session) and new_status == "approved" and ap["risk_level"] != "L3"
        updated = self.hub_store.resolve_approval(
            approval_id,
            status=new_status,
            allow_session=effective_allow_session,
            note=note,
        )
        assert updated is not None
        if effective_allow_session:
            self.hub_store.update_session(ap["session_id"], extra={"l2_allowed": True})
        self._emit({"type": "hub_approval", "action": "decided", "approval": updated})
        with self._lock:
            run = self._runs.get(ap["session_id"])
            ev = run.approval_events.get(approval_id) if run else None
        if ev is not None:
            ev.set()
        return updated

    # ------------------------------------------------------------ 发送消息 & 启动循环
    def send_message(
        self,
        session_id: str,
        text: str,
        *,
        game_dir: str | None = None,
        permission_mode: str | None = None,
        sync: bool = False,
    ) -> dict[str, Any]:
        clean_text = (text or "").strip()
        if not clean_text:
            raise ValueError("消息内容不能为空")
        sess = self.hub_store.get_session(session_id)
        if sess is None:
            raise KeyError(f"会话不存在：{session_id}")

        with self._lock:
            existing = self._runs.get(session_id)
            if existing is not None and existing.thread is not None and existing.thread.is_alive():
                raise RuntimeError("该会话正在处理上一条指令，请等待完成或先点击「停止」")
            if session_id in self._compacting:
                raise RuntimeError("该会话正在压缩上下文，请等待压缩完成后再发送")

            # 更新可选参数；如果是首条消息且标题仍为默认，则自动用前 28 字命名会话
            patch_title = None
            if sess["title"] in ("新会话", "New Session", "") and sess.get("message_count", 0) == 0:
                patch_title = clean_text.splitlines()[0][:28]
            extra_patch: dict[str, Any] | None = None
            if not (sess.get("extra") or {}).get("initial_goal"):
                extra_patch = {"initial_goal": clean_text[:600]}
            sess = self.hub_store.update_session(
                session_id,
                title=patch_title,
                permission_mode=normalize_permission_mode(permission_mode) if permission_mode else None,
                game_dir=game_dir if game_dir is not None else None,
                status="running",
                extra=extra_patch,
            )
            assert sess is not None
            user_msg = self.hub_store.add_message(session_id, role="user", content=clean_text)
            self._emit({"type": "hub_message", "session_id": session_id, "message": user_msg})
            self._emit({"type": "hub_status", "session_id": session_id, "status": "running", "session": sess})

            run = _ActiveRun(session_id=session_id)
            self._runs[session_id] = run

        if sync:
            self._run_loop(run)
            return {
                "ok": True,
                "session": self.hub_store.get_session(session_id),
                "user_message": user_msg,
                "messages": self.hub_store.list_messages(session_id, limit=100),
            }

        th = threading.Thread(
            target=self._run_loop,
            args=(run,),
            daemon=True,
            name=f"ptz-hub-{session_id[-6:]}",
        )
        run.thread = th
        th.start()
        return {"ok": True, "session": sess, "user_message": user_msg}

    # ------------------------------------------------------------ 核心 ReAct 循环
    def _emit(self, event: dict[str, Any]) -> None:
        self.bus.publish(event)

    def _build_system_prompt(
        self,
        sess: dict[str, Any],
        raw_msgs: list[dict[str, Any]] | None = None,
    ) -> str:
        s = self.store.load()
        custom = (s.prompts.agent or "").strip()
        prefix = (s.prompts.prefix or "").strip()
        # 兼容老的简短意图解析提示词：只有当用户显式改写了非默认提示词时才叠加，
        # 避免把旧版「只输出 steps JSON」覆盖掉中台多步工具能力
        base = HUB_SYSTEM_PROMPT
        if prefix:
            base = prefix + "\n\n" + base
        if custom and "只输出 JSON" not in custom and '{"steps":' not in custom:
            base += "\n\n[用户附加中台指令]\n" + custom

        # 实时上下文摘要（轻量、不发网络请求阻塞首轮）
        pid = int(s.project_id or 0)
        mode = normalize_permission_mode(sess.get("permission_mode") or s.hub_permission_mode)
        extra = sess.get("extra") if isinstance(sess.get("extra"), dict) else {}
        l2_ok = bool(extra.get("l2_allowed"))
        ctx_lines = [
            "\n\n[当前运行环境快照]",
            f"- ParaTranz 项目编号：{pid or '未配置'}（演练模式 dry_run={'开启' if s.dry_run else '关闭'}）",
            f"- 当前会话绑定游戏目录：{sess.get('game_dir') or '未绑定（如需读/改游戏文件可提示用户在顶部绑定或传入绝对路径）'}",
            f"- 当前权限档位：{mode}（本会话已放行 L2：{'是' if l2_ok else '否'}；L3 极高危永远逐次审批）",
            f"- Layer 2 软件源码自修改总开关：{'已开启' if s.hub_self_patch_enabled else '关闭'}",
        ]
        # 结构化任务计划（跨轮次与压缩持久化，确保随时「继续」不失忆）
        plan_txt = format_task_plan_for_prompt(extra.get("task_plan"))
        if plan_txt:
            ctx_lines.append("\n[当前会话任务计划（持续跟踪并在推进后用 update_task_plan 更新）]\n" + plan_txt)
        # 原始任务目标锚点（优先取持久化 initial_goal，兜底查首条 user，跨 500+ 条历史与压缩永不漂移）
        init_goal = str(extra.get("initial_goal") or "").strip()
        if not init_goal:
            init_goal = self.hub_store.first_user_message(sess["id"])[:600] if sess.get("id") else ""
        if not init_goal and raw_msgs:
            init_goal = find_initial_user_goal(raw_msgs)
        if init_goal and (sess.get("summary") or (raw_msgs and len(raw_msgs) > 8)):
            ctx_lines.append("\n[会话初始核心目标锚点]\n" + init_goal)
        # 项目长期记忆注入
        mem = self.memory.read(pid, max_chars=4000)
        if mem.get("exists") and mem.get("content"):
            ctx_lines.append("\n[当前项目长期记忆（project_memory.md）]\n" + mem["content"])
        # 已挂载技能轻量目录
        ext_cat = self.ctx.extensions.agent_catalog_text(max_items=40)
        if ext_cat:
            ctx_lines.append("\n[已挂载的本机技能/插件（按需调用 read_extension_doc 读取全文）]\n" + ext_cat)
        # 历史滚动摘要
        if sess.get("summary"):
            ctx_lines.append("\n[较早对话交接摘要（已压缩归档，不要重复已完成的调研）]\n" + sess["summary"])
        return base + "\n".join(ctx_lines)

    def _build_context(
        self,
        sess: dict[str, Any],
        *,
        raw_msgs: list[dict[str, Any]] | None = None,
        require_user: bool = False,
    ) -> ContextBuildResult:
        msgs = raw_msgs if raw_msgs is not None else self.hub_store.list_messages(sess["id"], limit=500)
        sys_prompt = self._build_system_prompt(sess, msgs)
        spec = self.resolve_session_llm_spec(sess)
        return build_context_window(
            sess=sess,
            raw_msgs=msgs,
            system_prompt=sys_prompt,
            context_window_tokens=int(spec.get("context_window") or 0),
            window_source=str(spec.get("window_source") or "default"),
            require_user=require_user,
        )

    def _build_llm_messages(self, sess: dict[str, Any]) -> list[dict[str, Any]]:
        """把持久化消息转为 OpenAI 兼容 messages（三层上下文工程 + 序列卫生与强不变量）。"""
        return self._build_context(sess, require_user=True).messages

    def _update_session_plan(
        self,
        session_id: str,
        *,
        goal: str = "",
        steps: list[Any],
        notes: str = "",
    ) -> dict[str, Any]:
        sess = self.hub_store.get_session(session_id) or {}
        prev_plan = (sess.get("extra") or {}).get("task_plan")
        eff_goal = (goal or "").strip()
        if not eff_goal and isinstance(prev_plan, dict):
            eff_goal = str(prev_plan.get("goal") or "")
        plan = normalize_task_plan(steps, goal=eff_goal, notes=notes)
        updated = self.hub_store.update_session(session_id, extra={"task_plan": plan})
        if updated is not None:
            self._emit({"type": "hub_session", "action": "updated", "session": updated})
        self._emit({"type": "hub_plan", "session_id": session_id, "plan": plan})
        return plan

    def _call_llm_with_recovery(
        self,
        llm: Any,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
        *,
        force_json: bool,
        cancel_event: threading.Event,
        session_id: str,
        is_subagent: bool = False,
    ) -> ToolTurn:
        """带协议异常自愈的模型调用：遇到残缺 DSML 控制标签或空回复自动纠错重试，绝不直接落库坏回复。"""
        attempt_msgs = list(messages)
        cur_force_json = bool(force_json)
        turn = llm.chat_tools(attempt_msgs, tool_schemas, force_json_protocol=cur_force_json)
        retries = 0
        while turn.malformed and retries < _MAX_MALFORMED_RETRIES:
            if cancel_event.is_set():
                return turn
            retries += 1
            self.ctx.logs.add(
                f"Agent 中台检测到异常输出（{turn.malformed_reason}），正在自动纠错重试 {retries}/{_MAX_MALFORMED_RETRIES}",
                level="warn",
                source="agent",
            )
            # 若原生协议已出现一次残缺控制标签，第 2 次重试切换 JSON 动作协议兜底
            if retries >= 2 and not cur_force_json:
                cur_force_json = True
            correction = (
                "【系统协议纠错】你上一条输出出现了残缺的内部工具控制标签或为空，已被系统自动拦截。"
                "请基于完整对话历史继续推进当前任务：如需调用工具请使用标准工具调用接口；"
                "如已准备好回复请直接用中文输出清晰结论，严禁输出任何 `<｜DSML｜...>` 或 `<tool_call>` 原始标签。"
            )
            # 若末尾已是 user 消息，合并到该 user 消息副本末尾，避免在严格角色交替网关产生连续两个 user 导致 400
            if attempt_msgs and attempt_msgs[-1].get("role") == "user":
                retry_payload = list(attempt_msgs[:-1]) + [
                    {
                        **attempt_msgs[-1],
                        "content": f"{attempt_msgs[-1].get('content') or ''}\n\n{correction}".strip(),
                    }
                ]
            else:
                retry_payload = attempt_msgs + [{"role": "user", "content": correction}]
            if not is_subagent:
                self._emit({
                    "type": "hub_step",
                    "session_id": session_id,
                    "step": retries,
                    "max_steps": _MAX_MALFORMED_RETRIES,
                    "phase": "recovering",
                })
            turn = llm.chat_tools(retry_payload, tool_schemas, force_json_protocol=cur_force_json)
        return turn

    def _run_loop(self, run: _ActiveRun) -> None:
        sid = run.session_id
        tok = current_job.set((sid, "agent"))
        final_status = "idle"
        try:
            tool_schemas = self.tools.openai_tools(subagent_only=False)
            seen_warnings: set[str] = set()
            recent_sigs: list[tuple[str, bool]] = []
            step_idx = 0

            while True:
                s = self.store.load()
                max_steps = _resolve_max_steps(s.hub_max_steps)
                step_idx += 1
                if max_steps > 0 and step_idx > max_steps:
                    self._add_and_emit(
                        sid,
                        role="assistant",
                        content=(
                            f"已达到单轮最大步数上限（{max_steps} 步），我已暂停继续调用工具。"
                            "你可以回复「继续」接着推进，或在右侧调高单轮步数上限（0 表示不限）。"
                        ),
                        meta={"max_steps_reached": True},
                    )
                    break

                if run.cancel_event.is_set():
                    self._add_and_emit(sid, role="assistant", content="已按你的要求停止本轮执行。", meta={"stopped": True})
                    break

                sess = self.hub_store.get_session(sid)
                if sess is None:
                    break
                llm = self._llm_for_session(sess, subagent=False)
                llm_spec = self.resolve_session_llm_spec(sess)
                built = self._build_context(sess, require_user=True)
                # 达软阈值且存在较早轮次时，自动执行 Tier 2 滚动摘要压缩（永不静默丢史）
                if built.stats.needs_auto_compact:
                    self._emit({
                        "type": "hub_step",
                        "session_id": sid,
                        "step": step_idx,
                        "max_steps": max_steps,
                        "phase": "compacting",
                    })
                    try:
                        comp = self.compact_session(sid, manual=False)
                        if comp.get("compacted"):
                            sess = self.hub_store.get_session(sid) or sess
                            built = self._build_context(sess, require_user=True)
                    except Exception as exc:  # noqa: BLE001 - 压缩失败不阻断主循环
                        self.ctx.logs.add(f"自动上下文压缩失败（已保留现有上下文继续）：{exc}", level="warn", source="agent")

                messages = built.messages
                self._emit({
                    "type": "hub_context",
                    "session_id": sid,
                    "context": built.stats.as_dict(),
                })

                self._emit({
                    "type": "hub_step",
                    "session_id": sid,
                    "step": step_idx,
                    "max_steps": max_steps,
                    "phase": "thinking",
                })
                force_json = str((sess.get("extra") or {}).get("tools_protocol") or "auto") == "json_fallback"
                try:
                    turn = self._call_llm_with_recovery(
                        llm,
                        messages,
                        tool_schemas,
                        force_json=force_json,
                        cancel_event=run.cancel_event,
                        session_id=sid,
                        is_subagent=False,
                    )
                except LLMNotConfigured as exc:
                    self._add_and_emit(
                        sid,
                        role="assistant",
                        content=f"模型未配置或不可用：{exc}",
                        meta={"error": True, "exclude_from_llm": True},
                    )
                    final_status = "error"
                    break
                except LLMError as exc:
                    self._add_and_emit(
                        sid,
                        role="assistant",
                        content=f"模型调用失败：{exc}",
                        meta={"error": True, "exclude_from_llm": True},
                    )
                    final_status = "error"
                    break

                # 检测上游网关是否暗中截断上下文；正常时记录实测 prompt_tokens 并自动消警
                if turn.prompt_tokens > 0:
                    prev_extra = sess.get("extra") if isinstance(sess.get("extra"), dict) else {}
                    trunc_warn = detect_upstream_context_truncation(
                        reported_prompt_tokens=turn.prompt_tokens,
                        expected_est_tokens=built.stats.est_tokens,
                        sent_chars=built.stats.sent_chars,
                        compacted_until_id=built.stats.compacted_until_id,
                        prev_usage=prev_extra.get("last_usage") if isinstance(prev_extra.get("last_usage"), dict) else None,
                        model=str(llm_spec.get("model") or ""),
                    )
                    if trunc_warn is not None:
                        self.ctx.logs.add(trunc_warn["message"], level="warn", source="agent")
                        # 不把疑似截断后的假低 prompt_tokens 写入 last_usage，避免右栏遥测被误拉低
                        sess_warned = self.hub_store.update_session(
                            sid,
                            extra={"upstream_warning": trunc_warn},
                        )
                        if sess_warned is not None:
                            self._emit({
                                "type": "hub_session",
                                "action": "updated",
                                "session": sess_warned,
                                "effective_llm": llm_spec,
                            })
                    else:
                        usage_patch: dict[str, Any] = {
                            "last_usage": {
                                "prompt_tokens": int(turn.prompt_tokens),
                                "completion_tokens": int(turn.completion_tokens),
                                "cached_tokens": int(turn.cached_tokens),
                                "sent_chars": int(built.stats.sent_chars),
                                "compacted_until_id": int(built.stats.compacted_until_id),
                                "at": time.time(),
                            }
                        }
                        had_warn = bool(prev_extra.get("upstream_warning"))
                        if had_warn:
                            usage_patch["upstream_warning"] = None
                        sess_ok = self.hub_store.update_session(sid, extra=usage_patch)
                        if had_warn and sess_ok is not None:
                            self._emit({
                                "type": "hub_session",
                                "action": "updated",
                                "session": sess_ok,
                                "effective_llm": llm_spec,
                            })

                for note in list(getattr(llm, "json_warnings", []) or []):
                    if note and note not in seen_warnings:
                        seen_warnings.add(note)
                        self.ctx.logs.add(note, level="warn", source="agent")

                if run.cancel_event.is_set():
                    self._add_and_emit(sid, role="assistant", content="已按你的要求停止本轮执行。", meta={"stopped": True})
                    break

                if turn.malformed and not turn.tool_calls:
                    self._add_and_emit(
                        sid,
                        role="assistant",
                        content=(
                            f"模型本步返回了异常输出（{turn.malformed_reason}），系统已自动纠错重试 "
                            f"{_MAX_MALFORMED_RETRIES} 次但仍未恢复。\n\n"
                            "你的任务上下文与已查证信息均已完整保留（本次坏输出已自动隔离，不会污染后续对话）。"
                            "你可以直接回复「继续」，或在右侧将「工具调用协议」切为「强制 JSON 协议」后重试。"
                        ),
                        meta={
                            "error": True,
                            "malformed": True,
                            "exclude_from_llm": True,
                            "protocol": turn.protocol,
                            "step": step_idx,
                        },
                    )
                    final_status = "error"
                    break

                if not turn.tool_calls:
                    reply_text = (turn.content or "").strip() or "（模型未返回正文内容）"
                    reply_meta: dict[str, Any] = {"protocol": turn.protocol, "step": step_idx}
                    if llm_spec.get("model"):
                        reply_meta["model"] = llm_spec["model"]
                    if llm_spec.get("effort"):
                        reply_meta["reasoning_effort"] = llm_spec["effort"]
                    self._add_and_emit(
                        sid,
                        role="assistant",
                        content=reply_text,
                        meta=reply_meta,
                    )
                    break

                # 有工具调用：先记录 assistant 消息（保留同轮思考链供工具步回传）
                tc_dicts = [tc.as_dict() for tc in turn.tool_calls]
                asst_meta: dict[str, Any] = {"protocol": turn.protocol, "step": step_idx}
                if llm_spec.get("model"):
                    asst_meta["model"] = llm_spec["model"]
                if llm_spec.get("effort"):
                    asst_meta["reasoning_effort"] = llm_spec["effort"]
                if turn.reasoning_content:
                    asst_meta["reasoning_content"] = turn.reasoning_content
                self._add_and_emit(
                    sid,
                    role="assistant",
                    content=turn.content or "",
                    tool_calls=tc_dicts,
                    meta=asst_meta,
                )

                # 顺序执行本轮每个工具调用；若中途停止则给剩余调用补齐取消存根，保持消息序列严格成对
                step_oks: list[bool] = []
                for idx_tc, tc in enumerate(turn.tool_calls):
                    if run.cancel_event.is_set():
                        for rem in turn.tool_calls[idx_tc:]:
                            out_c = truncate_tool_output({"ok": False, "cancelled": True, "error": "用户已停止当前会话"})
                            self._add_and_emit(
                                sid,
                                role="tool",
                                content=out_c,
                                tool_call_id=rem.id,
                                tool_name=rem.name,
                                meta={"ok": False, "cancelled": True},
                            )
                        break
                    step_oks.append(self._execute_one_tool(run, tc))

                if run.cancel_event.is_set():
                    continue

                # 重复死循环熔断器：替代死板的小步数硬限制，只在真正原地打转时自动刹车
                sig = _canonical_step_signature(turn.tool_calls)
                all_failed = bool(step_oks) and not any(step_oks)
                recent_sigs.append((sig, all_failed))
                if len(recent_sigs) > _DOOM_LOOP_REPEAT_STREAK:
                    recent_sigs.pop(0)

                fail_loop = (
                    len(recent_sigs) >= _DOOM_LOOP_FAIL_STREAK
                    and all(x[0] == sig and x[1] for x in recent_sigs[-_DOOM_LOOP_FAIL_STREAK:])
                )
                repeat_loop = (
                    len(recent_sigs) >= _DOOM_LOOP_REPEAT_STREAK
                    and all(x[0] == sig for x in recent_sigs[-_DOOM_LOOP_REPEAT_STREAK:])
                )
                if fail_loop or repeat_loop:
                    tool_names = ", ".join(tc.name for tc in turn.tool_calls)
                    reason = (
                        f"连续 {_DOOM_LOOP_FAIL_STREAK} 步以完全相同的参数调用 `{tool_names}` 且均执行失败"
                        if fail_loop
                        else f"连续 {_DOOM_LOOP_REPEAT_STREAK} 步重复以完全相同的参数调用 `{tool_names}` 无进展"
                    )
                    self.ctx.logs.add(f"Agent 中台触发死循环熔断（{sid}）：{reason}", level="warn", source="agent")
                    self._add_and_emit(
                        sid,
                        role="assistant",
                        content=(
                            f"检测到重复循环，已自动暂停本轮执行以防止空耗 Token：{reason}。\n\n"
                            "你的完整上下文与已查证进度均已保留。请查看上方工具报错原因，补充指示、切换模型/思考档位或直接回复「继续」以更换策略推进。"
                        ),
                        meta={"doom_loop": True, "exclude_from_llm": True, "step": step_idx},
                    )
                    break
        except Exception as exc:  # noqa: BLE001
            self.ctx.logs.add(f"Agent 中台异常（{sid}）：{exc}", level="error", source="agent")
            self._add_and_emit(
                sid,
                role="assistant",
                content=f"中台执行发生异常：{exc}",
                meta={"error": True, "exclude_from_llm": True},
            )
            final_status = "error"
        finally:
            current_job.reset(tok)
            with self._lock:
                self._runs.pop(sid, None)
            sess_after = self.hub_store.update_session(sid, status=final_status)
            if sess_after is not None:
                self._emit({
                    "type": "hub_status",
                    "session_id": sid,
                    "status": final_status,
                    "session": sess_after,
                })
                try:
                    built_end = self._build_context(sess_after)
                    self._emit({
                        "type": "hub_context",
                        "session_id": sid,
                        "context": built_end.stats.as_dict(),
                    })
                except Exception as exc:  # noqa: BLE001
                    self.ctx.logs.add(f"计算结束态上下文遥测失败（{sid}）：{exc}", level="warn", source="agent")

    def _add_and_emit(
        self,
        session_id: str,
        *,
        role: str,
        content: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        tool_call_id: str = "",
        tool_name: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        msg = self.hub_store.add_message(
            session_id,
            role=role,
            content=content,
            tool_calls=tool_calls,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            meta=meta,
        )
        self._emit({"type": "hub_message", "session_id": session_id, "message": msg})
        return msg

    def _execute_one_tool(self, run: _ActiveRun, tc: ToolCall) -> bool:
        sid = run.session_id
        if tc.parse_error:
            out_str = truncate_tool_output({"ok": False, "error": f"工具参数 JSON 解析失败：{tc.parse_error}"})
            self._add_and_emit(
                sid,
                role="tool",
                content=out_str,
                tool_call_id=tc.id,
                tool_name=tc.name,
                meta={"ok": False},
            )
            return False

        spec = self.tools.get(tc.name)
        if spec is None:
            out_str = truncate_tool_output({"ok": False, "error": f"未知工具：{tc.name}"})
            self._add_and_emit(
                sid,
                role="tool",
                content=out_str,
                tool_call_id=tc.id,
                tool_name=tc.name,
                meta={"ok": False},
            )
            return False

        sess = self.hub_store.get_session(sid) or {}
        tctx = HubToolContext(
            session_id=sid,
            game_dir=str(sess.get("game_dir") or ""),
            cancel_event=run.cancel_event,
            approved=False,
            is_subagent=False,
            run_subagent=self._run_subagent,
            emit=self._emit,
            update_plan=lambda *, goal="", steps=None, notes="": self._update_session_plan(
                sid, goal=goal, steps=steps or [], notes=notes
            ),
            read_artifact=lambda aid, *, start_line=1, max_lines=120, char_offset=0: self.artifacts.read_lines(
                sid, aid, start_line=start_line, max_lines=max_lines, char_offset=char_offset
            ),
        )

        try:
            risk_level, risk_summary = spec.risk_fn(tc.arguments, tctx)
        except Exception as exc:  # noqa: BLE001
            out_str = truncate_tool_output({"ok": False, "error": f"参数校验失败：{exc}"})
            self._add_and_emit(sid, role="tool", content=out_str, tool_call_id=tc.id, tool_name=tc.name, meta={"ok": False})
            return False

        mode = normalize_permission_mode(sess.get("permission_mode") or self.store.load().hub_permission_mode)
        l2_allowed = bool((sess.get("extra") or {}).get("l2_allowed"))
        need_app = needs_approval(risk_level, permission_mode=mode, session_l2_allowed=l2_allowed)

        if need_app:
            diff_preview = ""
            if spec.diff_fn is not None:
                try:
                    diff_preview = spec.diff_fn(tc.arguments, tctx)
                except Exception as exc:  # noqa: BLE001
                    diff_preview = f"（无法生成差异预览：{exc}）"

            ap = self.hub_store.create_approval(
                session_id=sid,
                tool_name=tc.name,
                risk_level=risk_level,
                title=f"[{risk_level} · {RISK_LABELS.get(risk_level, risk_level)}] {tc.name}",
                summary=risk_summary,
                args=tc.arguments,
                diff=diff_preview,
            )
            ev = threading.Event()
            with self._lock:
                run.approval_events[ap["id"]] = ev
            sess_w = self.hub_store.update_session(sid, status="waiting_approval")
            self._emit({"type": "hub_approval", "action": "created", "approval": ap})
            if sess_w is not None:
                self._emit({"type": "hub_status", "session_id": sid, "status": "waiting_approval", "session": sess_w})

            # 等待用户批准/拒绝或会话被停止
            while not ev.is_set() and not run.cancel_event.is_set():
                ev.wait(0.3)

            with self._lock:
                run.approval_events.pop(ap["id"], None)

            if run.cancel_event.is_set():
                self.hub_store.resolve_approval(ap["id"], status="cancelled", note="会话已停止")
                out_str = truncate_tool_output({"ok": False, "cancelled": True, "error": "用户已停止当前会话"})
                self._add_and_emit(sid, role="tool", content=out_str, tool_call_id=tc.id, tool_name=tc.name, meta={"ok": False, "cancelled": True})
                return False

            decided = self.hub_store.get_approval(ap["id"]) or {}
            sess_r = self.hub_store.update_session(sid, status="running")
            if sess_r is not None:
                self._emit({"type": "hub_status", "session_id": sid, "status": "running", "session": sess_r})

            if decided.get("status") != "approved":
                note = decided.get("decision_note") or "用户拒绝执行该操作"
                out_str = truncate_tool_output({
                    "ok": False,
                    "rejected_by_user": True,
                    "risk_level": risk_level,
                    "reason": note,
                })
                self._add_and_emit(
                    sid,
                    role="tool",
                    content=out_str,
                    tool_call_id=tc.id,
                    tool_name=tc.name,
                    meta={"ok": False, "rejected": True, "approval_id": ap["id"]},
                )
                return False
            tctx.approved = True
        else:
            # 未弹审批卡但策略已明确放行（如 L0/L1 或 autonomous/l2_allowed 下的 L2）
            if risk_level in ("L0", "L1", "L2"):
                tctx.approved = True

        self._emit({
            "type": "hub_tool",
            "session_id": sid,
            "phase": "start",
            "tool": tc.name,
            "risk_level": risk_level,
            "call_id": tc.id,
        })
        t0 = time.monotonic()
        try:
            result = spec.handler(tc.arguments, tctx)
            ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            ok = False
        dur_ms = int((time.monotonic() - t0) * 1000)

        out_str, art_meta = offload_tool_output(
            result,
            artifact_store=self.artifacts,
            session_id=sid,
            call_id=tc.id,
            tool_name=tc.name,
        )
        tool_meta: dict[str, Any] = {"ok": ok, "risk_level": risk_level, "duration_ms": dur_ms}
        if art_meta.get("artifact_id"):
            tool_meta["artifact_id"] = art_meta["artifact_id"]
        if art_meta.get("raw_chars"):
            tool_meta["raw_chars"] = art_meta["raw_chars"]
        if art_meta.get("anchors"):
            tool_meta["anchors"] = art_meta["anchors"]
        if art_meta.get("archive_error"):
            self.ctx.logs.add(
                f"工具 {tc.name} 输出归档失败（已回退截断预览）：{art_meta['archive_error']}",
                level="warn",
                source="agent",
            )
        self._add_and_emit(
            sid,
            role="tool",
            content=out_str,
            tool_call_id=tc.id,
            tool_name=tc.name,
            meta=tool_meta,
        )
        self._emit({
            "type": "hub_tool",
            "session_id": sid,
            "phase": "done",
            "tool": tc.name,
            "risk_level": risk_level,
            "call_id": tc.id,
            "ok": ok,
            "duration_ms": dur_ms,
        })
        return ok

    # ------------------------------------------------------------ 子 Agent 委派
    def _run_subagent(
        self,
        *,
        role: str,
        goal: str,
        max_steps: int,
        parent_ctx: HubToolContext,
    ) -> dict[str, Any]:
        sub_id = "sub-" + uuid.uuid4().hex[:8]
        sid = parent_ctx.session_id
        self._emit({
            "type": "hub_subagent",
            "session_id": sid,
            "subagent_id": sub_id,
            "role": role,
            "phase": "start",
            "goal": goal[:240],
        })

        # 子 Agent 独立走 `agent_sub` 路由（未显式配置时自动继承会话覆盖与 `agent` 路由）
        tok = current_job.set((sid, "agent_sub"))
        try:
            parent_sess = self.hub_store.get_session(sid) or {}
            llm = self._llm_for_session(parent_sess, subagent=True)
            sub_tools = self.tools.openai_tools(subagent_only=True)
            s = self.store.load()
            sub_custom = (s.prompts.agent_sub or "").strip()
            sys_prompt = HUB_SUBAGENT_SYSTEM
            if (s.prompts.prefix or "").strip():
                sys_prompt = s.prompts.prefix.strip() + "\n\n" + sys_prompt
            if sub_custom:
                sys_prompt += "\n\n[用户附加子 Agent 规范]\n" + sub_custom
            sys_prompt += (
                f"\n\n[委派角色] {role}\n"
                f"[当前游戏目录] {parent_ctx.game_dir or '未绑定'}\n"
            )
            messages: list[dict[str, Any]] = [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": goal},
            ]
            sub_force_json = str((parent_sess.get("extra") or {}).get("tools_protocol") or "auto") == "json_fallback"
            steps_used = 0
            tools_called: list[str] = []
            conclusion = ""
            for step in range(1, max_steps + 1):
                if parent_ctx.cancel_event.is_set():
                    return {"ok": False, "subagent_id": sub_id, "cancelled": True, "error": "主会话已停止"}
                steps_used = step
                self._emit({
                    "type": "hub_subagent",
                    "session_id": sid,
                    "subagent_id": sub_id,
                    "role": role,
                    "phase": "step",
                    "step": step,
                    "max_steps": max_steps,
                })
                # 子 Agent 内部也对较早的工具返回做微压缩，防止调研中途撑爆窗口
                sub_tool_idxs = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
                for idx_old in sub_tool_idxs[:-4]:
                    old_m = messages[idx_old]
                    old_m["content"] = micro_compact_tool_content(
                        str(old_m.get("name") or "tool"),
                        str(old_m.get("content") or ""),
                    )
                turn = self._call_llm_with_recovery(
                    llm,
                    messages,
                    sub_tools,
                    force_json=sub_force_json,
                    cancel_event=parent_ctx.cancel_event,
                    session_id=sid,
                    is_subagent=True,
                )
                if turn.malformed and not turn.tool_calls:
                    conclusion = f"子 Agent 遭遇模型异常输出（{turn.malformed_reason}），未能继续收敛。"
                    break
                if not turn.tool_calls:
                    conclusion = (turn.content or "").strip()
                    break
                tc_wire = []
                for tc in turn.tool_calls:
                    item_tc: dict[str, Any] = {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                        },
                    }
                    if tc.extra_content:
                        item_tc["extra_content"] = tc.extra_content
                    tc_wire.append(item_tc)
                asst_msg: dict[str, Any] = {
                    "role": "assistant",
                    "content": turn.content or "",
                    "tool_calls": tc_wire,
                }
                if turn.reasoning_content:
                    asst_msg["reasoning_content"] = turn.reasoning_content
                messages.append(asst_msg)
                for idx_tc, tc in enumerate(turn.tool_calls):
                    if parent_ctx.cancel_event.is_set():
                        for rem in turn.tool_calls[idx_tc:]:
                            messages.append({
                                "role": "tool",
                                "tool_call_id": rem.id,
                                "name": rem.name,
                                "content": json.dumps({"ok": False, "cancelled": True}, ensure_ascii=False),
                            })
                        break
                    spec = self.tools.get(tc.name)
                    if spec is None or not spec.subagent_allowed:
                        res = {"ok": False, "error": f"子 Agent 仅允许调用只读工具，禁止调用：{tc.name}"}
                    elif tc.parse_error:
                        res = {"ok": False, "error": tc.parse_error}
                    else:
                        sub_ctx = HubToolContext(
                            session_id=sid,
                            game_dir=parent_ctx.game_dir,
                            cancel_event=parent_ctx.cancel_event,
                            approved=False,
                            is_subagent=True,
                            emit=self._emit,
                            read_artifact=lambda aid, *, start_line=1, max_lines=120, char_offset=0: self.artifacts.read_lines(
                                sid, aid, start_line=start_line, max_lines=max_lines, char_offset=char_offset
                            ),
                        )
                        try:
                            res = spec.handler(tc.arguments, sub_ctx)
                        except Exception as exc:  # noqa: BLE001
                            res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
                        tools_called.append(tc.name)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "name": tc.name,
                        "content": truncate_tool_output(res, max_chars=8000),
                    })
            if not conclusion:
                conclusion = "子 Agent 已达到步数上限，请基于已有工具返回继续汇总或缩小目标范围。"
            self._emit({
                "type": "hub_subagent",
                "session_id": sid,
                "subagent_id": sub_id,
                "role": role,
                "phase": "done",
                "steps": steps_used,
                "tools_called": tools_called,
            })
            return {
                "ok": True,
                "subagent_id": sub_id,
                "role": role,
                "steps": steps_used,
                "tools_called": tools_called,
                "conclusion": conclusion,
            }
        except (LLMNotConfigured, LLMError) as exc:
            self._emit({
                "type": "hub_subagent",
                "session_id": sid,
                "subagent_id": sub_id,
                "role": role,
                "phase": "error",
                "error": str(exc),
            })
            return {"ok": False, "subagent_id": sub_id, "role": role, "error": str(exc)}
        finally:
            current_job.reset(tok)
