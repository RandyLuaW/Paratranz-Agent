"""后台任务队列：提交、查询、取消。任务本体在 `jobs.py`。"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

from ..deps import Deps
from ..params import LIST_LIMIT


class JobCreate(BaseModel):
    tool: str
    args: dict[str, Any] = {}


# 工具函数签名里已经占用的参数名（`bind` 与 `JobRunner._loop` 会注入它们）。
# 放在 args 里会变成 `TypeError: got multiple values for argument 'ctx'` ——
# 任务终态 failed，而错误信息把内部函数签名暴露给了调用方。
RESERVED_ARG_NAMES = frozenset({"ctx", "job", "runner", "self", "kw"})


def _rows_for_ids(
    ctx,
    ids: list[int],
    *,
    file_ids: dict[int, int] | None = None,
    workers: int = 8,
    strict: bool = False,
) -> list[dict]:
    """把这批 id 拉成词条行：优先按涉及文件整文件批量拉取，零散遗漏才回退逐条 GET。

    原实现无论多少条都逐条 `GET /strings/{id}`：192 条实测 25.7 秒（受 420 次/分限速）。
    平台有整文件不分页接口 `GET /files/{fid}/translation`：若 200 条分布在 3 个文件里，
    只需 3 次请求（<1 秒）就能全部取回，大幅规避限速瓶颈。
    """
    from concurrent.futures import ThreadPoolExecutor

    from ...client import ParaTranzError
    from .strings import _case

    client = ctx.client
    want = set(ids)
    found: dict[int, dict] = {}

    # 1) 账本带了 file_id 时，先按涉及的去重文件集合整文件拉取（每次请求换回整个文件的词条）
    hint_fids: list[int] = []
    if file_ids:
        seen_f: set[int] = set()
        for sid in ids:
            fid = int(file_ids.get(sid) or 0)
            if fid > 0 and fid not in seen_f:
                seen_f.add(fid)
                hint_fids.append(fid)

    # 只有涉及文件数少于目标条数时才走整文件批量，否则直接逐条更省请求数
    if hint_fids and len(hint_fids) < len(ids):
        file_names: dict[int, str] = {}
        try:
            file_names = {f.id: f.name for f in client.list_files()}
        except Exception:  # noqa: BLE001 - 文件名补全失败不影响整文件拉取
            pass

        def _fetch_file(fid: int) -> None:
            try:
                rows = client.get_file_strings(fid)
            except Exception:  # noqa: BLE001 - 单文件拉取失败时交给后续逐条兜底
                return
            fname = file_names.get(fid, "")
            for s in rows:
                if s.id in want:
                    row = _case(s)
                    if fname and (not row["file_name"] or row["file_name"].startswith("#")):
                        row["file_name"] = fname
                    found[s.id] = row

        with ThreadPoolExecutor(max_workers=min(workers, max(1, len(hint_fids)))) as pool:
            list(pool.map(_fetch_file, hint_fids))

    # 2) 老账本没有 file_id 但目标条数较多时：若项目总文件数明显少于剩余条数，扫文件更省额度
    missing = [sid for sid in ids if sid not in found]
    if len(missing) >= 12 and not hint_fids:
        try:
            all_files = client.list_files()
        except Exception:  # noqa: BLE001
            all_files = []
        if all_files and len(all_files) <= max(12, len(missing) // 3):
            rem = set(missing)
            for f in all_files:
                if not rem:
                    break
                try:
                    rows = client.get_file_strings(f.id)
                except Exception:  # noqa: BLE001
                    continue
                for s in rows:
                    if s.id in rem:
                        row = _case(s)
                        if f.name and (not row["file_name"] or row["file_name"].startswith("#")):
                            row["file_name"] = f.name
                        found[s.id] = row
                        rem.discard(s.id)

    # 3) 逐条 GET 是最后一次取数。历史下钻允许部分结果，精确筛选只允许跳过 404。
    still_missing = [sid for sid in ids if sid not in found]
    if still_missing:
        def fetch(sid: int):
            try:
                return sid, _case(client.get_string(sid))
            except ParaTranzError as exc:
                if strict and exc.status != 404:
                    raise
                return sid, None
            except Exception:  # noqa: BLE001 - 单条失败不该拖垮整个下钻
                if strict:
                    raise
                return sid, None

        with ThreadPoolExecutor(max_workers=min(workers, len(still_missing))) as pool:
            for sid, row in pool.map(fetch, still_missing):
                if row is not None:
                    found[sid] = row

    return [found[sid] for sid in ids if sid in found]


def register(app: FastAPI, d: Deps) -> None:
    """把本组路由挂到 app 上。"""
    runner = d.runner

    @app.get("/api/jobs/{job_id}/strings")
    def job_strings(job_id: str, limit: int = Query(300, ge=1, le=500)) -> dict:
        """「这个任务写了哪些词条」——从账本下钻，再拉这些条目的当前状态。

        为什么要有它：任务报表只写「写入 192 条」，用户没法知道是哪 192 条，
        更没法去改。内存里的 `Job.items` 只留最近 300 条且重启即失；
        账本的 `job` 列是唯一持久、可按任务反查的纽带。
        老任务（job 列为空）用「任务起止时间窗」兜底。
        """
        ctx = d.ctx
        job = runner.get(job_id)
        project = ctx.settings.project_id or None
        rows = ctx.store.ledger_items_for_job(job_id, project=project)
        source = "ledger"
        if not rows and job is not None and job.started_at:
            end = job.finished_at or job.started_at
            rows = ctx.store.ledger_items_between(
                job.started_at - 1, end + 1, pipeline=job.tool, project=project
            )
            source = "time-window"
        if not rows and job is not None:
            rows = [{"item_id": str(i.get("id")), "action": i.get("status", "")}
                    for i in (job.items or []) if i.get("id") is not None]
            source = "memory"
        ids: list[int] = []
        file_ids: dict[int, int] = {}
        seen: set[int] = set()
        for r in rows:
            try:
                v = int(r["item_id"])
            except (TypeError, ValueError):
                continue
            fid = int(r.get("file_id") or 0)
            if fid > 0 and v not in file_ids:
                file_ids[v] = fid
            if v in seen:
                continue
            seen.add(v)
            ids.append(v)
        ids = ids[:limit]
        if not ids:
            return {"job_id": job_id, "count": 0, "items": [], "missing": 0, "source": source}

        got = _rows_for_ids(ctx, ids, file_ids=file_ids)
        return {
            "job_id": job_id,
            "count": len(got),
            "missing": len(ids) - len(got),
            "items": got,
            "source": source,
        }

    @app.get("/api/ledger/strings")
    def ledger_strings(
        hours: int = Query(24, ge=1, le=24 * 30),
        pipeline: str = "",
        limit: int = Query(300, ge=1, le=500),
    ) -> dict:
        """按时间窗看「本机最近写了哪些词条」。

        为什么需要它：`job` 列是 v4 才加的，之前写入的记录没有任务号；
        而任务记录只存在内存里，WebUI 一重启就没了。用户此刻想找的那批
        （报表显示写入 192 条）正是这种情况 —— 只能按时间窗反查账本。
        """
        ctx = d.ctx
        import time as _time

        now = _time.time()
        rows = ctx.store.ledger_items_between(
            now - hours * 3600, now + 1, pipeline=pipeline,
            project=ctx.settings.project_id or None,
        )
        ids: list[int] = []
        file_ids: dict[int, int] = {}
        seen: set[int] = set()
        for r in rows:
            try:
                v = int(r["item_id"])
            except (TypeError, ValueError):
                continue
            fid = int(r.get("file_id") or 0)
            if fid > 0 and v not in file_ids:
                file_ids[v] = fid
            if v in seen:
                continue
            seen.add(v)
            ids.append(v)
        ids = ids[:limit]
        got = _rows_for_ids(ctx, ids, file_ids=file_ids)
        return {
            "job_id": f"ledger:{hours}h",
            "window_hours": hours,
            "count": len(got),
            "missing": len(ids) - len(got),
            "items": got,
            "source": "ledger-window",
        }

    @app.get("/api/jobs")
    def list_jobs(limit: int = LIST_LIMIT) -> dict:
        return {"jobs": runner.list_jobs(limit)}

    @app.post("/api/jobs")
    def create_job(body: JobCreate) -> dict:
        bad = sorted(RESERVED_ARG_NAMES & set(body.args or {}))
        if bad:
            raise HTTPException(
                400,
                "args 里不能用这些保留参数名：" + "、".join(bad)
                + "（它们由任务调度器注入）",
            )
        try:
            job = runner.submit(body.tool, body.args, origin="webui")
        except KeyError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"job": runner.job_dict(job)}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict:
        job = runner.get(job_id)
        if not job:
            raise HTTPException(404, "任务不存在")
        return {"job": runner.job_dict(job)}

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict:
        ok = runner.cancel(job_id)
        return {"ok": ok}
