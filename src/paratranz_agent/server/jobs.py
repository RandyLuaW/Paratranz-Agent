"""任务队列 + 事件总线（多 Worker 并发 + 资源域互斥锁）。

并发与安全规则：
- 平台 480 次/分钟限流由 `ParaTranzClient.limiter` 令牌桶全局把关，不依赖单线程；
- 写冲突只发生在同一资源域内（例如 `translate` 与 `review` 同时改词条 stage），
  不同域的任务（如后台跑 `translate` 时同时更新 `styleguide`、抽 `glossary`、
  `plan` 分派或 `status`/`files` 只读查询）互相独立、立即并发执行；
- 多域任务（如 `run` 全流程）按固定字典序获取域锁，杜绝死锁。

事件流用 SSE（不是 WebSocket）：单向推送足够，浏览器原生支持，
不需要额外依赖，断线自动重连。
"""
from __future__ import annotations

import contextvars
import queue
import threading
import time
import traceback
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

from .redact import redact_diagnostic

# 后台并发 Worker 数量：允许长耗时翻译与独立写域/只读查询并行推进
DEFAULT_JOB_WORKERS = 6

# 工具 → 互斥资源域映射（同一域内串行防止写竞态，跨域或空元组自由并发）
DEFAULT_TOOL_DOMAINS: dict[str, tuple[str, ...]] = {
    "status": (),
    "files": (),
    "qa_check": (),
    "extract": (),
    "extractor_generate": (),
    "extractor_improve": ("extractor",),
    "plan": ("plan",),
    "translate": ("strings",),
    "review": ("strings",),
    "blocked_review": ("strings",),
    "extraction_import": ("strings",),
    "extraction_upload": ("strings",),
    "extraction_sync": ("project", "strings"),
    "project_version": ("project",),
    "sync_progress": (),
    "sync_tm": (),
    "glossary": ("glossary",),
    "styleguide": ("styleguide",),
    "writeback": ("writeback",),
    "writeback_analyze": (),
    "writeback_apply": ("strings", "writeback"),
    "run": ("plan", "strings", "glossary", "styleguide"),
}

# 单个任务最多保留多少条日志、整个 runner 最多记住多少个任务。
# `_order` 原本就有 maxlen，但 `jobs` 字典没有 —— deque 从左边溢出时没人删字典里的
# 对应条目，于是「最近 200 个任务」的列表和「全部任务」的字典越走越远。
MAX_JOB_LOGS = 2000
MAX_JOB_ITEMS = 300
# 最多记住多少个**已结束**的任务。这个上限只管历史，不管排队 ——
# 排队中的任务是"活的"，删掉它就永远不执行、GET 404、cancel 返回 False、
# 也没有任何 SSE 终态（审计实测：205 次提交后第一个任务就这样消失了）。
MAX_JOBS = 200

# 当前正在执行的任务（job_id, tool）。用量统计靠它把成本归到具体任务上。
current_job: contextvars.ContextVar[tuple[str, str]] = contextvars.ContextVar(
    "ptz_current_job", default=("", "")
)


class ToolFailed(RuntimeError):
    """工具跑完了，但结果不能算成功（典型：取材 200 条、模型全失败、一条没写）。

    带着 `result` 一起抛：任务状态必须是 failed（否则界面只显示「完成」），
    但报表也要留下来，否则用户仍然看不到"到底做了什么、卡在哪一步"。
    """

    def __init__(self, message: str, result: dict[str, Any] | None = None):
        super().__init__(message)
        self.result = result


@dataclass
class Job:
    id: str
    tool: str
    args: dict[str, Any]
    status: str = "queued"  # queued | running | done | failed | cancelled
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    # 日志只用来看最近发生了什么，给个上限：长跑任务（全量校对 9000 条）
    # 每个 job 挂几千条 dict，字典又没有淘汰机制，内存只会一直涨。
    logs: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_JOB_LOGS))
    log_total: int = 0
    # 逐条进度（词条级）。界面用它显示"AI 此刻在处理哪些词条"，
    # 刷新页面后也能靠它恢复最近一段现场；只留最近 300 条，不参与判定。
    items: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_JOB_ITEMS))
    result: dict[str, Any] | None = None
    error: str | None = None
    origin: str = "webui"  # webui | agent | cli
    _redactor: Callable[[str], str] | None = field(default=None, repr=False, compare=False)

    def as_dict(
        self,
        *,
        with_logs: bool = True,
        redactor: Callable[[str], str] | None = None,
    ) -> dict[str, Any]:
        fn = redactor if redactor is not None else self._redactor
        args = redact_diagnostic(self.args, fn) if fn is not None else self.args
        err = fn(self.error) if (fn is not None and self.error) else self.error
        res = (
            redact_diagnostic(self.result, fn)
            if (fn is not None and self.result is not None)
            else self.result
        )
        d = {
            "id": self.id,
            "tool": self.tool,
            "args": args,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "result": res,
            "error": err,
            "origin": self.origin,
            "log_total": self.log_total,
            "duration": (
                round((self.finished_at or time.time()) - self.started_at, 1)
                if self.started_at
                else None
            ),
        }
        if with_logs:
            d["logs"] = list(self.logs)[-500:]
            d["items"] = list(self.items)[-100:]
        return d


