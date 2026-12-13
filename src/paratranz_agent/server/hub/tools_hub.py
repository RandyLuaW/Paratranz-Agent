"""Agent 中台全局工具注册表：软件编排、平台查询、子 Agent 委派、技能与项目记忆。

设计原则：
- **单一事实来源**：软件流水线统一通过 `JobRunner` 与 `TOOL_SPECS` 执行，绝不另起平行逻辑；
- **工具层权限闸门**：每个工具都声明动态 `risk_fn` 与可选 `diff_fn`，审批卡在工具执行前挂起；
- **可扩展插槽**：通过 `register()` / `unregister()` 供 Phase 2（游戏工作区/命令）与
  Phase 3（Layer 1 定制宏 / Layer 2 自修改）动态挂载工具。
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..extraction import get_job as get_extraction_job
from ..extraction import job_log as extraction_job_log
from ..extraction import list_extractors, list_jobs as list_extraction_jobs
from ..jobs import JobRunner
from ..params import as_bool, as_int
from ..settings import SettingsStore
from ..tools import DANGEROUS_TOOLS, TOOL_SPECS, AppContext
from ..writeback_store import load_issues, load_last
from .memory import ProjectMemory
from .permissions import classify_software_tool

_MAX_TOOL_RESULT_CHARS = 16_000


@dataclass
class HubToolContext:
    """单次中台工具调用上下文。"""

    session_id: str
    game_dir: str
    cancel_event: threading.Event
    approved: bool = False
    is_subagent: bool = False
    run_subagent: Callable[..., dict[str, Any]] | None = None
    emit: Callable[[dict[str, Any]], None] | None = None
    update_plan: Callable[..., dict[str, Any]] | None = None
    read_artifact: Callable[..., dict[str, Any]] | None = None


@dataclass
class HubToolSpec:
    """中台可调用的工具定义。"""

    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any], HubToolContext], dict[str, Any]]
    risk_fn: Callable[[dict[str, Any], HubToolContext], tuple[str, str]]
    diff_fn: Callable[[dict[str, Any], HubToolContext], str] | None = None
    subagent_allowed: bool = False
    category: str = "core"

    def openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


def _static_risk(level: str, summary: str) -> Callable[[dict[str, Any], HubToolContext], tuple[str, str]]:
    def _fn(_args: dict[str, Any], _ctx: HubToolContext) -> tuple[str, str]:
        return level, summary

    return _fn


def truncate_tool_output(data: Any, max_chars: int = _MAX_TOOL_RESULT_CHARS) -> str:
    """把工具结果序列化为紧凑 JSON 并做长度保护，防止撑爆模型上下文。"""
    text = json.dumps(data, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 80] + f"\n... [输出已截断，原始长度 {len(text)} 字符]"


class HubToolRegistry:
    """Agent 中台工具注册中心（内置 + Phase 2/3 动态扩展 + Layer 1 自定义宏）。"""

    def __init__(
        self,
        *,
        ctx: AppContext,
        store: SettingsStore,
        runner: JobRunner,
        registry: dict[str, Callable[..., dict[str, Any]]],
        memory: ProjectMemory,
    ) -> None:
        self.ctx = ctx
        self.store = store
        self.runner = runner
        self.software_registry = registry
        self.memory = memory
        self._lock = threading.RLock()
        self._specs: dict[str, HubToolSpec] = {}
        self._register_phase1_builtins()

    def register(self, spec: HubToolSpec) -> None:
        with self._lock:
            self._specs[spec.name] = spec

    def unregister(self, name: str) -> None:
        with self._lock:
            self._specs.pop(name, None)

    def unregister_category(self, category: str) -> None:
        with self._lock:
            to_del = [k for k, v in self._specs.items() if v.category == category]
            for k in to_del:
                self._specs.pop(k, None)

    def get(self, name: str) -> HubToolSpec | None:
        with self._lock:
            return self._specs.get(name)

    def list_specs(self, *, subagent_only: bool = False) -> list[HubToolSpec]:
        with self._lock:
            specs = list(self._specs.values())
        if subagent_only:
            return [s for s in specs if s.subagent_allowed]
        return specs

    def openai_tools(self, *, subagent_only: bool = False) -> list[dict[str, Any]]:
        return [s.openai_schema() for s in self.list_specs(subagent_only=subagent_only)]

    def catalog_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "name": s.name,
                "description": s.description,
                "category": s.category,
                "subagent_allowed": s.subagent_allowed,
            }
            for s in self.list_specs()
        ]

    # ------------------------------------------------------------ Phase 1 内置工具
    def _register_phase1_builtins(self) -> None:
        self.register(HubToolSpec(
            name="get_project_overview",
            description="获取当前 ParaTranz 项目概览：项目信息、总翻译/审核进度、目录汇总、待复核数、本地 TM 与术语统计。",
            parameters={"type": "object", "properties": {}},
            risk_fn=_static_risk("L0", "读取项目概览"),
            handler=self._t_project_overview,
            subagent_allowed=True,
            category="platform",
        ))
        self.register(HubToolSpec(
            name="list_project_files",
            description="列出 ParaTranz 平台文件清单与各文件翻译/审核进度，支持按路径关键字过滤。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "可选：按目录或文件名子串过滤"},
                    "only_pending": {"type": "boolean", "description": "仅看还有未翻译词条的文件"},
                    "limit": {"type": "integer", "description": "最多返回条数，默认 50"},
                },
            },
            risk_fn=_static_risk("L0", "读取平台文件列表"),
            handler=self._t_list_files,
            subagent_allowed=True,
            category="platform",
        ))
        self.register(HubToolSpec(
            name="search_project_strings",
            description="检索 ParaTranz 平台词条（可按 file_id、stage 阶段、关键词过滤）。stage: 0未翻/1已翻/2有疑问/3已检查/5已审核。",
            parameters={
                "type": "object",
                "properties": {
                    "file_id": {"type": "integer", "description": "可选：限定平台文件 ID"},
                    "stage": {"type": "integer", "description": "可选：限定词条阶段（0/1/2/3/5）"},
                    "query": {"type": "string", "description": "可选：按 key/原文/译文子串过滤"},
                    "limit": {"type": "integer", "description": "最多返回条数（1~80，默认 25）"},
                },
            },
            risk_fn=_static_risk("L0", "检索平台词条"),
            handler=self._t_search_strings,
            subagent_allowed=True,
            category="platform",
        ))
        self.register(HubToolSpec(
            name="list_jobs",
            description="列出软件后台任务队列（JobRunner）最近任务的状态、耗时与摘要。",
            parameters={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "最多返回任务数，默认 20"},
                },
            },
            risk_fn=_static_risk("L0", "查看后台任务列表"),
            handler=self._t_list_jobs,
            subagent_allowed=True,
            category="jobs",
        ))
        self.register(HubToolSpec(
            name="inspect_job",
            description="查看单个后台任务的详细状态、结果报表与最近日志。",
            parameters={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "后台任务 ID"},
                    "log_tail": {"type": "integer", "description": "返回末尾多少条日志，默认 40"},
                },
                "required": ["job_id"],
            },
            risk_fn=_static_risk("L0", "查看任务详情"),
            handler=self._t_inspect_job,
            subagent_allowed=True,
            category="jobs",
        ))
        self.register(HubToolSpec(
            name="wait_job",
            description="等待某个后台任务完成（或达到超时），返回其最终状态、报表与末尾日志。",
            parameters={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "后台任务 ID"},
                    "timeout_seconds": {"type": "integer", "description": "最长等待秒数（1~600，默认 120）"},
                },
                "required": ["job_id"],
            },
            risk_fn=_static_risk("L0", "等待后台任务完成"),
            handler=self._t_wait_job,
            subagent_allowed=False,
            category="jobs",
        ))
        self.register(HubToolSpec(
            name="cancel_job",
            description="取消正在排队或运行中的后台任务。",
            parameters={
                "type": "object",
                "properties": {
                    "job_id": {"type": "string", "description": "要取消的后台任务 ID"},
                },
                "required": ["job_id"],
            },
            risk_fn=_static_risk("L1", "取消后台任务"),
            handler=self._t_cancel_job,
            subagent_allowed=False,
            category="jobs",
        ))
        self.register(HubToolSpec(
            name="list_blocked_queue",
            description="查看本地「待复核」队列中被占位符/规则拦截的译文与 Agent 复核意见。",
            parameters={
                "type": "object",
                "properties": {
                    "status": {"type": "string", "description": "pending / approved / rejected / all，默认 pending"},
                    "query": {"type": "string", "description": "可选：关键词筛选"},
                    "limit": {"type": "integer", "description": "最多返回条数（1~80，默认 25）"},
                },
            },
            risk_fn=_static_risk("L0", "查看待复核队列"),
            handler=self._t_list_blocked,
            subagent_allowed=True,
            category="platform",
        ))
        self.register(HubToolSpec(
            name="list_extractions",
            description="列出已安装的提取器（内置/导入/Agent 生成）与最近的提取记录列表。",
            parameters={"type": "object", "properties": {}},
            risk_fn=_static_risk("L0", "查看提取器与提取记录"),
            handler=self._t_list_extractions,
            subagent_allowed=True,
            category="extraction",
        ))
        self.register(HubToolSpec(
            name="get_writeback_report",
            description="查看指定提取记录的最近一次回写报告、语法检查与拦截明细（issues.json）。",
            parameters={
                "type": "object",
                "properties": {
                    "extraction_id": {"type": "string", "description": "提取记录 ID"},
                    "issue_limit": {"type": "integer", "description": "最多返回多少条拦截明细，默认 30"},
                },
                "required": ["extraction_id"],
            },
            risk_fn=_static_risk("L0", "查看回写报告与拦截明细"),
            handler=self._t_writeback_report,
            subagent_allowed=True,
            category="extraction",
        ))
        self.register(HubToolSpec(
            name="get_settings_summary",
            description="获取当前软件脱敏后的运行配置：模型路由、并发、演练模式、回写参数、中台权限档位与自修改开关状态。",
            parameters={"type": "object", "properties": {}},
            risk_fn=_static_risk("L0", "查看软件配置摘要"),
            handler=self._t_settings_summary,
            subagent_allowed=True,
            category="system",
        ))
        self.register(HubToolSpec(
            name="list_extensions",
            description="列出当前软件已挂载的本机技能（SKILL）与插件目录。",
            parameters={"type": "object", "properties": {}},
            risk_fn=_static_risk("L0", "查看已挂载本机技能与插件"),
            handler=self._t_list_extensions,
            subagent_allowed=True,
            category="extensions",
        ))
        self.register(HubToolSpec(
            name="read_extension_doc",
            description="按需读取某个本机技能或插件的完整 SKILL.md / 说明文档与附带脚本/参考文件清单。",
            parameters={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["skill", "plugin"], "description": "扩展类型"},
                    "id": {"type": "string", "description": "扩展 ID"},
                },
                "required": ["kind", "id"],
            },
            risk_fn=_static_risk("L0", "读取本机技能/插件文档"),
            handler=self._t_read_extension,
            subagent_allowed=True,
            category="extensions",
        ))
        self.register(HubToolSpec(
            name="read_project_memory",
            description="读取当前汉化项目的长期记忆（记录了游戏引擎特征、变量规范、提取/回写踩坑与用户偏好）。",
            parameters={"type": "object", "properties": {}},
            risk_fn=_static_risk("L0", "读取项目长期记忆"),
            handler=self._t_read_memory,
            subagent_allowed=True,
            category="memory",
        ))
        self.register(HubToolSpec(
            name="update_project_memory",
            description="把本轮确认的重要发现、游戏引擎规律、变量规则或用户定制偏好写入当前项目长期记忆。",
            parameters={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["append", "replace"], "description": "append 追加段落（推荐）或 replace 全文覆写"},
                    "heading": {"type": "string", "description": "append 模式下的小节标题"},
                    "content": {"type": "string", "description": "要写入的 Markdown 内容"},
                },
                "required": ["content"],
            },
            risk_fn=_static_risk("L1", "更新当前项目长期记忆"),
            handler=self._t_update_memory,
            subagent_allowed=False,
            category="memory",
        ))
        self.register(HubToolSpec(
            name="run_software_tool",
            description=(
                "调用 Paratranz Agent 的任意内置流水线/工具（通过统一 JobRunner 调度）。"
                "支持的工具包括：plan、translate、review、blocked_review、glossary、styleguide、run、"
                "sync_progress、sync_tm、extract、extractor_generate、extractor_improve、extraction_import、"
                "extraction_upload、extraction_sync、project_version、writeback、writeback_analyze、"
                "writeback_apply、qa_check。高危工具会自动触发对话内审批卡。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "tool": {"type": "string", "description": "软件工具名（如 translate / review / writeback / extract 等）"},
                    "args": {"type": "object", "description": "传给该工具的参数对象"},
                    "wait": {"type": "boolean", "description": "是否等待任务完成再返回（长任务如全量翻译可设 false 后台跑，默认 true）"},
                    "timeout_seconds": {"type": "integer", "description": "wait=true 时的最长等待秒数（默认 120）"},
                },
                "required": ["tool"],
            },
            risk_fn=self._risk_software_tool,
            diff_fn=self._diff_software_tool,
            handler=self._t_run_software_tool,
            subagent_allowed=False,
            category="pipeline",
        ))
        self.register(HubToolSpec(
            name="delegate_subagent",
            description=(
                "委派一个独立上下文窗口的子 Agent（走 agent_sub 路由，默认继承 agent 模型）去执行专项只读调研、"
                "平台数据分析、回写/提取排查或源码研究，只把精炼结论回传主对话，避免污染主上下文。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "role": {
                        "type": "string",
                        "description": "子 Agent 角色，如 researcher / extractor_analyst / qa_auditor / source_inspector",
                    },
                    "goal": {"type": "string", "description": "明确的任务目标、关注范围与期望输出格式"},
                    "max_steps": {"type": "integer", "description": "子 Agent 最大步数（1~10，默认 6）"},
                },
                "required": ["goal"],
            },
            risk_fn=_static_risk("L0", "委派只读调研子 Agent"),
            handler=self._t_delegate_subagent,
            subagent_allowed=False,
            category="orchestration",
        ))
        self.register(HubToolSpec(
            name="update_task_plan",
            description=(
                "创建或更新当前会话的结构化任务计划看板（跨轮次、跨上下文压缩与服务重启持久化）。"
                "复杂多步任务务必在开始与每完成关键阶段时调用，确保任务状态清晰、随时可无损续作。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "当前会话的核心任务目标（一句话明确）"},
                    "steps": {
                        "type": "array",
                        "description": "任务步骤列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "步骤短编号，如 s1 / s2"},
                                "title": {"type": "string", "description": "步骤标题"},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "completed", "blocked"],
                                    "description": "步骤状态",
                                },
                                "detail": {"type": "string", "description": "可选：阶段结果、关键路径或阻塞原因"},
                            },
                            "required": ["title", "status"],
                        },
                    },
                    "notes": {"type": "string", "description": "可选：关键约束、待确认事项或下一步提示"},
                },
                "required": ["steps"],
            },
            risk_fn=_static_risk("L0", "更新会话结构化任务计划"),
            handler=self._t_update_task_plan,
            subagent_allowed=False,
            category="orchestration",
        ))
        self.register(HubToolSpec(
            name="read_tool_artifact",
            description=(
                "按行号切片回看之前因过长被自动归档的工具输出全文（artifact_id 来自工具返回提示或微压缩存根）。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "artifact_id": {"type": "string", "description": "工具输出归档 ID"},
                    "start_line": {"type": "integer", "description": "起始行号（1-based，默认 1）"},
                    "max_lines": {"type": "integer", "description": "读取行数（1~400，默认 120）"},
                    "char_offset": {"type": "integer", "description": "可选：超长单行续读时的字符偏移（默认 0）"},
                },
                "required": ["artifact_id"],
            },
            risk_fn=_static_risk("L0", "读取工具输出归档切片"),
            handler=self._t_read_tool_artifact,
            subagent_allowed=True,
            category="orchestration",
        ))

    # ------------------------------------------------------------ 工具实现
    def _t_project_overview(self, _args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        st = self.software_registry["status"]()
        pid = int(self.store.load().project_id or 0)
        try:
            bk = self.ctx.store.blocked_list(project=pid or None, status="pending", limit=5)
            st["blocked_pending"] = bk.get("pending_count", 0)
        except Exception:  # noqa: BLE001
            st["blocked_pending"] = 0
        # 精简目录清单以免过大
        if isinstance(st.get("dirs"), list) and len(st["dirs"]) > 40:
            st["dirs_total"] = len(st["dirs"])
            st["dirs"] = st["dirs"][:40]
        return st

    def _t_list_files(self, args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        res = self.software_registry["files"]()
        files = list(res.get("files") or [])
        q = str(args.get("query") or "").strip().lower()
        only_pending = as_bool(args.get("only_pending"), name="only_pending", default=False)
        lim = max(1, min(200, as_int(args.get("limit"), name="limit", default=50)))
        if q:
            files = [f for f in files if q in str(f.get("name") or "").lower()]
        if only_pending:
            files = [f for f in files if int(f.get("pending") or 0) > 0]
        return {
            "total_matched": len(files),
            "files": files[:lim],
            "truncated": len(files) > lim,
        }

    def _t_search_strings(self, args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        self.ctx.guard()
        fid = as_int(args.get("file_id"), name="file_id", default=0) or None
        stage_raw = args.get("stage")
        stage = as_int(stage_raw, name="stage", default=-99) if stage_raw is not None else None
        q = str(args.get("query") or "").strip().lower()
        lim = max(1, min(80, as_int(args.get("limit"), name="limit", default=25)))

        items: list[dict[str, Any]] = []
        scanned = 0
        if fid is not None:
            pool = self.ctx.client.get_file_strings(fid)
            for s in pool:
                scanned += 1
                if stage is not None and int(s.stage) != stage:
                    continue
                if q and q not in (s.key or "").lower() and q not in (s.original or "").lower() and q not in (s.translation or "").lower():
                    continue
                items.append({
                    "id": s.id,
                    "file": s.file,
                    "key": s.key,
                    "stage": int(s.stage),
                    "original": (s.original or "")[:300],
                    "translation": (s.translation or "")[:300],
                    "context": (s.context or "")[:160],
                })
                if len(items) >= lim:
                    break
        else:
            for s in self.ctx.client.iter_strings(stage=stage, max_items=1500):
                scanned += 1
                if q and q not in (s.key or "").lower() and q not in (s.original or "").lower() and q not in (s.translation or "").lower():
                    continue
                items.append({
                    "id": s.id,
                    "file": s.file,
                    "key": s.key,
                    "stage": int(s.stage),
                    "original": (s.original or "")[:300],
                    "translation": (s.translation or "")[:300],
                    "context": (s.context or "")[:160],
                })
                if len(items) >= lim:
                    break
        return {"scanned": scanned, "count": len(items), "items": items}

    def _t_list_jobs(self, args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        lim = max(1, min(100, as_int(args.get("limit"), name="limit", default=20)))
        jobs = self.runner.list_jobs(limit=lim)
        return {
            "count": len(jobs),
            "jobs": [
                {
                    "id": j["id"],
                    "tool": j["tool"],
                    "status": j["status"],
                    "origin": j["origin"],
                    "duration": j.get("duration"),
                    "error": j.get("error"),
                    "result_keys": list((j.get("result") or {}).keys()) if isinstance(j.get("result"), dict) else [],
                }
                for j in jobs
            ],
        }

    def _t_inspect_job(self, args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        jid = str(args.get("job_id") or "").strip()
        j = self.runner.get(jid)
        if j is None:
            return {"ok": False, "error": f"找不到任务：{jid}"}
        tail_n = max(5, min(200, as_int(args.get("log_tail"), name="log_tail", default=40)))
        d = j.as_dict(with_logs=True)
        d["logs"] = (d.get("logs") or [])[-tail_n:]
        d["items"] = (d.get("items") or [])[-20:]
        return {"ok": True, "job": d}

    def _t_wait_job(self, args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        jid = str(args.get("job_id") or "").strip()
        timeout = max(1, min(600, as_int(args.get("timeout_seconds"), name="timeout_seconds", default=120)))
        deadline = time.monotonic() + timeout
        while True:
            j = self.runner.get(jid)
            if j is None:
                return {"ok": False, "error": f"找不到任务：{jid}"}
            if j.status not in ("queued", "running"):
                d = j.as_dict(with_logs=True)
                d["logs"] = (d.get("logs") or [])[-40:]
                d["items"] = (d.get("items") or [])[-20:]
                return {"ok": j.status == "done", "timed_out": False, "job": d}
            if tctx.cancel_event.is_set():
                return {"ok": False, "cancelled": True, "status": j.status, "job_id": jid}
            if time.monotonic() >= deadline:
                d = j.as_dict(with_logs=True)
                d["logs"] = (d.get("logs") or [])[-20:]
                return {"ok": False, "timed_out": True, "job": d}
            tctx.cancel_event.wait(0.35)

    def _t_cancel_job(self, args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        jid = str(args.get("job_id") or "").strip()
        ok = self.runner.cancel(jid)
        return {"ok": ok, "job_id": jid, "message": "已发送取消信号" if ok else "任务不存在或已结束"}

    def _t_list_blocked(self, args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        st = str(args.get("status") or "pending").strip().lower()
        q = str(args.get("query") or "").strip()
        lim = max(1, min(80, as_int(args.get("limit"), name="limit", default=25)))
        pid = int(self.store.load().project_id or 0) or None
        return self.ctx.store.blocked_list(project=pid, status=st, q=q, limit=lim, offset=0)

    def _t_list_extractions(self, _args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        extractors = [e.as_dict() for e in list_extractors(self.ctx.state_dir)]
        records = list_extraction_jobs(self.ctx.state_dir)[:30]
        return {"extractors": extractors, "extractions": records}

    def _t_writeback_report(self, args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        eid = str(args.get("extraction_id") or "").strip()
        lim = max(1, min(100, as_int(args.get("issue_limit"), name="issue_limit", default=30)))
        rec = None
        try:
            rec = get_extraction_job(self.ctx.state_dir, eid)
        except Exception:  # noqa: BLE001
            rec = None
        last = load_last(self.ctx.state_dir, eid)
        issues = load_issues(self.ctx.state_dir, eid)
        ext_log = ""
        try:
            ext_log = extraction_job_log(self.ctx.state_dir, eid)[-2000:]
        except Exception:  # noqa: BLE001
            ext_log = ""
        return {
            "extraction": rec,
            "writeback_last": last,
            "issues_total": len(issues),
            "issues": issues[:lim],
            "extraction_log_tail": ext_log,
        }

    def _t_settings_summary(self, _args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        m = self.store.load().masked()
        # 只保留关键决策字段，避免把整张表塞爆 token
        return {
            "project_id": m.get("project_id"),
            "has_token": m.get("has_token"),
            "dry_run": m.get("dry_run"),
            "per_run_limit": m.get("per_run_limit"),
            "batch_size": m.get("batch_size"),
            "batch_max_chars": m.get("batch_max_chars"),
            "tm_max_chars": m.get("tm_max_chars"),
            "blocked_mode": m.get("blocked_mode"),
            "writeback_out_dir": m.get("writeback_out_dir"),
            "writeback_mode": m.get("writeback_mode"),
            "writeback_min_stage": m.get("writeback_min_stage"),
            "hub_permission_mode": m.get("hub_permission_mode"),
            "hub_max_steps": m.get("hub_max_steps"),
            "hub_self_patch_enabled": m.get("hub_self_patch_enabled"),
            "effective_models": m.get("effective"),
            "effective_note": m.get("effective_note"),
            "routing": m.get("routing"),
            "providers": [
                {"id": p["id"], "name": p["name"], "enabled": p["enabled"], "has_key": p["has_key"],
                 "model_count": len(p.get("models") or [])}
                for p in (m.get("providers") or [])
            ],
        }

    def _t_list_extensions(self, _args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        active = self.ctx.extensions.active_for_agent()
        return {
            "count": len(active),
            "items": [
                {
                    "kind": e.kind,
                    "id": e.id,
                    "name": e.name,
                    "desc": (e.desc or "")[:200],
                    "source": e.source,
                    "has_scripts": e.has_scripts,
                    "has_references": e.has_references,
                }
                for e in active
            ],
        }

    def _t_read_extension(self, args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        kind = str(args.get("kind") or "skill").strip().lower()
        eid = str(args.get("id") or "").strip()
        try:
            return self.ctx.extensions.read_content(kind, eid, max_chars=10_000)
        except FileNotFoundError as exc:
            return {"ok": False, "error": str(exc)}

    def _t_read_memory(self, _args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        pid = int(self.store.load().project_id or 0)
        return self.memory.read(pid)

    def _t_update_memory(self, args: dict[str, Any], _tctx: HubToolContext) -> dict[str, Any]:
        pid = int(self.store.load().project_id or 0)
        mode = str(args.get("mode") or "append").strip().lower()
        content = str(args.get("content") or "")
        heading = str(args.get("heading") or "")
        if mode == "replace":
            res = self.memory.write(pid, content)
        else:
            res = self.memory.append(pid, content, heading=heading)
        return {"ok": True, "mode": mode, "project_id": pid, "total_chars": res.get("total_chars", len(res.get("content", "")))}

    def _risk_software_tool(self, args: dict[str, Any], _tctx: HubToolContext) -> tuple[str, str]:
        tname = str(args.get("tool") or "").strip()
        targs = args.get("args") if isinstance(args.get("args"), dict) else {}
        return classify_software_tool(tname, targs)

    def _diff_software_tool(self, args: dict[str, Any], _tctx: HubToolContext) -> str:
        tname = str(args.get("tool") or "").strip()
        targs = args.get("args") if isinstance(args.get("args"), dict) else {}
        lines = [f"工具：{tname}", "参数：", json.dumps(targs, ensure_ascii=False, indent=2)]
        return "\n".join(lines)

    def _t_run_software_tool(self, args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        tname = str(args.get("tool") or "").strip()
        valid = {spec["name"] for spec in TOOL_SPECS}
        if tname not in valid or tname not in self.software_registry:
            return {"ok": False, "error": f"未知软件工具：{tname}，可用工具：{sorted(valid)}"}

        raw_targs = args.get("args")
        targs = dict(raw_targs) if isinstance(raw_targs, dict) else {}
        bad_reserved = {"ctx", "job", "runner", "self", "kw"} & set(targs.keys())
        if bad_reserved:
            return {"ok": False, "error": f"工具参数包含保留字段：{sorted(bad_reserved)}"}

        # 若未显式传 game_dir 且会话已绑定游戏目录，对提取类工具自动带入
        if tctx.game_dir and tname in ("extract", "extractor_generate", "extractor_improve"):
            targs.setdefault("game_dir", tctx.game_dir)

        # 安全边界：模型自己塞的 accept_risk / confirm 不可信，只有经过中台审批卡批准
        # （或 L2 在已授权档位通过审批引擎校验）后才由后端显式注入
        targs.pop("accept_risk", None)
        targs.pop("confirm", None)
        if tctx.approved:
            if tname in DANGEROUS_TOOLS or tname in ("writeback", "extraction_sync", "writeback_apply"):
                targs["accept_risk"] = True
            if tname == "writeback_apply":
                targs["confirm"] = True

        # qa_check 属于轻量本地纯计算，直接同步返回（白名单过滤入参防 TypeError）
        if tname == "qa_check":
            return {
                "ok": True,
                "tool": tname,
                "result": self.software_registry["qa_check"](
                    original=str(targs.get("original") or ""),
                    translation=str(targs.get("translation") or ""),
                ),
            }

        job = self.runner.submit(tname, targs, origin="agent")
        wait = as_bool(args.get("wait"), name="wait", default=True)
        if not wait:
            return {
                "ok": True,
                "submitted": True,
                "job_id": job.id,
                "tool": tname,
                "status": job.status,
                "note": "任务已在后台提交，可随时调用 inspect_job 或 wait_job 查看进度。",
            }
        timeout = max(1, min(600, as_int(args.get("timeout_seconds"), name="timeout_seconds", default=120)))
        waited = self._t_wait_job({"job_id": job.id, "timeout_seconds": timeout}, tctx)
        waited["tool"] = tname
        waited["job_id"] = job.id
        return waited

    def _t_delegate_subagent(self, args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        if tctx.run_subagent is None:
            return {"ok": False, "error": "子 Agent 引擎未挂载"}
        role = str(args.get("role") or "researcher").strip() or "researcher"
        goal = str(args.get("goal") or "").strip()
        if not goal:
            return {"ok": False, "error": "缺少子 Agent 任务目标 goal"}
        max_steps = max(1, min(10, as_int(args.get("max_steps"), name="max_steps", default=6)))
        return tctx.run_subagent(role=role, goal=goal, max_steps=max_steps, parent_ctx=tctx)

    def _t_update_task_plan(self, args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        if tctx.update_plan is None:
            return {"ok": False, "error": "会话任务计划存储未挂载"}
        steps = args.get("steps")
        if not isinstance(steps, list):
            return {"ok": False, "error": "steps 必须是步骤数组"}
        plan = tctx.update_plan(
            goal=str(args.get("goal") or ""),
            steps=steps,
            notes=str(args.get("notes") or ""),
        )
        return {"ok": True, "plan": plan}

    def _t_read_tool_artifact(self, args: dict[str, Any], tctx: HubToolContext) -> dict[str, Any]:
        if tctx.read_artifact is None:
            return {"ok": False, "error": "工具输出归档仓库未挂载"}
        aid = str(args.get("artifact_id") or "").strip()
        if not aid:
            return {"ok": False, "error": "缺少 artifact_id"}
        start_line = max(1, as_int(args.get("start_line"), name="start_line", default=1))
        max_lines = max(1, min(400, as_int(args.get("max_lines"), name="max_lines", default=120)))
        char_offset = max(0, as_int(args.get("char_offset"), name="char_offset", default=0))
        try:
            return tctx.read_artifact(aid, start_line=start_line, max_lines=max_lines, char_offset=char_offset)
        except (FileNotFoundError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
