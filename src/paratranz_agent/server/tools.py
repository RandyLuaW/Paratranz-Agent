"""工具注册表：把五条 pipeline 包装成「可被 WebUI 按钮 / Agent 调用的动作」。

统一契约：
    fn(job, runner, **args) -> dict

`job` / `runner` 用于写日志与响应取消；返回值会被塞进 Job.result，
前端直接渲染。所有工具都从 `AppContext` 取 client/store/llm，
所以 WebUI 改配置后立刻生效（context 会按需重建）。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from ..client import ParaTranzClient
from ..config import AgentConfig, LLMCfg
from ..errors import BudgetExceeded
from ..llm import BaseLLM, FallbackLLM, UsageEvent, UnavailableLLM, build_llm
from ..pipelines import (
    BlockedReviewPipeline,
    GlossaryPipeline,
    PlanPipeline,
    ReviewPipeline,
    StyleGuidePipeline,
    TranslatePipeline,
)
from ..store import Store
from .extensions import ExtensionStore
from .jobs import ToolFailed, current_job
from ..risk import DANGEROUS_TOOLS, require_risk_ack as _require_risk_ack
from .logs import LogStore
from .params import as_bool, as_int
from .redact import make_redactor
from .settings import RuntimeSettings, SettingsStore, join_ref, normalize_reasoning_effort
from .usage import BudgetConfig, UsageStore

# --------------------------------------------------------------- 危险动作闸门
# 这几个工具会**在本机执行代码**或**覆盖用户文件**，必须拿到显式风险确认。
#
# 闸门刻意放在**工具层**而不是路由层：同一个工具还有另外两个入口——
# `POST /api/jobs {tool, args}`（通用任务口）与 `/api/agent`（模型给的步骤），
# 只在路由层校验会被绕过（审计实测：改走通用口，提取器照跑、任意代码照执行）。
# 放在这里之后，三条路共用同一道闸。

# 配置类错误：客户端改一下设置就能解决，不该按 500 报（见 app.py 的处理器）
class NotConfigured(RuntimeError):
    """缺少 Token / 项目编号这类「去设置页填一下就好」的状态。"""


def require_risk_ack(tool: str, accept_risk: object) -> None:
    """危险工具缺少显式确认时抛 `PermissionError`（任务终态 failed，拦在动手之前）。"""
    if tool in DANGEROUS_TOOLS:
        _require_risk_ack(tool, as_bool(accept_risk, name="accept_risk"))


class AppContext:
    """服务级上下文：按当前 settings 惰性构建 client / store / llm。"""

    def __init__(self, settings_store: SettingsStore, state_dir, mock: bool = False):
        self.settings_store = settings_store
        self.state_dir = state_dir
        self.mock = mock
        self.usage = UsageStore(state_dir / "usage.db")
        # 唯一脱敏器：LogStore / JobRunner / EventBus / app 异常处理器全部共用，
        # 覆盖 token / 旧 llm_key 与全部 providers[*].api_key，改配置立刻生效。
        self.redact = make_redactor(
            lambda: [self.settings.token, self.settings.llm_key]
            + [value for p in self.settings.providers for value in (p.api_key, p.proxy, *p.headers.values())]
        )
        self.logs = LogStore(
            state_dir / "logs",
            redactor=self.redact,
        )
        self.extensions = ExtensionStore(state_dir)
        self._lock = threading.Lock()
        # 写平台数据的互斥锁：批量/单条人工写与 worker 之外的入口共用，
        # 避免两次并发批量互相覆盖 stage（审计实测：后写覆盖前写、账本只剩一条）
        self.write_lock = threading.RLock()
        self._client: ParaTranzClient | None = None
        self._store: Store | None = None
        self._retired: list[ParaTranzClient] = []
        self._llms: dict[str, BaseLLM] = {}
        self._llm_fps: dict[str, tuple] = {}
        self._cfg_cache: tuple[RuntimeSettings, str, AgentConfig] | None = None
        self._fingerprint: tuple | None = None
        self._closers: list[Callable[[], None]] = []

    def register_closer(self, fn: Callable[[], None]) -> None:
        """登记随 AppContext.close() 一起释放的资源回调（如 HubEngine SQLite 句柄）。"""
        with self._lock:
            self._closers.append(fn)

    @property
    def settings(self) -> RuntimeSettings:
        return self.settings_store.load()

    def _fp(self) -> tuple:
        s = self.settings
        # `rate_limit_per_min` 必须进指纹：它被固化进 RateLimiter，
        # 不进指纹就等于「设置页把 420 改成 60、保存成功、实际还按 420 打」。
        return (
            s.project_id, s.token, s.base_url, s.rate_limit_per_min,
            s.llm_base_url, s.llm_model, s.llm_key,
        )

    def client_for(
        self,
        *,
        token: str,
        project_id: int,
        base_url: str,
        rate_limit_per_min: int,
    ) -> ParaTranzClient:
        """按**显式参数**建一个客户端（唯一构造点）。

        「测试连接」要用界面上正在填的值试，而不是已保存的那份 —— 否则
        「改了编号 → 点测试 → 报的还是上个编号的错」，用户永远对不上。
        这类临时客户端不进缓存、不落盘，调用方负责 close()。
        """
        if self.mock:
            # 演示/自测：内存假平台，状态落盘，命令之间连续
            from ..fake import FakeParaTranz

            return FakeParaTranz(
                persist_path=str(self.state_dir / "fake_platform.json")
            ).client()
        return ParaTranzClient(
            token=token,
            project_id=project_id or 1,
            base_url=base_url,
            rate_limit_per_min=rate_limit_per_min,
        )

    def _ensure(self) -> None:
        with self._lock:
            fp = self._fp()
            if self._fingerprint == fp and self._client is not None:
                return
            if self._client is not None:
                # **不立刻 close**：任务可能正拿着它发请求，
                # 中途保存设置会让正在跑的任务报 "client has been closed"。
                # 统一在 close() 时回收。
                self._retired.append(self._client)
            s = self.settings
            self._client = self.client_for(
                token=s.token,
                project_id=s.project_id or 1,
                base_url=s.base_url,
                rate_limit_per_min=s.rate_limit_per_min,
            )
            self._llms.clear()
            self._llm_fps.clear()
            if self._store is None:
                self._store = Store(self.state_dir / "agent.db")
                # 让账本知道"这笔记录属于哪个任务"：worker 线程里 current_job 有值，
                # 于是任务报表可以下钻到具体词条（谁写的、写了哪些）。
                self._store.set_job_provider(lambda: current_job.get()[0])
            self._fingerprint = fp

    def _on_usage(self, ev: UsageEvent) -> None:
        """每次模型调用后记账：归属到当前 job，并写一条 debug 日志。"""
        job_id, tool = current_job.get()
        info = self.usage.record(
            model=ev.model,
            prompt_tokens=ev.prompt_tokens,
            completion_tokens=ev.completion_tokens,
            cached_tokens=ev.cached_tokens,
            job_id=job_id,
            tool=tool,
            latency_ms=ev.latency_ms,
            ok=ev.ok,
        )
        self.logs.add(
            f"LLM {ev.model} in={ev.prompt_tokens} out={ev.completion_tokens} "
            f"${info['cost_usd']:.6f} {ev.latency_ms}ms",
            level="debug",
            job_id=job_id,
            source="usage",
        )

    @property
    def budget_cfg(self) -> BudgetConfig:
        return BudgetConfig.from_dict(self.settings.budget or {})

    def check_budget(self, *, job_id: str = "", task: str = "") -> dict[str, Any]:
        """预算检查。`model` 必须取**真正会用到的模型**。

        以前传的是 `settings.llm_model`（旧的单模型字段，默认 gpt-4o-mini），
        而 `usage.model` 列记的是路由解析出来的真实模型 ——
        `WHERE model=?` 永远匹配 0 行，「单模型每日预算」结构性永不触发。
        """
        got = self.settings.resolve_for(task)
        model = got[1].id if got else ""
        return self.usage.check_budget(self.budget_cfg, job_id=job_id, model=model)

    @property
    def client(self) -> ParaTranzClient:
        self._ensure()
        assert self._client is not None
        return self._client

    @property
    def store(self) -> Store:
        self._ensure()
        assert self._store is not None
        return self._store

    def llm_of(self, p, m) -> BaseLLM:
        """按 (provider, model) 取实例（「测试连接」用）。

        参数缺失或源没有 Key 时给带原因的占位实现：这条路径的失败原因与
        「路由没配好」不同，笼统说「尚未配置模型 API」会让人去改路由。
        """
        if p is None or m is None:
            return UnavailableLLM("测试连接缺少源或模型参数，请刷新页面后重试。")
        if not p.api_key:
            return UnavailableLLM(f"源 {p.id} 没有填写 API Key，无法测试连接。")
        return self._build_llm(p, m)

    def llm_for(
        self,
        task: str = "",
        *,
        model_ref: str = "",
        reasoning_effort: str | None = None,
    ) -> BaseLLM:
        """按任务（及可选会话级覆盖）取模型实例。

        解析不出可用模型时返回带**具体原因**的 `UnavailableLLM`
        （路由指向的模型被停用 / 源停用 / 目标不存在 / 没填 Key），而不是
        笼统的「尚未配置」——那句在「配了但配坏了」的场景里会把人引去重填 Key。

        配了 `routing.fallback` 且链上多于一项时返回 `FallbackLLM`：
        主模型**运行时**失败才切下一个，每次切换写一条 warn 日志
        （随任务日志一起落盘，不然就是「悄悄换了模型」）。
        """
        s = self.settings
        if model_ref:
            chain = s.chain_for_ref(model_ref)
            if not chain:
                return UnavailableLLM(s.ref_problem(model_ref))
        else:
            chain = s.chain_for(task)
            if not chain:
                return UnavailableLLM(s.routing_problem(task))

        if reasoning_effort is not None and reasoning_effort != "":
            eff = normalize_reasoning_effort(reasoning_effort)
        else:
            eff = s.effort_for(task)

        items = [
            (
                join_ref(p.id, m.id),
                self._build_llm(p, m, reasoning_effort=eff) if eff else self._build_llm(p, m),
            )
            for p, m in chain
        ]
        if len(items) == 1:
            return items[0][1]
        return FallbackLLM(items, on_switch=self._on_llm_switch)

    def _on_llm_switch(self, frm: str, to: str, exc: Exception) -> None:
        job_id, _ = current_job.get()
        reason = self.redact(str(exc))[:120]
        self.logs.add(
            f"模型 {frm} 调用失败（{type(exc).__name__}: {reason}），已切到 {to}",
            level="warn",
            job_id=job_id,
            source="model",
        )

    def _build_llm(self, p, m, *, reasoning_effort: str = "") -> BaseLLM:
        # 并发调用（多个 worker 同时首批）时，`_llms` 的读写必须加锁：
        # 无锁时可能建出两份实例，用量记账与 json 协商结果会分裂
        with self._lock:
            return self._build_llm_locked(p, m, reasoning_effort=reasoning_effort)

    def _build_llm_locked(self, p, m, *, reasoning_effort: str = "") -> BaseLLM:
        ref = join_ref(p.id, m.id)
        eff = (reasoning_effort or "").strip().lower()
        cache_key = f"{ref}@@{eff}" if eff else ref
        fp = (
            p.base_url, p.api_key, m.id, m.temperature, m.max_tokens,
            p.timeout, p.max_retries, p.concurrency, p.proxy, eff,
            tuple(sorted((m.extra_params or {}).items())),
            tuple(sorted((p.headers or {}).items())),
        )
        cached = self._llms.get(cache_key)
        if cached is not None and self._llm_fps.get(cache_key) == fp:
            return cached
        llm = build_llm(
            LLMCfg(
                base_url=p.base_url,
                model=m.id,
                api_key=p.api_key,
                temperature=m.temperature if m.temperature is not None else 0.2,
                max_tokens=m.max_tokens or 0,
                timeout=p.timeout,
                max_retries=p.max_retries,
                concurrency=p.concurrency,
                reasoning_effort=eff,
                extra_params=dict(m.extra_params or {}),
                headers=dict(p.headers or {}),
                proxy=p.proxy or "",
            )
        )
        llm.on_usage = self._on_usage
        self._llms[cache_key] = llm
        self._llm_fps[cache_key] = fp
        return llm

    @property
    def llm(self) -> BaseLLM:
        """默认 provider 的实例（兼容旧调用）。"""
        return self.llm_for("")

    def cfg_for(self, task: str = "") -> AgentConfig:
        """按任务取 pipeline 用的配置对象。

        `AgentConfig` 由 `RuntimeSettings` 现算（见 `to_agent_config`），
        缓存键用**设置对象本身**：`SettingsStore.load()` 每次保存都换新对象，
        所以对象身份变了就等于配置变了，不必再手写一份字段指纹
        （那种指纹漏一个字段就会读到旧配置，属于自己给自己埋坑）。
        """
        s = self.settings
        got = s.resolve_for(task)
        ref = join_ref(got[0].id, got[1].id) if got else ""
        hit = self._cfg_cache
        if hit is not None and hit[0] is s and hit[1] == ref:
            return hit[2]
        cfg = s.to_agent_config(self.state_dir, got)
        self._cfg_cache = (s, ref, cfg)
        return cfg

    @property
    def cfg(self) -> AgentConfig:
        """默认模型下的配置（`to_agent_config(..., None)` 等价于 `cfg_for("")`）。"""
        return self.cfg_for("")

    def guard(self) -> None:
        """写操作前的统一检查（凭据 / 演练模式 / 预算）。"""
        _guard(self)

    def close(self) -> None:
        with self._lock:
            closers = list(self._closers)
            self._closers.clear()
        for fn in closers:
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        with self._lock:
            if self._client:
                self._client.close()
                self._client = None
            for old in self._retired:      # 延迟回收的旧客户端（见 _ensure）
                try:
                    old.close()
                except Exception:  # noqa: BLE001 - 关闭失败不该挡住退出
                    pass
            self._retired.clear()
            if self._store:
                self._store.close()
                self._store = None
            self.usage.close()


@dataclass
class ToolSpec:
    name: str
    label: str
    description: str
    params: dict[str, str]  # 参数名 → 说明（前端据此渲染表单，Agent 据此理解）
    fn: Callable[..., dict]
    writes: bool  # 是否会写平台（前端据此标红/二次确认）


def agent_needs_confirm(tool: str) -> bool:
    """`/api/agent`（自然语言入口）是否必须拦住这个工具。

    判定依据是 **TOOL_SPECS 里的 `agent` 标记**（唯一来源，不再手维护第二份名单）：
    `allow` = 可以直接执行，`confirm` = 只给建议、由用户到页面手动执行。
    **缺标记、或工具名不认识，一律按「要确认」处理** —— 新增工具忘了标记时被拦住，
    而不是默默放行。这一条是拿真实绕过换来的：黑名单当初只写了 extract 系，
    于是 `writeback --in-place`（覆盖游戏原文件）和 `extraction_import`（不可撤回地
    往平台建词条）都能由模型一句话直接跑。
    """
    for spec in TOOL_SPECS:
        if spec["name"] == tool:
            return str(spec.get("agent", "confirm")) != "allow"
    return True


# --------------------------------------------------------------------- 工具实现
def budget_guard(ctx: AppContext, job, runner=None, *, task: str = "") -> None:
    """写操作前的预算护栏。stop 直接拦，warn 只记，downgrade 提示切备用模型。

    这是步骤前检查。翻译与校对的批次检查由 pipeline_options 注入，
    已在执行中的并发请求可能还会产生费用。
    """
    if job is None:
        return
    verdict = ctx.check_budget(job_id=job.id, task=task or job.tool)
    action = verdict.get("action", "ok")
    if action == "ok":
        return
    msg = verdict.get("reason") or "预算超限"
    ctx.usage.log_budget_event(
        verdict.get("scope", ""), msg, verdict.get("spent_usd", 0.0),
        verdict.get("limit_usd", 0.0), action,
    )
    ctx.logs.add(f"预算 {action}：{msg}", level="warn" if action != "stop" else "error",
                 job_id=job.id, source="budget")
    if runner:
        runner.log(job, f"预算：{msg}", level="warn" if action != "stop" else "error")
    if action == "stop":
        raise BudgetExceeded(f"{msg} —— 已按预算策略拦截，本次任务未执行")
    if action == "downgrade":
        fb = verdict.get("fallback_model") or "未配置"
        if runner:
            runner.log(job, f"建议切换到备用模型 {fb}（当前仅告警，不自动切换）", level="warn")


def _guard(ctx: AppContext) -> None:
    if ctx.mock:
        return
    s = ctx.settings
    if not s.token:
        raise NotConfigured("尚未配置 ParaTranz Token，请到「设置」页填写")
    if not s.project_id:
        raise NotConfigured("尚未配置项目编号，请到「设置」页填写")


def _dir_rollup(files: list) -> list[dict]:
    """按目录汇总——与 ParaTranz 文件页的分组方式保持一致。"""
    groups: dict[str, dict] = {}
    for f in files:
        d = groups.setdefault(
            f.dir, {"dir": f.dir, "files": 0, "total": 0, "translated": 0,
                    "checked": 0, "disputed": 0, "words": 0, "pending": 0}
        )
        d["files"] += 1
        d["total"] += f.total
        d["translated"] += f.translated
        d["checked"] += f.checked
        d["disputed"] += f.disputed
        d["words"] += f.words
        d["pending"] += f.pending
    out = list(groups.values())
    for d in out:
        d["percent"] = round(d["translated"] / d["total"] * 100, 1) if d["total"] else 0.0
    out.sort(key=lambda x: x["pending"], reverse=True)
    return out


def tool_status(ctx: AppContext, *, job=None, runner=None, **_: Any) -> dict:
    _guard(ctx)
    info = ctx.client.get_project()
    files = ctx.client.list_files()
    snapshot_at = time.time()
    total = sum(f.total for f in files)
    translated = sum(f.translated for f in files)
    checked = sum(f.checked for f in files)
    reviewed = sum(f.reviewed for f in files)
    disputed = sum(f.disputed for f in files)
    hidden = sum(getattr(f, "hidden", 0) for f in files)
    dirs = _dir_rollup(files)
    # 与目录表同源：FileItem.pending 已扣掉 hidden，保证 概览「待翻译」=== Σ目录待翻译
    pending = sum(d["pending"] for d in dirs)

    tasks: list = []
    tasks_error = ""
    try:
        tasks = ctx.client.list_tasks(page=1, page_size=100)
    except Exception as exc:  # noqa: BLE001 - 任务功能可能未开启
        # 项目没开 task 功能时这里是正常的空；但其它失败（网络/权限）也会走到
        # 这里。把它吞掉就等于报表里写「平台任务 0 个」—— 用户会以为真的没有。
        tasks_error = f"{type(exc).__name__}: {exc}"
    terms = 0
    terms_error = ""
    try:
        terms = sum(1 for _ in ctx.client.iter_terms())
    except Exception as exc:  # noqa: BLE001
        terms_error = f"{type(exc).__name__}: {exc}"

    return {
        "snapshot_at": snapshot_at,
        "project": {
            "id": info.id,
            "name": info.name,
            "source": info.source,
            "dest": info.dest,
            "game_version": getattr(info, "game_version", str((info.extra or {}).get("compatible") or "")),
            "project_version": getattr(info, "project_version", str((info.extra or {}).get("version") or "")),
            "task_enabled": bool(info.extra.get("task")),
            "review_mode": info.review_mode,
        },
        "progress": {
            "files": len(files),
            "total": total,
            "translated": translated,
            "checked": checked,
            "reviewed": reviewed,
            "disputed": disputed,
            "hidden": hidden,
            "pending": pending,
            "words": sum(f.words for f in files),
            "percent": round(translated / total * 100, 1) if total else 0.0,
        },
        "dirs": dirs,
        "tasks": [
            {
                "id": t.id,
                "title": t.title,
                "status": t.status,
                "files": len(t.taskFiles),
                # 任务里"还剩多少条没翻"：平台把任务一直挂在 status=0（未结项），
                # 只看 status 会把"早已译完的空任务"也算成进行中
                # （实测 8 个 status=0 的任务里，有 1 个的待翻译是 0）。
                "pending": sum(
                    max(0, (tf.total or 0) - (tf.translated or 0)) for tf in (t.taskFiles or [])
                ),
            }
            for t in tasks
        ],
        "task_summary": _task_summary(tasks),
        "terms": terms,
        "local_tm": ctx.store.tm_size(),
        "local_tm_stats": ctx.store.tm_stats(project=ctx.client.project_id),
        # 读不到就说读不到：0 和「没读出来」必须能区分
        "tasks_error": tasks_error,
        "terms_error": terms_error,
    }


def _task_summary(tasks: list) -> dict:
    """任务口径：未结项 / 其中还有待翻译 / 待翻译总条数。

    为什么不能只报 status=0 的个数：用户看到「8 个进行中」会以为有 8 个任务正在被处理。
    真实情况往往是历史任务一直没结项，其中一部分已经没有任何待翻译词条。
    """
    open_tasks = [t for t in tasks if t.status == 0]
    pending = {
        t.id: sum(max(0, (tf.total or 0) - (tf.translated or 0)) for tf in (t.taskFiles or []))
        for t in open_tasks
    }
    return {
        "open": len(open_tasks),
        "with_pending": sum(1 for v in pending.values() if v > 0),
        "pending_strings": sum(pending.values()),
    }


def tool_files(ctx: AppContext, *, job=None, runner=None, **_: Any) -> dict:
    _guard(ctx)
    files = ctx.client.list_files()
    rows = [
        {
            "id": f.id,
            "name": f.name,
            "dir": f.dir,
            "total": f.total,
            "translated": f.translated,
            "checked": f.checked,
            "disputed": f.disputed,
            "pending": f.pending,
            "percent": round(f.progress * 100, 1),
        }
        for f in sorted(files, key=lambda x: (x.dir, -x.pending))
    ]
    return {"files": rows, "dirs": _dir_rollup(files)}


# ------------------------------------------------- 五个流水线的公共编排
# 原先每个工具都重写一遍「闸门 + 预算 + 参数默认 + 构造流水线」。
# 前两件是所有写操作都必须做的，后两件只是取值，集中到这里；
# 各环节真正的差异（取材、执行、回收结果）留在各自的工具函数里。
_PIPELINES: dict[str, tuple[type, bool]] = {
    "plan": (PlanPipeline, False),
    "translate": (TranslatePipeline, True),
    "review": (ReviewPipeline, True),
    "blocked_review": (BlockedReviewPipeline, True),
    "glossary": (GlossaryPipeline, True),
    "styleguide": (StyleGuidePipeline, True),
}


def _preflight(ctx: AppContext, job, runner) -> None:
    """写操作前的统一检查：凭据与预算。"""
    _guard(ctx)
    budget_guard(ctx, job, runner)


def pipeline_options(ctx: AppContext, task: str, *, job_id: str = "") -> dict[str, Any]:
    opts: dict[str, Any] = {"system_prompt": ctx.settings.prompt_for(task)}
    if job_id and task in {"translate", "review", "blocked_review"}:
        def check() -> None:
            verdict = ctx.check_budget(job_id=job_id, task=task)
            if verdict.get("action") == "stop":
                raise BudgetExceeded(verdict.get("reason") or "预算超限，已停止本任务")

        opts["budget_check"] = check
    return opts


def _pipeline(ctx: AppContext, kind: str, *, job=None, runner=None):
    """按环节构造流水线。

    这三项必须**成套**出现：给哪个任务选模型（`llm_for`）、用哪套配置（`cfg_for`）、
    注入哪段提示词（`prompt_for`）。原先在四个工具里各写一遍——漏改一处，
    那个环节就会悄悄退回默认模型而没人发现。集中到这里，想漏也漏不了。

    `log=` 也必须在这里传：ReviewPipeline 的「二审进度 / 未判定 N / 失败批 M」
    全靠它，只在 CLI 传等于 WebUI 里把这些诊断直接丢掉。
    """
    cls, needs_llm = _PIPELINES[kind]
    if not needs_llm:
        return cls(ctx.client, ctx.cfg, ctx.store)
    llm = ctx.llm_for(kind)
    # 上一轮任务留下的降档说明属于上一轮：不清掉的话每份报表都会重复贴历史警告，
    # 用户分不清"这次又降档了"还是"早就降过"；若当前有多个并发任务共用同一 LLM，
    # 不在半途清空，避免擦掉另一个在飞任务的降档提示。
    notes = getattr(llm, "json_warnings", None)
    concurrent_busy = runner is not None and hasattr(runner, "running_count") and runner.running_count() > 1
    if isinstance(notes, list) and not concurrent_busy:
        notes.clear()
    kwargs = pipeline_options(ctx, kind, job_id=job.id if job and runner else "")
    if cls in (ReviewPipeline, TranslatePipeline, BlockedReviewPipeline, GlossaryPipeline, StyleGuidePipeline) and job is not None and runner is not None:
        kwargs["log"] = lambda msg: runner.log(job, msg)
    if cls in (TranslatePipeline, BlockedReviewPipeline) and job is not None and runner is not None:
        kwargs["cancel_check"] = lambda: runner.is_cancelled(job.id)
    if cls is BlockedReviewPipeline:
        kwargs["write_lock"] = ctx.write_lock
    return cls(ctx.client, ctx.cfg_for(kind), ctx.store, llm, **kwargs)


def _limit_of(ctx: AppContext, kw: dict) -> int:
    """单次运行条数上限：显式传参 > 设置页默认值。

    不能写成 `kw.get("limit") or 默认值`：`{"limit": 0}` 会被当成"没给"，于是按
    默认 200 条**真写平台**；`{"limit": "50"}` 会把字符串带进 `len(...) >= "50"`
    抛 TypeError。这里显式判 None 并转成整数。
    """
    v = kw.get("limit")
    if v is None or v == "":
        return ctx.settings.per_run_limit
    return as_int(v, name="limit")


def _dry_of(ctx: AppContext, kw: dict) -> bool:
    """是否演练：显式传参 > 设置页默认值。字符串 `"false"` 必须解析成 False。"""
    v = kw.get("dry_run")
    if v is None:
        return ctx.settings.dry_run
    return as_bool(v, name="dry_run")


def tool_plan(ctx: AppContext, *, job=None, runner=None, dry_run: Any = None, **_: Any) -> dict:
    _preflight(ctx, job, runner)
    dry = ctx.settings.dry_run if dry_run is None else as_bool(dry_run, name="dry_run")
    pipe = _pipeline(ctx, "plan", job=job, runner=runner)
    planned = pipe.build_plan()
    if job and runner:
        for p in planned:
            runner.log(job, f"计划：{p.summary()}")
    created = pipe.execute(planned, dry_run=dry)
    if job and runner and dry:
        runner.log(job, "演练模式：未创建任务")
    return {
        "planned": [{"title": p.title, "strings": p.strings, "mode": p.mode} for p in planned],
        "created": len(created),
        "dry_run": dry,
    }


def _is_hard_failure(stats: Any) -> bool:
    """「取材非空但一条没写」里，哪些属于真故障。

    故障证据：模型报错 / 全被 QA 拦 / 复查不可用 / 分块写回失败 /
    **模型回了但一条都没给**（`failed` 计数）。
    不属于故障：全被别人抢先翻译（force_overwrite=false 放过）——
    那是保护人工译文，报 failed 会让人以为软件坏了。
    """
    return bool(
        stats.errors or stats.blocked or stats.manual_risk
        or stats.write_chunks_failed or stats.failed
    )


def _why_nothing_written(stats: Any) -> str:
    """「取材非空但一条都没写」的确切原因。

    这句话存在的理由：真实事故里任务日志只有「处理 0 条」然后「完成」，
    用户完全无法判断是网关 400、是全被 QA 拦了、还是白名单没匹配上。
    """
    if stats.errors:
        return f"模型调用全部失败：{stats.errors[0]}"
    if stats.files_unmatched:
        return "translate.files 白名单没有匹配到任何文件，本轮没有取材"
    if stats.skipped_manual:
        return (
            f"{stats.skipped_manual} 条在取材之后已被他人翻译/改过 stage，"
            "按 force_overwrite=false 全部放过（这是保护人工译文，不是故障）"
        )
    if stats.manual_risk:
        return "写回前的人工译文复查不可用（网络/限流），为防覆盖人工译文，本轮整轮未写入"
    if stats.blocked:
        first = (stats.blocked_samples or [{}])[0]
        extra_disp = (
            f"（其中 {stats.blocked_disputed} 条已写入平台「有疑问」stage=2 并存入本地待复核队列）"
            if getattr(stats, "blocked_disputed", 0)
            else "（已存入本地「待复核」队列供人工审核）"
        )
        return (
            f"{stats.blocked} 条全部被 QA 拦下（占位符/控制符不一致或空译文），未写入已翻译{extra_disp}；"
            f"例：{str(first.get('reason') or '')[:80]}"
        )
    if stats.failed:
        return f"模型返回了，但 {stats.failed} 条都没给译文（id 对不上或 items 为空）"
    return f"取材 {stats.fetched} 条，但没有任何一条写入成功"


def _files_of(kw: dict) -> list[str] | None:
    """单次任务的文件/目录范围（`files` 参数）。

    语义与配置里的 `translate.files` 完全一致（精确相等或以 `项/` 开头），
    但只在这次任务里生效 —— Agent 说「只翻 overworld-town/loc-adultshop/」时
    走这里，而不是去改全局配置。
    """
    raw = kw.get("files")
    if not raw:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        raise ValueError("files 必须是字符串数组（文件名或目录前缀）")
    out: list[str] = []
    for x in raw[:50]:
        v = str(x or "").strip()
        if v:
            out.append(v)
    return out or None


def _ids_of(kw: dict) -> list[int] | None:
    """点名要处理的词条 id（WebUI 批量选择用）。最多 500 条。"""
    raw = kw.get("ids")
    if not raw:
        return None
    if not isinstance(raw, (list, tuple)):
        raise ValueError("ids 必须是数组（点名要重翻的词条 id 列表）")
    out: list[int] = []
    for x in raw[:500]:
        out.append(as_int(x, name="ids[i]"))
    return out or None


def tool_translate(ctx: AppContext, *, job=None, runner=None, **kw: Any) -> dict:
    _preflight(ctx, job, runner)
    limit, dry = _limit_of(ctx, kw), _dry_of(ctx, kw)
    ids = _ids_of(kw)
    files = _files_of(kw)
    if ids:
        # 点名要的就是"这些"，再按 per_run_limit 截断会静默少翻几条
        # （审计实测：ids=3 而 per_run_limit=2 → 只翻 2 条，日志还写"3 条"）。
        limit = len(ids)
    pipe = _pipeline(ctx, "translate", job=job, runner=runner)
    on_items = (lambda rows: runner.item(job, rows)) if (job and runner) else None
    if job and runner:
        scope = f"，范围 {'、'.join(files)}" if files else ""
        runner.log(
            job,
            f"点名重翻 {len(ids)} 条（只处理这些，不再按阶段取材）{scope}" if ids
            else f"拉取未翻译词条，上限 {limit} 条{scope}",
        )
    stats = pipe.run(limit=limit, dry_run=dry, on_items=on_items, ids=ids, files=files)
    out = stats.as_dict()
    out["samples"] = stats.blocked_samples[:20]
    # 演练模式下 written 恒为 0，"有没有产出"要看 would_write
    produced = stats.would_write if dry else stats.written
    if job and runner:
        tag = "（演练模式：仅预览，未写入平台）" if dry else ""
        written_txt = f"将写入 {stats.would_write} 条" if dry else f"写入 {stats.written} 条"
        # 一行里必须能看出「取材多少 / 写进去多少 / 失败多少」：
        # 只报 written 的老写法让"全程 0 条"和"翻完了"长得一模一样。
        disp_txt = f"（标有疑问 {stats.blocked_disputed}）" if getattr(stats, "blocked_disputed", 0) else ""
        runner.log(
            job,
            f"取材 {stats.fetched} 条 → {written_txt}{tag}；"
            f"TM 命中 {stats.tm_hit}，被拦 {stats.blocked}{disp_txt}，失败 {stats.failed}",
        )
        for note in stats.warnings:
            runner.log(job, note, level="warn")
        for err in stats.errors:
            runner.log(job, f"模型调用失败：{err}", level="error")
    if stats.fetched and not produced:
        # 取材了却一条没产出：分两种，别混着报。
        # ①有明确故障证据（模型报错/一条没回/全被 QA 拦/复查不可用/分块失败）→ 必须 failed；
        # ②只是"没活可干"（全被别人抢先翻译、>force_overwrite=false 放过）→ 不算失败，
        #    但也绝不能用一句「完成」糊过去，得把原因写进日志与结果。
        hard = _is_hard_failure(stats)
        if hard:
            raise ToolFailed(_why_nothing_written(stats), out)
        out["reason"] = _why_nothing_written(stats)
        if job and runner:
            runner.log(job, f"本轮没有写入任何条目：{out['reason']}", level="warn")
    if files and stats.files_unmatched:
        # 用户点名了范围却一个文件都没对上：这是范围写错/不存在，必须报错而不是
        # 悄悄退化成"全项目"或"没有待翻译"（真实事故：指定目录 6 条，实际翻了 200 条）
        raise ToolFailed(
            f"指定的范围没有匹配到任何文件：{'、'.join(files)}。"
            "请检查路径（应为平台里的文件全名或目录前缀，例如 overworld-town/loc-adultshop）",
            out,
        )
    if not stats.fetched:
        # 一条都没取到：不是失败，但也绝不能只显示「完成」——
        # 真实场景里这既可能是"项目已全部翻译"，也可能是阶段/文件/白名单条件不匹配，
        # 还可能是 min_length 把所有短句都跳过了（这一种以前根本没提，用户会以为平台空了）。
        if stats.files_unmatched:
            why = "translate.files 白名单没有匹配到任何文件"
        elif getattr(stats, "skipped_queued", 0):
            why = (
                f"当前未翻译词条中 {stats.skipped_queued} 条已暂存在「待复核」队列等待处理，"
                "本轮已自动跳过合并保留（请先到「待复核」页复核或使用 Agent 复核）"
            )
        elif stats.skipped_short:
            why = (
                f"取到的 {stats.skipped_short} 条原文都短于 translate.min_length，被整批跳过"
            )
        elif stats.manual_risk:
            why = "写前人工译文复查不可用，本轮未取材"
        else:
            why = "当前条件下没有未翻译词条（项目可能已全部翻译，或阶段已不是未翻译）"
        out["reason"] = why
        if job and runner:
            runner.log(job, f"没有取到可翻译的词条：{why}", level="warn")
    return out


def tool_blocked_review(ctx: AppContext, *, job=None, runner=None, **kw: Any) -> dict:
    from ..store import BLOCKED_KINDS

    _preflight(ctx, job, runner)
    limit, dry = _limit_of(ctx, kw), _dry_of(ctx, kw)
    ids = _ids_of(kw)
    kind = str(kw.get("kind") or "all").strip().lower()
    if kind not in BLOCKED_KINDS:
        raise ValueError(f"kind 只能是 {' / '.join(BLOCKED_KINDS)}")
    q = str(kw.get("q") or "").strip()
    if ids:
        limit = len(ids)
    pipe = _pipeline(ctx, "blocked_review", job=job, runner=runner)
    on_items = (lambda rows: runner.item(job, rows)) if (job and runner) else None
    if job and runner:
        got = ctx.settings.resolve_for("blocked_review")
        model_tag = f"（模型：{got[0].id}::{got[1].id}）" if got else ""
        limit_tag = "全部待复核" if limit <= 0 else f"上限 {limit} 条"
        scope_parts = []
        if kind != "all":
            scope_parts.append(f"分类={kind}")
        if q:
            scope_parts.append(f"关键词={q[:40]}")
        scope_tag = f"（{'，'.join(scope_parts)}）" if scope_parts else ""
        runner.log(
            job,
            f"开始 Agent 复核勾选的 {len(ids)} 条被拦译文{model_tag}" if ids
            else f"拉取待复核队列中的被拦译文{scope_tag}，{limit_tag}{model_tag}",
        )
    stats = pipe.run(ids=ids, limit=limit, kind=kind, q=q, dry_run=dry, on_items=on_items)
    out = stats.as_dict()
    if job and runner:
        tag = "（演练模式：仅预览，未改平台与队列）" if dry else ""
        written_txt = f"将写回 {stats.would_write} 条" if dry else f"已写回 {stats.written} 条"
        runner.log(
            job,
            f"取材 {stats.fetched} 条 → 原样放行 {stats.approved}，修正放行 {stats.fixed}，"
            f"留待人工 {stats.manual}（安全护栏拦下 {stats.guard_rejected}），"
            f"失败 {stats.failed}，{written_txt}{tag}",
        )
        for note in stats.warnings:
            runner.log(job, note, level="warn")
        for err in stats.errors:
            runner.log(job, f"拦截复核模型失败：{err}", level="error")
    if stats.fetched and not (stats.would_write if dry else stats.written) and not stats.manual and (
        stats.errors or stats.failed
    ):
        why = f"模型调用失败：{stats.errors[0]}" if stats.errors else f"{stats.failed} 条均未获得有效复核结果"
        raise ToolFailed(why, out)
    if not stats.fetched:
        why = "当前没有待复核的被拦译文"
        out["reason"] = why
        if job and runner:
            runner.log(job, why, level="info")
    return out


def tool_review(ctx: AppContext, *, job=None, runner=None, **kw: Any) -> dict:
    _preflight(ctx, job, runner)
    limit, dry = _limit_of(ctx, kw), _dry_of(ctx, kw)
    pipe = _pipeline(ctx, "review", job=job, runner=runner)
    on_items = (lambda rows: runner.item(job, rows)) if (job and runner) else None
    stats = pipe.run(
        task=kw.get("task"), limit=limit, dry_run=dry,
        include_disputed=as_bool(kw.get("include_disputed"), name="include_disputed"),
        on_items=on_items,
    )
    if job and runner:
        tag = "（演练模式：未改 stage）" if dry else ""
        changed = f"将改 {stats.would_write} 条" if dry else f"改 stage {stats.written} 条"
        runner.log(
            job,
            f"取材 {stats.fetched} 条 → 通过 {stats.passed}，打回 {stats.disputed}，{changed}{tag}；"
            f"QA 拦 {stats.qa_blocked}，模型打回 {stats.llm_blocked}，"
            f"未判定 {stats.skipped_no_verdict}，失败批 {stats.failed_batches}",
        )
        for note in stats.warnings:
            runner.log(job, note, level="warn")
        for err in stats.errors:
            runner.log(job, f"模型二审失败：{err}", level="error")
    out = stats.as_dict()
    out["samples"] = stats.samples[:20]
    # 一条 stage 都没改、却有二审失败/未判定 → 不能报"完成"
    if stats.fetched and not (stats.would_write if dry else stats.written) and (
        stats.errors or stats.failed_batches
    ):
        raise ToolFailed(
            f"{stats.failed_batches} 批模型二审失败（{stats.errors[0] if stats.errors else '原因未知'}），"
            f"本轮未改任何词条的状态",
            out,
        )
    return out


def tool_glossary(ctx: AppContext, *, job=None, runner=None, **kw: Any) -> dict:
    _preflight(ctx, job, runner)
    dry = _dry_of(ctx, kw)
    raw_inc = kw.get("include_mt")
    include_mt: bool | None = None if raw_inc is None else as_bool(raw_inc, name="include_mt")
    pipe = _pipeline(ctx, "glossary", job=job, runner=runner)
    on_items = (lambda rows: runner.item(job, rows)) if (job and runner) else None
    cands = pipe.build(include_mt=include_mt, on_items=on_items)
    auto_mt = False
    # 项目尚无已检查/已审核词条（stage=3/5），但已有已翻译词条（stage=1）时：
    # 用户未显式禁用 include_mt → 自动退到 stage=1 抽取，避免"已译 1000+ 条却抽 0 条术语"的假失效。
    if (
        include_mt is None
        and pipe.stats.get("pairs_final", 0) == 0
        and pipe.stats.get("available_mt", 0) > 0
    ):
        auto_mt = True
        include_mt = True
        msg = "项目尚无已检查/已审核词条（stage=3/5），自动改从已翻译词条（stage=1）抽取候选术语"
        if job and runner:
            runner.log(job, msg, level="warn")
        cands = pipe.build(include_mt=True, on_items=on_items)
        pipe.warnings.append(msg)

    if job and runner:
        st = pipe.stats
        runner.log(
            job,
            f"取材 {st.get('pairs', 0)} 条（定稿 {st.get('pairs_final', 0)} / 机翻 {st.get('pairs_mt', 0)}）→ "
            f"模型提议 {st.get('proposed', 0)} + 词频 {st.get('frequency', 0)} → "
            f"有效候选 {len(cands)} 条（未定译 {st.get('unresolved', 0)}）",
        )
        for err in pipe.errors:
            runner.log(job, err, level="error")

    if not cands and pipe.errors:
        raise ToolFailed(
            f"术语抽取失败：{pipe.errors[0]}",
            {**pipe.stats, "errors": list(pipe.errors), "warnings": list(pipe.warnings), "candidates": []},
        )
    if not cands and pipe.stats.get("pairs", 0) == 0:
        why = "当前项目没有带译文的词条（已翻译/已检查/已审核均为空），无法抽取术语"
        pipe.warnings.append(why)
        if job and runner:
            runner.log(job, why, level="warn")

    res = pipe.publish(
        cands,
        dry_run=dry,
        overwrite=as_bool(kw.get("overwrite"), name="overwrite"),
        include_mt=True if (include_mt or auto_mt) else include_mt,
        on_items=on_items,
    )
    if job and runner and dry:
        runner.log(job, "演练模式：未写入术语表")
    return {**res, "candidates": [c.as_import() for c in cands][:100]}


def tool_styleguide(ctx: AppContext, *, job=None, runner=None, **kw: Any) -> dict:
    _preflight(ctx, job, runner)
    dry = _dry_of(ctx, kw)
    pipe = _pipeline(ctx, "styleguide", job=job, runner=runner)
    on_items = (lambda rows: runner.item(job, rows)) if (job and runner) else None
    md = pipe.build(
        with_llm=as_bool(kw.get("with_llm") if kw.get("with_llm") is not None else True, name="with_llm"),
        on_items=on_items,
    )
    res = pipe.publish(md, dry_run=dry, on_items=on_items)
    if job and runner and dry:
        runner.log(job, "演练模式：未发布公告")
    return {**res, "markdown": md}


def tool_run(ctx: AppContext, *, job=None, runner=None, **kw: Any) -> dict:
    """全流程：分派 → 翻译 → 校对 → 术语 → 规范。

    这里**不再**做闸门与预算检查：下面每一步调用的工具自己会做（`_preflight`）。
    再多挡一遍只会让预算事件被重复记 6 次，日志里看不出真实原因。
    """
    out: dict[str, Any] = {}
    steps = [
        ("plan", tool_plan),
        ("translate", tool_translate),
        ("review", tool_review),
        ("glossary", tool_glossary),
        ("styleguide", tool_styleguide),
    ]
    for name, fn in steps:
        if job and runner:
            if runner.is_cancelled(job.id):
                runner.log(job, "已取消，停止后续步骤", level="warn")
                break
            runner.log(job, f"── {name} ──")
        try:
            out[name] = fn(ctx, job=job, runner=runner, **kw)
            if name in ("glossary", "styleguide") and isinstance(out[name], dict):
                # 全流程走的是未包装本体，注册表那层的 llm_notes 补不到这里
                notes = _llm_notes(ctx, name)
                if notes:
                    merged = list(out[name].get("llm_notes") or [])
                    out[name]["llm_notes"] = merged + [n for n in notes if n not in merged]
        except ToolFailed as exc:
            # 这一步"跑了但不算成功"：报表要留下（取材/失败/原因），
            # 否则全流程的结果里只剩一句 error，跟单跑该工具看到的东西对不上。
            out[name] = {**(exc.result or {}), "error": str(exc)}
            if job and runner:
                runner.log(job, f"{name} 未完成：{exc}", level="error")
        except Exception as exc:  # noqa: BLE001 - 单步失败不阻断后续
            out[name] = {"error": f"{type(exc).__name__}: {exc}"}
            if job and runner:
                runner.log(job, f"{name} 失败：{exc}", level="error")
    # 有任何环节没跑成就不能报 done：全流程最容易掩盖单步失败，
    # 界面只显示"完成"时，用户不会知道翻译其实一条没写成。
    bad = [k for k, v in out.items() if isinstance(v, dict) and v.get("error")]
    if bad:
        raise ToolFailed(f"全流程有 {len(bad)} 个环节未完成：{'、'.join(bad)}", out)
    return out


def tool_extract(
    ctx: AppContext,
    *,
    extractor_id: str = "",
    game_dir: str = "",
    options: dict[str, Any] | None = None,
    accept_risk: bool = False,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """跑提取器，把游戏目录里的词条抽成 JSONL（不碰平台）。"""
    from .extraction import run_extractor

    require_risk_ack("extract", accept_risk)

    if not extractor_id:
        raise ValueError("缺少 extractor_id")
    if not game_dir:
        raise ValueError("缺少 game_dir")
    if job and runner:
        runner.log(job, f"用 {extractor_id} 扫描 {game_dir}")
    res = run_extractor(ctx.state_dir, extractor_id, game_dir, options or {})
    if job and runner:
        if res.status == "done":
            runner.log(job, f"提取完成：{res.entries} 条（{res.duration_ms}ms）")
            for w in res.warnings:
                runner.log(job, w, level="warn")
        else:
            runner.log(job, f"提取失败：{res.error}", level="error")
    if res.status != "done":
        raise RuntimeError(res.error or "提取失败")
    return res.as_dict()


def tool_extraction_import(
    ctx: AppContext,
    *,
    extraction_id: str = "",
    file_id: int = 0,
    force: bool = False,
    dry_run: bool | None = None,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """把提取结果导入平台文件。

    平台语义：`POST /files/{fileId}/translation` 只更新**已存在**的词条，
    新增必须走 `POST /projects/{projectId}/strings`（逐条、需管理员）。
    所以这里先算差集，再逐条创建。
    """
    from .extraction import load_entries, normalize, validate

    # 闸门必须在本层：同一个工具还有 `POST /api/jobs {tool,args}` 与
    # `/api/agent` 两个入口，只在路由校验等于没校验（审计高危 1 的同一类问题）。
    _guard(ctx)
    dry = _dry_of(ctx, {"dry_run": dry_run})
    if not extraction_id:
        raise ValueError("缺少 extraction_id")
    if not file_id:
        raise ValueError("缺少 file_id")

    entries = load_entries(ctx.state_dir, extraction_id)
    report = validate(entries)
    merged, _ = normalize(entries)
    if report["errors"] and not force:
        raise RuntimeError(
            "校验有 " + str(report["stats"]["error_count"]) + " 个错误，先修或勾选强制导入"
        )

    def log(msg: str, level: str = "info") -> None:
        if job and runner:
            runner.log(job, msg, level=level)

    log("读取平台文件 " + str(file_id) + " 的现有词条…")
    existing = ctx.client.existing_keys(int(file_id))
    to_create = [e for e in merged if e["key"] not in existing]
    skipped = len(merged) - len(to_create)
    log(
        "已有 " + str(len(existing)) + " 个 key；需新增 " + str(len(to_create))
        + " 条，跳过已存在 " + str(skipped) + " 条"
    )

    if not to_create:
        log("没有需要新增的词条", level="warn")
        return {"created": 0, "skipped": skipped, "failed": [], "total": len(merged),
                "dry_run": dry}

    if dry:
        # 演练模式：该拉该算的都做了，就是不写。返回的数字仍是事实（"会新增多少"）。
        log("演练模式：不写入平台（将新增 " + str(len(to_create)) + " 条）", level="warn")
        return {"created": 0, "would_create": len(to_create), "skipped": skipped,
                "failed": [], "total": len(merged), "dry_run": True}

    res = ctx.client.create_strings(
        to_create,
        int(file_id),
        on_progress=lambda i, n: log("已创建 " + str(i) + "/" + str(n)),
    )
    created = res["created"]
    failed = res["failed"]
    log(
        "导入完成：新增 " + str(len(created)) + " 条，失败 " + str(len(failed))
        + " 条，跳过 " + str(skipped) + " 条",
        level="info" if not failed else "warn",
    )
    return {
        "created": len(created),
        "skipped": skipped,
        "failed": failed[:50],
        "failed_count": len(failed),
        "total": len(merged),
    }


def tool_extraction_upload(
    ctx: AppContext,
    *,
    extraction_id: str = "",
    filename: str = "",
    path: str = "",
    layout: str = "single",
    force: bool = False,
    dry_run: bool | None = None,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """把提取结果**上传为平台新文件**（`POST /files`）。

    支持两种布局（由 `layout` 切换，唯一上传入口）：
    - `single`（默认）：合并成一个 `{key: original}` JSON 文件，兼容旧工作流；
    - `mirror`：按原游戏目录 1:1 镜像拆成 `<rel.parent>/<rel.name>.json`，每文件以
      ParaTranz 标准 5 字段数组上传（保留 `context`）。
    """
    from pathlib import Path

    from .extraction import (
        export_paratranz_array,
        export_upload_json,
        group_entries_by_file,
        load_entries,
        normalize,
        validate,
    )

    # 与 import 同理：闸门放本层，三个入口共用
    _guard(ctx)
    dry = _dry_of(ctx, {"dry_run": dry_run})
    if not extraction_id:
        raise ValueError("缺少 extraction_id")
    mode = (layout or "single").strip().lower()
    if mode not in ("single", "mirror"):
        raise ValueError(f"未知的上传布局：{layout}（可选 single 或 mirror）")

    entries = load_entries(ctx.state_dir, extraction_id)
    report = validate(entries)
    merged, _ = normalize(entries)
    if report["errors"] and not force:
        raise RuntimeError(
            "校验有 " + str(report["stats"]["error_count"]) + " 个错误，先修或勾选强制上传"
        )

    def log(msg: str, level: str = "info") -> None:
        if job and runner:
            runner.log(job, msg, level=level)

    if mode == "single":
        name = (filename or "").strip() or "extract.json"
        if not name.lower().endswith(".json"):
            # 平台按扩展名挑解析器；名字对不上就会出现"传上去了但没词条"
            raise ValueError("上传文件名必须以 .json 结尾（平台按扩展名选解析器）")
        content = export_upload_json(merged)
        log(
            "准备上传 " + name + "：" + str(len(merged)) + " 条词条，"
            + str(len(content)) + " 字节" + ("，目录 " + path if path else "")
        )
        if dry:
            log("演练模式：不调用上传接口（内容 " + str(len(content)) + " 字节已就绪）",
                level="warn")
            return {"layout": "single", "file": None, "uploaded": 0,
                    "would_upload": len(merged), "bytes": len(content), "dry_run": True}

        item = ctx.client.create_file(name, content, path=path or "")
        log(f"平台已建文件 id={item.id} name={item.name}", level="info")
        return {
            "layout": "single",
            "file": {"id": item.id, "name": item.name, "path": path or ""},
            "uploaded": len(merged),
            "bytes": len(content),
            "dry_run": False,
        }

    # ---- mirror 模式：严格按原目录 1:1 一文件一表批量上传
    buckets, ungrouped = group_entries_by_file(merged)
    if not buckets:
        raise RuntimeError("没有任何带合法相对路径（<rel>::<locator>）的词条可供 1:1 镜像上传")

    base_prefix = (path or "").replace("\\", "/").strip("/")
    if base_prefix and (":" in base_prefix or ".." in base_prefix.split("/")):
        raise ValueError(f"非法的目标目录前缀（不允许含 .. 或冒号）：{path!r}")
    existing_names = {f.name.replace("\\", "/").strip("/") for f in ctx.client.list_files()}

    plan: list[dict[str, Any]] = []
    skipped_existing: list[str] = []
    total_bytes = 0
    for rel, rows in buckets.items():
        if not rows:
            continue
        p_obj = Path(rel)
        rel_dir = "" if p_obj.parent.as_posix() in ("", ".") else p_obj.parent.as_posix()
        target_dir = "/".join(seg for seg in (base_prefix, rel_dir) if seg)
        fname = f"{p_obj.name}.json"
        full_name = f"{target_dir}/{fname}" if target_dir else fname
        blob = export_paratranz_array(rows)
        total_bytes += len(blob)
        if full_name in existing_names:
            skipped_existing.append(full_name)
            continue
        plan.append({
            "source": rel,
            "path": target_dir,
            "filename": fname,
            "full_name": full_name,
            "count": len(rows),
            "bytes": len(blob),
            "blob": blob,
        })

    would_strings = sum(x["count"] for x in plan)
    log(
        f"1:1 镜像上传计划：共 {len(buckets)} 个源文件，待新建 {len(plan)} 个（{would_strings} 条），"
        f"跳过已存在 {len(skipped_existing)} 个"
        + (f"，无法归类 {len(ungrouped)} 条" if ungrouped else "")
    )
    if dry:
        log("演练模式：不调用上传接口", level="warn")
        return {
            "layout": "mirror",
            "dry_run": True,
            "file_count": len(plan),
            "uploaded": 0,
            "would_upload": would_strings,
            "bytes": total_bytes,
            "skipped_existing": skipped_existing,
            "skipped_ungrouped": len(ungrouped),
            "files": [{k: v for k, v in x.items() if k != "blob"} for x in plan[:100]],
        }

    from concurrent.futures import ThreadPoolExecutor, as_completed
    import time as _time

    created_files: list[dict[str, Any]] = []
    failed_files: list[dict[str, str]] = []
    uploaded_strings = 0
    t0 = _time.monotonic()
    workers = max(1, min(6, len(plan)))
    if workers > 1:
        log(f"开始并发上传 {len(plan)} 个文件（并发度 {workers}，受限流保护）…")

    def _upload_one(spec: dict[str, Any]) -> tuple[dict[str, Any], Any, Exception | None]:
        if job and runner and runner.is_cancelled(job.id):
            return spec, None, None
        try:
            item = ctx.client.create_file(spec["filename"], spec["blob"], path=spec["path"])
            return spec, item, None
        except Exception as exc:  # noqa: BLE001 - 单文件失败不阻断其余文件，全部记入报告
            return spec, None, exc

    done_n = 0
    cancelled_n = 0
    if workers == 1:
        for spec in plan:
            if job and runner and runner.is_cancelled(job.id):
                cancelled_n = len(plan) - done_n
                break
            _, item, exc = _upload_one(spec)
            done_n += 1
            if exc is not None:
                failed_files.append({"file": spec["full_name"], "error": str(exc)})
                log(f"上传失败 {spec['full_name']}：{exc}", level="error")
            elif item is not None:
                created_files.append({"id": item.id, "name": item.name, "count": spec["count"]})
                uploaded_strings += spec["count"]
                log(f"已上传 {done_n}/{len(plan)}：{item.name}（{spec['count']} 条）")
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_upload_one, spec) for spec in plan]
            for fut in as_completed(futs):
                spec, item, exc = fut.result()
                if item is None and exc is None:
                    cancelled_n += 1
                    continue
                done_n += 1
                if exc is not None:
                    failed_files.append({"file": spec["full_name"], "error": str(exc)})
                    log(f"上传失败 {spec['full_name']}：{exc}", level="error")
                elif item is not None:
                    created_files.append({"id": item.id, "name": item.name, "count": spec["count"]})
                    uploaded_strings += spec["count"]
                    if done_n == 1 or done_n % 10 == 0 or done_n == len(plan):
                        log(f"已上传 {done_n}/{len(plan)}：{item.name}（{spec['count']} 条）")
    if cancelled_n:
        log(f"已取消，跳过剩余 {cancelled_n} 个文件上传", level="warn")
    elapsed = round(_time.monotonic() - t0, 1)
    log(
        f"镜像上传结束：成功 {len(created_files)} 文件（{uploaded_strings} 条），"
        f"失败 {len(failed_files)}，耗时 {elapsed}s"
    )

    out = {
        "layout": "mirror",
        "dry_run": False,
        "file_count": len(created_files),
        "uploaded": uploaded_strings,
        "bytes": total_bytes,
        "created_files": created_files[:100],
        "skipped_existing": skipped_existing,
        "skipped_ungrouped": len(ungrouped),
        "failed_files": failed_files[:50],
        "failed_count": len(failed_files),
    }
    if plan and not created_files and failed_files:
        raise ToolFailed(
            f"1:1 镜像上传全部失败（{len(failed_files)} 个文件，首错：{failed_files[0]['error']}）",
            out,
        )
    return out


def tool_project_version(
    ctx: AppContext,
    *,
    game_version: str | None = None,
    project_version: str | None = None,
    dry_run: Any = None,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """读取或更新 ParaTranz 项目设置中的游戏兼容版本（extra.compatible）与项目版本（extra.version）。"""
    _guard(ctx)
    info = ctx.client.get_project()
    before = {
        "game_version": info.game_version,
        "project_version": info.project_version,
    }
    if game_version is None and project_version is None:
        return {"ok": True, "updated": False, "dry_run": False, "before": before, "after": before}

    gv = None if game_version is None else str(game_version).strip()
    pv = None if project_version is None else str(project_version).strip()
    if gv is not None and len(gv) > 128:
        raise ValueError("游戏版本号过长（上限 128 字符）")
    if pv is not None and len(pv) > 128:
        raise ValueError("项目版本号过长（上限 128 字符）")

    planned = {
        "game_version": gv if gv is not None else before["game_version"],
        "project_version": pv if pv is not None else before["project_version"],
    }
    dry = _dry_of(ctx, {"dry_run": dry_run})
    if dry:
        if job and runner:
            runner.log(
                job,
                f"演练模式：将更新项目版本 游戏={planned['game_version'] or '（空）'}，"
                f"项目={planned['project_version'] or '（空）'}",
                level="warn",
            )
        return {"ok": True, "updated": False, "dry_run": True, "before": before, "after": planned}

    updated = ctx.client.update_project_version(game_version=gv, project_version=pv)
    after = {
        "game_version": updated.game_version,
        "project_version": updated.project_version,
    }
    msg = (
        f"已更新平台项目版本：游戏版本「{before['game_version'] or '空'} → {after['game_version'] or '空'}」，"
        f"项目版本「{before['project_version'] or '空'} → {after['project_version'] or '空'}」"
    )
    ctx.logs.add(msg, source="project")
    if job and runner:
        runner.log(job, msg)
    return {"ok": True, "updated": True, "dry_run": False, "before": before, "after": after}


def tool_extraction_sync(
    ctx: AppContext,
    *,
    extraction_id: str = "",
    mode: str = "incremental",
    layout: str = "mirror",
    path: str = "",
    scope_dir: str = "",
    include_subdirs: Any = True,
    only_files: Any = None,
    file_id: int | None = None,
    migrate_translations: str = "cross_file",
    migrated_stage: str = "preserve",
    original_change_policy: str = "keep_disputed",
    delete_removed_files: Any = False,
    game_version: str | None = None,
    project_version: str | None = None,
    force: Any = False,
    use_cache: Any = True,
    accept_risk: Any = False,
    dry_run: Any = None,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """游戏版本更新增/减量同步（工具层唯一执行入口，带破坏性操作硬闸门）。"""
    from .extraction import execute_version_sync

    _guard(ctx)
    dry = _dry_of(ctx, {"dry_run": dry_run})
    if not extraction_id:
        raise ValueError("缺少 extraction_id")
    mode_clean = str(mode or "incremental").strip().lower()
    del_removed = as_bool(delete_removed_files, name="delete_removed_files")
    force_flag = as_bool(force, name="force")
    inc_subdirs_flag = as_bool(True if include_subdirs is None else include_subdirs, name="include_subdirs", default=True)
    use_cache_flag = as_bool(True if use_cache is None else use_cache, name="use_cache", default=True)
    fid = as_int(file_id, name="file_id") if file_id not in (None, "", 0, "0") else None

    # 工具层硬闸门：任何会真实删除平台词条或文件的同步，必须显式确认风险，
    # 堵死绕过专用路由直接调 POST /api/jobs 或 /api/agent 的路径。
    if not dry and (mode_clean == "sync" or del_removed) and not as_bool(accept_risk, name="accept_risk"):
        raise PermissionError(
            "全量减量同步（mode=sync）或删除平台移除文件会不可逆删除平台词条/文件，"
            "必须显式确认风险（accept_risk=true）"
        )

    def log(msg: str, level: str = "info") -> None:
        if job and runner:
            runner.log(job, msg, level=level)

    cancel_cb = (lambda: runner.is_cancelled(job.id)) if (job and runner) else None
    with ctx.write_lock:
        res = execute_version_sync(
            ctx.client,
            ctx.state_dir,
            extraction_id,
            store=ctx.store,
            mode=mode_clean,
            layout=str(layout or "mirror").strip().lower(),
            path=str(path or ""),
            scope_dir=str(scope_dir or ""),
            include_subdirs=inc_subdirs_flag,
            only_files=only_files,
            file_id=fid,
            migrate_translations=str(migrate_translations or "cross_file").strip().lower(),
            migrated_stage=str(migrated_stage or "preserve").strip().lower(),
            original_change_policy=str(original_change_policy or "keep_disputed").strip().lower(),
            delete_removed_files=del_removed,
            game_version=game_version,
            project_version=project_version,
            force=force_flag,
            use_cache=use_cache_flag,
            dry_run=dry,
            cancel_check=cancel_cb,
            log=log,
        )

    if not dry and res.get("failed_count", 0) > 0:
        first_err = (res.get("failed_files") or [{}])[0].get("error", "")
        raise ToolFailed(
            f"版本同步有 {res['failed_count']} 项失败（首错：{str(first_err)[:140]}）",
            res,
        )
    return res


def tool_extractor_generate(
    ctx: AppContext,
    *,
    game_dir: str = "",
    hint: str = "",
    accept_risk: bool = False,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """让模型扫描游戏目录并写出提取器，落盘后自动试跑。"""
    from .extractor_agent import generate

    require_risk_ack("extractor_generate", accept_risk)

    if not game_dir:
        raise ValueError("缺少 game_dir")
    log = (lambda m: runner.log(job, m)) if (job and runner) else None
    res = generate(
        ctx.llm_for("extractor"),
        ctx.state_dir,
        game_dir,
        hint,
        on_log=log,
        extensions=getattr(ctx, "extensions", None),
    )
    if job and runner:
        t = res["trial"]
        runner.log(
            job,
            "生成 " + res["extractor"]["id"] + "，试跑"
            + ("成功：" + str(t.get("entries", 0)) + " 条" if t.get("ok")
               else "失败：" + str(t.get("error", ""))[:120]),
            level="info" if t.get("ok") else "warn",
        )
    return res


def tool_extractor_improve(
    ctx: AppContext,
    *,
    extractor_id: str = "",
    game_dir: str = "",
    feedback: str = "",
    accept_risk: bool = False,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """在现有提取器上继续改进（备份旧脚本后覆写并试跑）。"""
    from .extractor_agent import improve

    require_risk_ack("extractor_improve", accept_risk)

    if not extractor_id:
        raise ValueError("缺少 extractor_id")
    if not game_dir:
        raise ValueError("缺少 game_dir")
    log = (lambda m: runner.log(job, m)) if (job and runner) else None
    res = improve(
        ctx.llm_for("extractor"),
        ctx.state_dir,
        extractor_id,
        game_dir,
        feedback,
        on_log=log,
        extensions=getattr(ctx, "extensions", None),
    )
    if job and runner:
        t = res["trial"]
        runner.log(
            job,
            "改进 " + extractor_id + "，试跑"
            + ("成功：" + str(t.get("entries", 0)) + " 条" if t.get("ok")
               else "失败：" + str(t.get("error", ""))[:120]),
            level="info" if t.get("ok") else "warn",
        )
    return res


def tool_writeback(
    ctx: AppContext,
    *,
    extraction_id: str = "",
    min_stage: int | None = None,
    out_dir: str | None = None,
    mode: str | None = None,
    in_place: Any = False,
    accept_risk: Any = False,
    dry_run: Any = None,
    platform_file: int = 0,
    special_dir: str = "",
    check_placeholders: Any = None,
    syntax_check: Any = True,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """把平台上确认过的译文回写到游戏文件（提取的反向链路）。

    危险点在于 `in_place=True`：会直接覆盖游戏文件。所以要 `accept_risk`
    显式确认（与提取、导入一致的两道闸：前端弹窗 + 后端硬拦），
    并且原地写之前一定先备份到 state 目录。

    三项默认值（门槛 / 形式 / 输出目录）跟随设置页：以前这里是硬编码默认值，
    只有前端弹窗会预填，于是走 `POST /api/jobs {tool:"writeback"}` 时设置页
    填的三项被完全忽略 —— 「保存成功但不生效」。
    """
    from ..writeback import WritebackError, run_writeback
    from ..writeback.pipeline import normalize_placeholder_mode

    _guard(ctx)
    s = ctx.settings
    # 演练模式是全局开关：显式传参优先，没传就跟随设置页，
    # 这样 `POST /api/jobs` 直投也不会绕过它。
    dry = _dry_of(ctx, {"dry_run": dry_run})
    in_place_flag = as_bool(in_place, name="in_place")
    raw_ph = (
        getattr(s, "writeback_placeholder_mode", "safe")
        if check_placeholders is None
        else check_placeholders
    )
    ph_mode = normalize_placeholder_mode(raw_ph)
    syntax_flag = as_bool(
        True if syntax_check is None else syntax_check,
        name="syntax_check",
    )
    if not extraction_id:
        raise ValueError("缺少 extraction_id")
    if in_place_flag and not dry and not as_bool(accept_risk, name="accept_risk"):
        raise PermissionError("原地修改游戏文件必须显式确认（accept_risk）")
    stage = int(min_stage if min_stage is not None else s.writeback_min_stage)
    out = (out_dir if out_dir is not None else s.writeback_out_dir) or ""
    wb_mode = (mode or s.writeback_mode or "mirror").strip()

    def log(msg: str, level: str = "info") -> None:
        if job and runner:
            runner.log(job, msg, level=level)

    try:
        rep = run_writeback(
            client=ctx.client,
            state_dir=ctx.state_dir,
            job_id=extraction_id,
            min_stage=stage,
            out_dir=out,
            mode=wb_mode,
            in_place=in_place_flag,
            dry_run=dry,
            platform_file=int(platform_file) or None,
            special_dir=str(special_dir or "").strip(),
            check_placeholders=ph_mode,
            syntax_check=syntax_flag,
            log=log,
        )
    except WritebackError as exc:
        log(str(exc), level="error")
        raise RuntimeError(str(exc)) from exc
    report = rep.as_dict()
    # 落一份报告与完整问题明细：job 日志在内存里，进程重启就没了，界面与诊断 Agent 要能事后回看
    from .extraction import ExtractionError
    from .writeback_store import save_run

    try:
        save_run(ctx.state_dir, extraction_id, report, rep.issues_full)
    except (OSError, ValueError, ExtractionError) as exc:  # 报告存不下来不该让任务失败
        log(f"报告落盘失败：{exc}", level="warn")
    return report


def tool_sync_progress(
    ctx: AppContext,
    *,
    file_ids: Any = None,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """触发 ParaTranz 文件统计进度重算（等价于平台文件管理的「修复进度」）。"""
    _guard(ctx)
    fids: list[int] | None = None
    if file_ids:
        if not isinstance(file_ids, (list, tuple)):
            raise ValueError("file_ids 必须是整数数组")
        fids = [as_int(x, name="file_ids[i]") for x in file_ids[:2000] if as_int(x, name="file_ids[i]") > 0]

    def log(msg: str, level: str = "info") -> None:
        if job and runner:
            runner.log(job, msg, level=level)

    log(f"开始同步平台文件进度（{'指定 ' + str(len(fids)) + ' 个文件' if fids else '全部文件'}）…")
    res = ctx.client.sync_file_progress(
        fids,
        on_progress=lambda done, total: log(f"修复进度 {done}/{total}…"),
    )
    if res.get("forbidden"):
        raise ToolFailed("当前账号权限不足（需要管理员权限才能触发平台文件进度重算）", res)
    log(
        f"文件进度修复完成：成功 {res['synced']}/{res['total']}"
        + (f"，失败 {len(res['failed'])}" if res.get("failed") else ""),
        level="info" if not res.get("failed") else "warn",
    )
    return {"ok": not res.get("failed"), **res}


def tool_sync_tm(
    ctx: AppContext,
    *,
    min_stage: Any = 3,
    files: Any = None,
    max_items: Any = 50000,
    placeholder_mode: Any = None,
    dry_run: Any = False,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """从 ParaTranz 拉取高质量译文预热本地 FTS5 翻译记忆（只读平台、只写本地 agent.db）。"""
    from ..pipelines.tm_sync import sync_tm_from_platform

    _guard(ctx)
    st_min = 3 if min_stage in (None, "") else as_int(min_stage, name="min_stage")
    cap = 50000 if max_items in (None, "") else as_int(max_items, name="max_items")
    dry = False if dry_run is None else as_bool(dry_run, name="dry_run")

    file_list: list[str] | None = None
    if isinstance(files, str) and files.strip():
        file_list = [x.strip() for x in files.split(",") if x.strip()]
    elif isinstance(files, (list, tuple)):
        file_list = [str(x).strip() for x in files if str(x).strip()]

    ph_mode = str(
        placeholder_mode if placeholder_mode not in (None, "")
        else (ctx.settings.writeback_placeholder_mode or "safe")
    ).strip().lower()

    def log(msg: str) -> None:
        if job and runner:
            runner.log(job, msg)

    cancel = (lambda: runner.is_cancelled(job.id)) if (job and runner) else None
    stats = sync_tm_from_platform(
        ctx.client,
        ctx.store,
        min_stage=st_min,
        files=file_list,
        max_items=cap,
        dry_run=dry,
        placeholder_mode=ph_mode,
        log=log,
        cancel_check=cancel,
    )
    return {"ok": True, **stats.as_dict()}


def tool_writeback_analyze(
    ctx: AppContext,
    *,
    extraction_id: str = "",
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """回写分析 Agent（纯只读）：查阅游戏源码与词条文件，定位未写入/占位符拦截根因并给出可审批修复方案。"""
    from .writeback_agent import analyze_writeback

    _guard(ctx)
    if not extraction_id:
        raise ValueError("缺少 extraction_id")
    # 优先复用拦截复核独立路由模型，未单独配置时自动走默认模型路由
    llm = ctx.llm_for("blocked_review")

    def log(msg: str) -> None:
        if job and runner:
            runner.log(job, msg)

    return analyze_writeback(
        llm=llm,
        state_dir=ctx.state_dir,
        extraction_id=extraction_id,
        store=ctx.store,
        client=ctx.client,
        project_id=ctx.client.project_id,
        log=log,
    )


def tool_writeback_apply(
    ctx: AppContext,
    *,
    extraction_id: str = "",
    action_id: str = "",
    action: dict[str, Any] | None = None,
    confirm: Any = False,
    accept_risk: Any = False,
    dry_run: Any = None,
    job=None,
    runner=None,
    **_: Any,
) -> dict:
    """执行回写分析 Agent 给出的修复方案（工具层硬闸门：必须 confirm=true）。"""
    from .writeback_agent import apply_writeback_action
    from .writeback_store import load_analysis

    _guard(ctx)
    if not extraction_id:
        raise ValueError("缺少 extraction_id")
    confirm_flag = as_bool(confirm, name="confirm")
    if not confirm_flag:
        raise PermissionError("执行回写修复方案前必须由用户弹窗确认（confirm=true）")
    chosen = action
    if chosen is None:
        if not action_id:
            raise ValueError("缺少 action_id 或 action")
        saved = load_analysis(ctx.state_dir, extraction_id)
        acts = ((saved or {}).get("analysis") or {}).get("actions") or []
        chosen = next((a for a in acts if str(a.get("id") or "") == str(action_id)), None)
        if chosen is None:
            raise ValueError(f"未在最近一次分析报告中找到修复方案：{action_id}")

    def log(msg: str) -> None:
        if job and runner:
            runner.log(job, msg)

    dry = None if dry_run is None else as_bool(dry_run, name="dry_run")
    return apply_writeback_action(
        ctx=ctx,
        extraction_id=extraction_id,
        action=chosen,
        confirm=confirm_flag,
        accept_risk=as_bool(accept_risk, name="accept_risk"),
        dry_run=dry,
        log=log,
    )


def tool_qa_check(ctx: AppContext, *, job=None, runner=None, original: str = "", translation: str = "", **_: Any) -> dict:
    """对单条文本跑确定性 QA —— 译者在 WebUI 里自查用。"""
    from ..qa import Severity, run_qa

    rep = run_qa(
        original,
        translation,
        terms=ctx.store.term_all(project=ctx.client.project_id),
        block_on=Severity.ERROR,
    )
    return {
        "ok": rep.ok,
        "max_severity": int(rep.max_severity),
        "issues": [i.as_dict() for i in rep.issues],
    }


# --------------------------------------------------------------------- 注册表
def _llm_notes(ctx: AppContext, kind: str) -> list[str]:
    """该环节解析出的模型实例上报的"传输层异常"（如网关不支持 json_object）。

    集中在这里读一次：各 pipeline 里的 llm 实例是同一个（`llm_for` 按环节缓存），
    所以不必每个工具自己 `getattr` 一遍。
    """
    try:
        llm = ctx.llm_for(kind)
    except Exception:  # noqa: BLE001 - 读不到备注不能影响业务结果
        return []
    return list(getattr(llm, "json_warnings", []) or [])


def build_registry(ctx: AppContext) -> dict[str, Callable[..., dict]]:
    """把工具函数绑定到 ctx，并在**唯一一处**补上"模型传输层备注"。

    为什么放在这里而不是每个工具里：每个环节手抄一遍"把 llm.json_warnings 塞进
    结果"迟早漏一处，而漏的那处就重新变成静默。

    只管 `glossary` / `styleguide`：`translate` / `review` 有自己的 `warnings`
    字段并且已经写进去了，这里再补一次就是同一句话出现两遍。
    """
    _NOTED = {"glossary", "styleguide"}

    def bind(name, fn):
        def call(**kw):
            out = fn(ctx, **kw)
            if name in _NOTED:
                notes = _llm_notes(ctx, name)
                if notes and isinstance(out, dict):
                    merged = list(out.get("llm_notes") or [])
                    out["llm_notes"] = merged + [n for n in notes if n not in merged]
            return out

        return call

    return {
        "status": bind("status", tool_status),
        "files": bind("files", tool_files),
        "plan": bind("plan", tool_plan),
        "translate": bind("translate", tool_translate),
        "review": bind("review", tool_review),
        "blocked_review": bind("blocked_review", tool_blocked_review),
        "glossary": bind("glossary", tool_glossary),
        "styleguide": bind("styleguide", tool_styleguide),
        "run": bind("run", tool_run),
        "qa_check": bind("qa_check", tool_qa_check),
        "extract": bind("extract", tool_extract),
        "extractor_generate": bind("extractor_generate", tool_extractor_generate),
        "extractor_improve": bind("extractor_improve", tool_extractor_improve),
        "extraction_import": bind("extraction_import", tool_extraction_import),
        "extraction_upload": bind("extraction_upload", tool_extraction_upload),
        "extraction_sync": bind("extraction_sync", tool_extraction_sync),
        "project_version": bind("project_version", tool_project_version),
        "sync_progress": bind("sync_progress", tool_sync_progress),
        "sync_tm": bind("sync_tm", tool_sync_tm),
        "writeback": bind("writeback", tool_writeback),
        "writeback_analyze": bind("writeback_analyze", tool_writeback_analyze),
        "writeback_apply": bind("writeback_apply", tool_writeback_apply),
    }


# 工具清单。`*_en` 是给英文界面用的第二份文案：界面按当前语言挑，
# 缺 `*_en` 就回落中文。**端点本身是 ASCII 时不写 `endpoint_en`**——
# 两份一模一样的东西不叫双语，只叫重复。
TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "status",
        "label": "项目概览",
        "label_en": "Project overview",
        "description": "读取项目进度、文件数、任务、术语数",
        "description_en": "Read project progress, file count, tasks and term count",
        "params": {},
        "writes": False,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "GET /projects/{id}",
    },
    {
        "name": "files",
        "label": "文件清单",
        "label_en": "File list",
        "description": "列出所有文件及其翻译进度，按待翻译量降序",
        "description_en": "List all files with translation progress, busiest first",
        "params": {},
        "writes": False,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "GET /projects/{id}/files",
    },
    {
        "name": "plan",
        "label": "分派任务",
        "label_en": "Assign tasks",
        "description": "按未翻译量装箱，生成带验收标准的任务并创建",
        "description_en": "Pack untranslated volume into tasks with acceptance criteria and create them",
        "params": {"dry_run": "只预览不创建"},
        "writes": True,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "POST /projects/{id}/tasks",
    },
    {
        "name": "translate",
        "label": "翻译",
        "label_en": "Translate",
        "description": "TM 命中直出 + LLM 翻译 + 占位符硬拦 + 写回 stage=1",
        "description_en": "TM hits pass straight through + LLM translation + placeholder guard + write stage=1",
        "params": {
            "limit": "本次最多处理条数",
            "files": "只处理这些文件或目录（前缀匹配，如 overworld-town/loc-adultshop）",
            "ids": "只重翻这些词条 id",
        },
        "writes": True,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "PUT /projects/{id}/strings",
    },
    {
        "name": "review",
        "label": "校对",
        "label_en": "Review",
        "description": "确定性 QA + LLM 二审，通过→已检查，打回→有疑问",
        "description_en": "Deterministic QA + LLM second pass: pass → checked, fail → disputed",
        "params": {"limit": "本次最多处理条数", "include_disputed": "同时复核有疑问条目"},
        "writes": True,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "PUT /projects/{id}/strings (stage)",
    },
    {
        "name": "blocked_review",
        "label": "拦截复核",
        "label_en": "Blocked review",
        "description": "用独立路由模型复核待复核队列中被占位符拦截的译文（中文自然省略重复代词自动放行、大小写/遗漏自动修复、存疑留待人工）",
        "description_en": "Review blocked translations with a dedicated model: approve natural pronoun omissions, fix casing/missing vars, or keep for manual review",
        "params": {
            "limit": "本次最多复核条数（0 或负数表示不限，送审全部符合条件的待复核词条）",
            "ids": "可选：只复核指定的待复核记录 id 列表",
            "kind": "可选：按拦截分类筛选（all / guard_natural_omission / guard_blocked / guard_link_localized / link_localized）",
            "q": "可选：按原文/译文/拦截原因/复核意见/词条 ID 关键词筛选",
        },
        "writes": True,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "PUT /projects/{id}/strings (stage=1)",
    },
    {
        "name": "glossary",
        "label": "术语",
        "label_en": "Glossary",
        "description": "从已定稿译文抽术语并批量导入",
        "description_en": "Extract terms from finalized translations and import them in bulk",
        "params": {
            "overwrite": "覆盖译法不同的既有术语",
            "include_mt": "包含已翻译未校对词条（stage=1；无定稿词条时自动启用）",
        },
        "writes": True,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "PUT /projects/{id}/terms",
    },
    {
        "name": "styleguide",
        "label": "汉化规范",
        "label_en": "Style guide",
        "description": "按项目实况生成规范并发布为公告",
        "description_en": "Generate a style guide from the project's actual state and publish it as an announcement",
        "params": {"with_llm": "用模型润色风格章节"},
        "writes": True,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "POST /projects/{id}/announcements",
    },
    {
        "name": "run",
        "label": "全流程",
        "label_en": "Full pipeline",
        "description": "分派 → 翻译 → 校对 → 术语 → 规范，一次跑完",
        "description_en": "Assign → translate → review → glossary → style guide, all in one run",
        "params": {},
        "writes": True,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "多个",
        "endpoint_en": "Multiple",
    },
    {
        "name": "extract",
        "label": "提取词条",
        "label_en": "Extract strings",
        "description": "跑提取器把游戏文件里的词条抽成 JSONL，不碰平台",
        "description_en": "Run an extractor to pull strings out of game files into JSONL; does not touch the platform",
        "params": {"extractor_id": "提取器 id", "game_dir": "游戏目录", "options": "提取参数",
                   "accept_risk": "必填：确认执行本机代码的风险"},
        "writes": False,
        "agent": "confirm",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "本地文件系统",
        "endpoint_en": "Local filesystem",
    },
    {
        "name": "extractor_generate",
        "label": "Agent 写提取器",
        "label_en": "Agent writes extractor",
        "description": "扫描游戏目录，让模型生成提取脚本并自动试跑",
        "description_en": "Scan the game directory and let the model generate an extractor script, then trial-run it",
        "params": {"game_dir": "游戏目录", "hint": "额外要求（可选）",
                   "accept_risk": "必填：确认执行本机代码的风险"},
        "writes": False,
        "agent": "confirm",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "本地文件系统 + LLM",
        "endpoint_en": "Local filesystem + LLM",
    },
    {
        "name": "extractor_improve",
        "label": "Agent 改提取器",
        "label_en": "Agent improves extractor",
        "description": "看着现有脚本和上次日志，让模型改进并用新版本试跑",
        "description_en": "Show the model the current script and last log, then let it improve and trial-run the new version",
        "params": {"extractor_id": "提取器 id", "game_dir": "游戏目录",
                   "feedback": "改进要求（可选）",
                   "accept_risk": "必填：确认执行本机代码的风险"},
        "writes": False,
        "agent": "confirm",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "本地文件系统 + LLM",
        "endpoint_en": "Local filesystem + LLM",
    },
    {
        "name": "extraction_import",
        "label": "导入提取结果",
        "label_en": "Import extraction",
        "description": "把提取的词条逐条创建到平台指定文件（只新增缺失的 key）",
        "description_en": "Create extracted strings one by one in a platform file (only adds missing keys)",
        "params": {"extraction_id": "提取记录 id", "file_id": "目标文件 id",
                   "force": "跳过校验错误"},
        "writes": True,
        "agent": "confirm",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "POST /projects/{id}/strings",
    },
    {
        "name": "extraction_upload",
        "label": "上传为新文件",
        "label_en": "Upload as new file",
        "description": "把提取结果打成一个 JSON 文件上传，平台按项目格式解析并自动建词条（只适用于 json 格式项目）",
        "description_en": "Package the extraction as a JSON file and upload it; the platform "
                          "parses it per the project format and creates strings automatically "
                          "(json-format projects only)",
        "params": {"extraction_id": "提取记录 id",
                   "layout": "single 单文件 / mirror 按原目录 1:1 镜像（保留 context）",
                   "filename": "单文件模式的上传文件名（须 .json 结尾）",
                   "path": "目标目录前缀（可选，如 locale/）", "force": "跳过校验错误"},
        "writes": True,
        "agent": "confirm",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "POST /projects/{id}/files",
    },
    {
        "name": "extraction_sync",
        "label": "版本更新同步",
        "label_en": "Version update sync",
        "description": "游戏版本更新或提取器重构后，将新提取结果与平台增/减量对齐、无损迁移精确匹配译文并可选同步更新项目版本号",
        "description_en": "Sync a new extraction with the platform (incremental or full), migrate exact-match translations across keys/files, and optionally update project versions",
        "params": {
            "extraction_id": "新版提取记录 id",
            "mode": "incremental 仅增改（安全默认）/ sync 全量增删对齐（需确认）",
            "layout": "mirror 按原目录 1:1 镜像 / single 单文件对齐",
            "path": "镜像模式的平台目标目录前缀（写入时附加前缀，可选）",
            "scope_dir": "限定同步目录（留空=根目录；配合 include_subdirs=false 可仅同步根目录直属文件）",
            "include_subdirs": "是否包含子目录（默认 true；false=仅当前目录直属文件，不含任何子目录）",
            "only_files": "可选：只同步指定相对路径（逗号分隔或数组，如 index.html, data/Actors.json）",
            "file_id": "单文件模式的目标文件 id",
            "migrate_translations": "译文迁移：cross_file 跨文件 / same_file 同文件 / off 关闭",
            "migrated_stage": "迁移后状态：preserve 保留原阶段 / translated 降为已翻译",
            "original_change_policy": "原文变更策略：keep_disputed 保留旧译文并标有疑问 / reset_untranslated 清空重翻 / keep_untranslated 保留旧译文待重翻",
            "delete_removed_files": "是否删除新版中已移除的平台文件（默认 false，危险需确认）",
            "game_version": "同步成功后自动写入的兼容游戏版本（extra.compatible，可选）",
            "project_version": "同步成功后自动写入的项目版本号（extra.version，可选）",
            "accept_risk": "减量删除模式（mode=sync 或删移除文件）必填风险确认",
            "dry_run": "仅计算差异与迁移预演，不改平台",
        },
        "writes": True,
        "agent": "confirm",
        "endpoint": "POST /projects/{id}/files/{fid} + PUT /projects/{id}",
    },
    {
        "name": "project_version",
        "label": "项目版本号",
        "label_en": "Project version",
        "description": "读取或更新 ParaTranz 项目设置中的兼容游戏版本（compatible）与当前版本号（version）",
        "description_en": "Read or update the compatible game version and project version in ParaTranz project settings",
        "params": {
            "game_version": "兼容的目标游戏版本（extra.compatible）",
            "project_version": "汉化/项目当前版本号（extra.version）",
            "dry_run": "仅预览不写入",
        },
        "writes": True,
        "agent": "confirm",
        "endpoint": "PUT /projects/{id}",
    },
    {
        "name": "writeback",
        "label": "回写译文到游戏文件",
        "label_en": "Write back to game files",
        "description": "把平台上达到门槛的确认译文，按提取记录的 key 写回游戏文件（默认只输出到旁路目录）",
        "description_en": "Write confirmed translations above the stage threshold back into game files by extraction key (outputs to a side directory by default)",
        "params": {"extraction_id": "提取记录 id", "min_stage": "译文门槛 1/3/5",
                   "out_dir": "输出目录（空=游戏目录旁的 <游戏目录>_cn）",
                   "mode": "mirror 整包镜像 / patch 仅改动文件",
                   "special_dir": "静态特例目录（字体/图片，可选）",
                   "check_placeholders": "占位符校验模式：safe 安全放行（默认，与待复核口径对齐）/ strict 严格一致 / off 关闭",
                   "syntax_check": "回写后做语法校验（默认 true）",
                   "in_place": "原地修改游戏文件（危险，需 accept_risk）",
                   "dry_run": "仅预览，不落盘"},
        "writes": True,
        "agent": "confirm",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "本地文件（读平台 GET /strings）",
        "endpoint_en": "Local files (reads platform GET /strings)",
    },
    {
        "name": "sync_progress",
        "label": "修复文件进度",
        "label_en": "Sync file progress",
        "description": "触发 ParaTranz 重算各文件的已翻译/已检查/已审核统计进度（零副作用，不改词条内容）",
        "description_en": "Trigger ParaTranz to recalculate file-level translation/review progress counters without altering strings",
        "params": {"file_ids": "可选：只修复指定文件 id 列表（留空则修复全部文件）"},
        "writes": False,
        "agent": "allow",
        "endpoint": "POST /projects/{id}/files/{fid}/translation",
    },
    {
        "name": "sync_tm",
        "label": "同步高质 TM",
        "label_en": "Sync verified TM",
        "description": "从 ParaTranz 拉取已检查/已审核（或已翻译）译文预热本地 FTS5 翻译记忆库（只读平台、自动过滤占位符异常译文）",
        "description_en": "Pull checked/reviewed (or translated) strings from ParaTranz to warm up the local FTS5 fuzzy TM (read-only on platform)",
        "params": {
            "min_stage": "最低阶段门槛：3 已检查（默认）/ 5 仅已审核 / 1 含已翻译",
            "files": "可选：只同步这些文件或目录前缀（逗号分隔或数组）",
            "max_items": "单次拉取上限（默认 50000）",
            "placeholder_mode": "占位符校验：safe（默认）/ strict / off",
            "dry_run": "仅统计不写本地 TM（默认 false）",
        },
        "writes": False,
        "agent": "allow",
        "endpoint": "GET /projects/{id}/strings",
    },
    {
        "name": "writeback_analyze",
        "label": "回写诊断分析",
        "label_en": "Analyze writeback report",
        "description": "只读查阅游戏源码与词条文件，分析回写被拦截/未写入根因并生成可审批修复方案",
        "description_en": "Inspect game source and string files read-only to diagnose writeback blocks and propose actionable fixes",
        "params": {"extraction_id": "提取记录 id"},
        "writes": False,
        "agent": "allow",
        "endpoint": "本地只读（游戏源码 + 回写报告） + LLM",
        "endpoint_en": "Local read-only (game source + writeback report) + LLM",
    },
    {
        "name": "writeback_apply",
        "label": "执行回写修复方案",
        "label_en": "Apply writeback fix action",
        "description": "在用户弹窗确认后执行回写诊断 Agent 给出的指定修复方案（重跑回写/修平台译文/入待复核/标有疑问）",
        "description_en": "Execute a user-confirmed fix action proposed by the writeback analysis agent",
        "params": {
            "extraction_id": "提取记录 id",
            "action_id": "分析报告中的方案 id",
            "confirm": "必填：用户弹窗明确确认（true）",
            "accept_risk": "涉及原地覆盖游戏文件时必填高危确认",
        },
        "writes": True,
        "agent": "confirm",
        "endpoint": "本地文件 / PUT /projects/{id}/strings",
        "endpoint_en": "Local files / PUT /projects/{id}/strings",
    },
    {
        "name": "qa_check",
        "label": "单条自查",
        "label_en": "Single-string check",
        "description": "对一条原文/译文跑确定性 QA，译者在网页里自查",
        "description_en": "Run deterministic QA on one original/translation pair, right in the web UI",
        "params": {"original": "原文", "translation": "译文"},
        "writes": False,
        "agent": "allow",   # /api/agent 能否直接执行（缺标记=拦）
        "endpoint": "本地规则",
        "endpoint_en": "Local rules",
    },
]