class EventBus:
    """每个订阅者一个 Queue；发布时不阻塞。

    大批次翻译会短时间涌出上百条 `item` 逐条预览事件：为了不让高密度的 `item`
    把关键的 `log` / `job` 状态事件顶出队列，队列扩容至 4000，且积压超 3000 时
    只丢弃多余的 `item` 预览事件，确保日志与任务终态不丢失。
    """

    def __init__(self, history: int = 300, *, redactor: Callable[[str], str] | None = None):
        self._subs: set[queue.Queue] = set()
        self._lock = threading.Lock()
        self._history: deque[dict] = deque(maxlen=history)
        self._redact = redactor

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=4000)
        with self._lock:
            self._subs.add(q)
        # 补发最近事件，避免刷新页面后日志空白
        for ev in list(self._history)[-50:]:
            try:
                q.put_nowait(ev)
            except queue.Full:
                break
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)

    def publish(self, event: dict) -> None:
        event = {"ts": time.time(), **event}
        if self._redact is not None:
            event = redact_diagnostic(event, self._redact)
        is_item = event.get("type") == "item"
        # 历史缓冲只留关键事件（log / job / settings），不被 item 刷屏冲空
        if not is_item:
            self._history.append(event)
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            if is_item and q.qsize() >= 3000:
                continue
            try:
                q.put_nowait(event)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except (queue.Empty, queue.Full):
                    pass


