"""Offline queue inspection and guarded approvals for `ptz blocked`."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Annotated

import httpx
import typer

from .cli_context import CLI_EXIT_EXCEPTIONS, _ctx, _emit, console
from .pipelines.blocked_ops import approve_blocked, discard_blocked, edit_blocked, list_blocked
from .server.redact import redact_diagnostic
from .store import Store

blocked_app = typer.Typer(help="查询和处理待复核队列")

Config = Annotated[str | None, typer.Option("--config", help="共享 settings.json 或旧版 YAML")]
Mock = Annotated[bool, typer.Option("--mock")]
Json = Annotated[bool, typer.Option("--json")]
Dry = Annotated[bool, typer.Option("--dry-run/--yes", help="默认预览，--yes 执行")]
Ids = Annotated[list[int], typer.Argument(help="待复核记录 ID，可传多条", min=1)]


@contextmanager
def _command(config, mock, as_json, *, platform=False, readonly=True, open_store=True):
    ctx = _ctx(config, mock, as_json=as_json, platform=platform)
    ctx.read_only = readonly
    result = {"ok": True, "mock": mock}
    code = 0
    try:
        project = ctx.client.project_id if platform or mock else ctx.cfg.project.id
        result["project_id"] = project
        path = ctx.cfg.state_location / "agent.db"
        result["database_exists"] = path.is_file()
        if open_store and result["database_exists"]:
            with Store(path, readonly=readonly) as store:
                yield ctx, store, project, result
        else:
            yield ctx, None, project, result
        if not result["ok"]:
            code = 1
    except CLI_EXIT_EXCEPTIONS:
        raise
    except (ValueError, OSError, RuntimeError, sqlite3.Error, httpx.HTTPError) as exc:
        result.update(ok=False, error=str(exc))
        code = 2 if isinstance(exc, ValueError) else 1
    finally:
        ctx.close()
    report = redact_diagnostic(result, ctx.redact)
    for item in ([report["item"]] if "item" in report else report.get("items", [])):
        item["qa_issues"] = [ctx.redact(issue) for issue in item["qa_issues"]]
        item["review_note"] = ctx.redact(item["review_note"])
    if as_json:
        _emit(report, True)
    else:
        console.print(report, markup=False)
    if code:
        raise typer.Exit(code)


@blocked_app.command("list")
def list_cmd(
    query: Annotated[str, typer.Option("--query", "--keyword", "-q")] = "",
    status: str = "pending",
    kind: str = "all",
    limit: Annotated[int, typer.Option(min=1, max=500)] = 100,
    offset: Annotated[int, typer.Option(min=0)] = 0,
    config: Config = None,
    mock: Mock = False,
    as_json: Json = False,
):
    """列出本机待复核记录与实时 QA 标记。"""
    with _command(config, mock, as_json) as (_, store, project, result):
        result.update(list_blocked(store, project=project, q=query, status=status, kind=kind,
                                   limit=limit, offset=offset))
        result.update(offset=offset, limit=limit, truncated=offset + limit < result["total"])


@blocked_app.command("edit")
def edit_cmd(
    row_id: Annotated[int, typer.Argument(help="待复核记录 ID", min=1)],
    translation: Annotated[str, typer.Option("--translation")],
    dry_run: Dry = True,
    config: Config = None,
    mock: Mock = False,
    as_json: Json = False,
):
    """修改一条待复核记录的本地候选译文。"""
    with _command(config, mock, as_json, readonly=dry_run) as (_, store, project, result):
        result.update(edit_blocked(store, row_id, translation, project=project, dry_run=dry_run))


@blocked_app.command("approve")
def approve_cmd(
    ids: Ids,
    stage: Annotated[int, typer.Option(help="目标阶段，支持 1 / 2 / 3 / 5")] = 1,
    force: Annotated[bool, typer.Option("--force", help="跳过 QA，仍检查词条身份、原文和当前状态")] = False,
    dry_run: Dry = True,
    config: Config = None,
    mock: Mock = False,
    as_json: Json = False,
):
    """预览或放行译文。平台未提供条件写入，读写间仍可能有并发编辑。"""
    with _command(config, mock, as_json, platform=True, readonly=dry_run) as (ctx, store, project, result):
        result.update(approve_blocked(store, ctx.client, ids, project=project, stage=stage,
                                      force=force, dry_run=dry_run))


@blocked_app.command("discard")
def discard_cmd(ids: Ids, dry_run: Dry = True, config: Config = None,
                mock: Mock = False, as_json: Json = False):
    """预览或丢弃待复核记录，平台词条保持原样。"""
    with _command(config, mock, as_json, readonly=dry_run) as (_, store, project, result):
        result.update(discard_blocked(store, ids, project=project, dry_run=dry_run))


@blocked_app.command("review")
def review_cmd(
    ids: Annotated[list[int] | None, typer.Option("--id", help="只复核指定待复核记录 ID，可重复")] = None,
    query: Annotated[str, typer.Option("--query", "--keyword", "-q")] = "",
    kind: str = "all",
    limit: Annotated[int, typer.Option(min=0, max=50000, help="最多送审条数，0 表示全部")] = 200,
    dry_run: Dry = True,
    config: Config = None,
    mock: Mock = False,
    as_json: Json = False,
):
    """用配置的模型复核待复核队列（预览仍可能产生模型费用，--yes 才写回平台）。"""
    from .pipelines.blocked_review import BlockedReviewPipeline
    from .store import BLOCKED_KINDS

    with _command(config, mock, as_json, platform=True, readonly=dry_run, open_store=False) as (ctx, _store, _project, result):
        kd = (kind or "all").strip().lower()
        if kd not in BLOCKED_KINDS:
            raise ValueError(f"kind 只能是 {' / '.join(BLOCKED_KINDS)}")
        if not result["database_exists"]:
            result.update(dry_run=dry_run, fetched=0, approved=0, fixed=0, manual=0,
                          guard_rejected=0, failed=0, written=0, would_write=0)
            return
        with ctx.model_step("blocked_review") as job_id:
            pipe = ctx.pipeline("blocked_review", BlockedReviewPipeline, job_id=job_id, strict_commit=True)
            stats = pipe.run(ids=ids or None, limit=limit, kind=kd, q=query, dry_run=dry_run)
        data = stats.as_dict()
        result.update(
            ok=not (stats.errors or stats.failed or stats.budget_stopped or stats.conflicts),
            dry_run=dry_run,
            fetched=data["fetched"],
            llm_batches=data["llm_batches"],
            approved=data["approved"],
            fixed=data["fixed"],
            manual=data["manual"],
            guard_rejected=data["guard_rejected"],
            failed=data["failed"],
            written=data["written"],
            would_write=data["would_write"],
            progress_synced=data["progress_synced"],
            budget_stopped=data["budget_stopped"],
            errors=data["errors"],
            warnings=data["warnings"],
            conflicts=data["conflicts"],
        )