class JobRunner:
    """多 Worker 并发调度器 + 无阻塞资源域调度（Condition + active_domains）。

    核心不变量：
    - 仅当任务所需资源域全部空闲时，空闲 worker 才将其出队并原子占用域锁；
    - 同域冲突的任务留在 `_pending` 等待，**不占用任何 worker 线程**，避免连续提交
      多个同域任务（如多个 translate/review）占满全部 worker 导致无冲突任务（如 styleguide）被饿死；
    - 取消 `queued` 任务直接从 `_pending` 摘除并即时推送终态；取消 `running` 任务置标并解锁后记日志，
      绝不在持有内部锁时执行外部 I/O 或递归重入不可重入锁。
    """

    def __init__(
        self,
        bus: EventBus,
        registry: dict[str, Callable[..., dict]],
        sink: Any = None,
        *,
        max_workers: int = DEFAULT_JOB_WORKERS,
        tool_domains: dict[str, tuple[str, ...]] | None = None,
        redactor: Callable[[str], str] | None = None,
    ):
        self.bus = bus
        self.registry = registry
        self.sink = sink  # LogStore：任务日志同时进日志页与磁盘
        self._redact = redactor or (lambda x: x)
        self.jobs: dict[str, Job] = {}
        # 普通 list：用 `deque(maxlen)` 时溢出会**静默丢掉最老的 id**，
        # 那个任务就变成没人认领的孤儿（状态 queued、GET 404、永不被执行）。
        self._order: list[str] = []
        self._pending: list[str] = []
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._cancel: set[str] = set()
        self._tool_domains: dict[str, tuple[str, ...]] = dict(
            DEFAULT_TOOL_DOMAINS if tool_domains is None else tool_domains
        )
        self._active_domains: set[str] = set()
        worker_n = max(1, int(max_workers))
        self._workers = [
            threading.Thread(target=self._loop, name=f"ptz-worker-{i + 1}", daemon=True)
            for i in range(worker_n)
        ]
        for w in self._workers:
            w.start()

    # ------------------------------------------------------------------ 提交
    def _prune_locked(self) -> None:
        """淘汰多余的**已结束**任务（调用方必须已持有 `self._lock`）。

        deque 从左边溢出的条目要同步从字典里删掉，否则内存无上限增长。
        但**只驱逐已结束的**：正在跑的那个被删掉后，`GET /api/jobs/{id}` 会 404、
        cancel 返回 False，而 pipeline 还在对它写日志与逐条进度 —— 结果无处可查。
        不变量：`jobs` 里最多 MAX_JOBS 个"已结束"任务，**排队与运行中的一个都不删**。
        以前 `_order` 是 deque(maxlen)，溢出时它自己丢掉最老的 id，字典里那条就成孤儿：
        状态还是 queued、`get()` 拿不到、`cancel()` 返回 False、永远不会执行，
        也没有任何 SSE 终态（审计实测 205 次提交后第一个任务就这样消失了）。
        """
        while len(self.jobs) >= MAX_JOBS:
            dropped = next(
                (
                    i
                    for i in self._order
                    if i in self.jobs and self.jobs[i].status not in ("queued", "running")
                ),
                None,
            )
            if dropped is None:
                return      # 全在排队/运行：宁可暂时超标，也不删活任务
            self.jobs.pop(dropped, None)
            self._cancel.discard(dropped)
            try:
                self._order.remove(dropped)
            except ValueError:  # pragma: no cover - 并发下已被移走
                return

    def job_dict(self, job: Job, *, with_logs: bool = True) -> dict[str, Any]:
        """任务对外序列化的唯一出口：确保 args / error / result 均经过脱敏。"""
        return job.as_dict(with_logs=with_logs, redactor=self._redact)

    def submit(self, tool: str, args: dict[str, Any] | None = None, *, origin: str = "webui") -> Job:
        if tool not in self.registry:
            raise KeyError(f"未知工具: {tool}")
        job = Job(
            id=uuid.uuid4().hex[:12],
            tool=tool,
            args=args or {},
            origin=origin,
            _redactor=self._redact,
        )
        busy_domains: list[str] = []
        with self._cond:
            self._prune_locked()
            self.jobs[job.id] = job
            self._order.append(job.id)
            self._pending.append(job.id)
            domains = self._tool_domains.get(job.tool, ())
            busy_domains = sorted(d for d in domains if d in self._active_domains)
            snap = self.job_dict(job, with_logs=False)
            self._cond.notify_all()
        self.bus.publish({"type": "job", "job": snap})
        if busy_domains:
            self.log(job, f"等待同资源域（{'、'.join(busy_domains)}）的前置任务完成…")
        return job

    def cancel(self, job_id: str) -> bool:
        queued_snap: dict[str, Any] | None = None
        running_job: Job | None = None
        with self._cond:
            job = self.jobs.get(job_id)
            if not job:
                return False
            if job.status == "queued":
                job.status = "cancelled"
                job.finished_at = time.time()
                self._cancel.add(job_id)
                try:
                    self._pending.remove(job_id)
                except ValueError:
                    pass
                queued_snap = self.job_dict(job, with_logs=False)
                self._prune_locked()
                self._cond.notify_all()
            elif job.status == "running":
                self._cancel.add(job_id)  # 由 pipeline 在检查点自行退出
                running_job = job
            else:
                return False
        if queued_snap is not None:
            self.bus.publish({"type": "job", "job": queued_snap})
            return True
        if running_job is not None:
            self.log(running_job, "收到取消请求，将在当前批次结束后停止", level="warn")
            return True
        return False

    def is_cancelled(self, job_id: str) -> bool:
        with self._lock:
            return job_id in self._cancel

    def log(self, job: Job, msg: str, *, level: str = "info") -> None:
        safe_msg = self._redact(str(msg))
        entry = {"ts": time.time(), "level": level, "msg": safe_msg}
        with self._lock:
            job.logs.append(entry)
            job.log_total += 1
        self.bus.publish({"type": "log", "job_id": job.id, "entry": entry})
        if self.sink is not None:
            try:
                self.sink.add(safe_msg, level=level, job_id=job.id, source=job.tool)
            except Exception:  # noqa: BLE001 - 日志写失败不影响任务
                pass

    def item(self, job: Job, items: Any) -> None:
        """逐条进度：`[{id, original?, translation?, status, reason?, kind?}]`。

        只做展示（界面上的"正在处理的词条"面板与词条列表联动），
        **不参与任何判定** —— 成功与否一律看任务结果里的计数。
        所以这里不做去重也不抛错，坏数据直接跳过即可。
        """
        rows = [
            redact_diagnostic(x, self._redact)
            for x in items or []
            if isinstance(x, dict) and x.get("id") is not None
        ]
        if not rows:
            return
        with self._lock:
            for r in rows:
                job.items.append(r)
        self.bus.publish({"type": "item", "job_id": job.id, "items": rows})

    def list_jobs(self, limit: int = 50) -> list[dict]:
        with self._lock:
            ids = list(self._order)[-limit:]
            return [self.job_dict(self.jobs[i], with_logs=False) for i in reversed(ids) if i in self.jobs]

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self.jobs.get(job_id)

    def running_count(self) -> int:
        with self._lock:
            return sum(1 for j in self.jobs.values() if j.status == "running")

    def _pop_runnable(self) -> tuple[str, Job | None, tuple[str, ...]]:
        """阻塞等待并原子出队下一个所需资源域全部空闲的任务。"""
        with self._cond:
            while True:
                for idx, jid in enumerate(self._pending):
                    job = self.jobs.get(jid)
                    if job is None:
                        self._pending.pop(idx)
                        return jid, None, ()
                    if job.status != "queued":
                        self._pending.pop(idx)
                        break
                    domains = tuple(sorted(set(self._tool_domains.get(job.tool, ()))))
                    if any(d in self._active_domains for d in domains):
                        continue
                    self._pending.pop(idx)
                    if job.tool not in self.registry:
                        job.status, job.error, job.finished_at = "failed", "工具不存在", time.time()
                        return jid, job, ()
                    for d in domains:
                        self._active_domains.add(d)
                    job.status, job.started_at = "running", time.time()
                    return jid, job, domains
                else:
                    self._cond.wait()

    # ------------------------------------------------------------------ 执行
    def _loop(self) -> None:
        while True:
            job_id, job, domains = self._pop_runnable()
            if job is None:
                # 真丢了也要给终态：静默 continue 会让界面永远停在 queued
                self.bus.publish(
                    {
                        "type": "job",
                        "job": {
                            "id": job_id, "tool": "", "args": {}, "status": "failed",
                            "error": "任务记录已丢失（可能被历史淘汰），未执行", "origin": "webui",
                        },
                    }
                )
                continue
            fn = self.registry.get(job.tool)
            if fn is None:
                with self._lock:
                    snap_missing = self.job_dict(job, with_logs=False)
                self.bus.publish({"type": "job", "job": snap_missing})
                continue

            try:
                with self._lock:
                    snap_start = self.job_dict(job, with_logs=False)
                self.bus.publish({"type": "job", "job": snap_start})
                self.log(job, f"开始执行 {job.tool} {snap_start.get('args') or ''}")
                ctx_token = current_job.set((job.id, job.tool))
                try:
                    result = fn(job=job, runner=self, **job.args)
                    # 结果先落地再说取消：pipeline 是在「检查点」退出的，
                    # 它返回的那份统计里就写着"已经写进平台多少条"。原先取消时
                    # 直接把结果丢掉，用户看到的是一个 cancelled 的空任务，
                    # 完全不知道平台已经被改了多少（审计报告5 服务端）。
                    with self._lock:
                        raw_res = result if isinstance(result, dict) else {"value": result}
                        job.result = redact_diagnostic(raw_res, self._redact)
                        cancelled_now = job.id in self._cancel
                        if cancelled_now:
                            job.status = "cancelled"
                        else:
                            job.status = "done"
                    if cancelled_now:
                        self.log(job, "已取消（已写入的部分结果保留在 result 里）", level="warn")
                    else:
                        self.log(job, "完成")
                except ToolFailed as exc:
                    # 跑完了但结果不能算成功：状态必须 failed，同时把报表留下
                    safe_err = self._redact(str(exc))
                    safe_res = (
                        redact_diagnostic(exc.result, self._redact)
                        if exc.result is not None
                        else None
                    )
                    with self._lock:
                        job.status = "failed"
                        job.error = safe_err
                        job.result = safe_res
                    self.log(job, f"未完成：{safe_err}", level="error")
                except Exception as exc:  # noqa: BLE001 - 单任务失败不影响队列
                    err_txt = self._redact(f"{type(exc).__name__}: {exc}")
                    partial_dict = None
                    # 带部分报表的异常（WriteInterrupted / StageWriteInterrupted）：
                    # 里面写着"平台已经改了多少条"，丢掉它等于让用户自己去平台里数。
                    partial = getattr(exc, "stats", None)
                    if partial is not None and hasattr(partial, "as_dict"):
                        try:
                            partial_dict = redact_diagnostic(partial.as_dict(), self._redact)
                        except Exception:  # noqa: BLE001 - 报表序列化失败不影响报错
                            partial_dict = None
                    with self._lock:
                        job.status = "failed"
                        job.error = err_txt
                        job.result = partial_dict
                    self.log(job, f"失败：{err_txt}", level="error")
                    self.log(job, self._redact(traceback.format_exc(limit=3)), level="debug")
                finally:
                    current_job.reset(ctx_token)
                    with self._cond:
                        job.finished_at = time.time()
                        self._cancel.discard(job.id)
                        snap_end = self.job_dict(job, with_logs=False)
                        self._prune_locked()
                    self.bus.publish({"type": "job", "job": snap_end})
            finally:
                if domains:
                    with self._cond:
                        for d in domains:
                            self._active_domains.discard(d)
                        self._cond.notify_all()
