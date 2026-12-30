"""Headless export, validation, application and audit of translated string revisions."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer

from .cli_context import CLI_EXIT_EXCEPTIONS, _ctx, _emit, console
from .pipelines.revision_batch import (
    FAILURES,
    MAX_ITEMS,
    apply_batch,
    audit,
    export_batch,
    read_batch,
    read_queries,
    validate_batch,
)
from .server.redact import redact_diagnostic
from .store import Store

revise_app = typer.Typer(help="导出、校验和受控修订已译词条")

Config = Annotated[str | None, typer.Option("--config", help="共享 settings.json 或旧版 YAML")]
Mock = Annotated[bool, typer.Option("--mock")]
Json = Annotated[bool, typer.Option("--json")]
Dry = Annotated[bool, typer.Option("--dry-run/--yes", help="默认预览，--yes 执行")]
Limit = Annotated[int, typer.Option("--limit", min=1, max=MAX_ITEMS)]
Upgrade = Annotated[bool, typer.Option("--allow-stage-upgrade", help="允许目标阶段高于基线")]


@contextmanager
def _command(config, mock, as_json, *, platform=False, readonly=True):
    ctx = _ctx(config, mock, as_json=as_json, platform=platform)
    ctx.read_only = readonly
    result = {"ok": True}
    code = 0
    try:
        yield ctx, result
        if not result["ok"]:
            code = 1
    except CLI_EXIT_EXCEPTIONS:
        raise
    except FAILURES as exc:
        result = {"ok": False, "error": str(exc)}
        code = 2 if isinstance(exc, ValueError) else 1
    finally:
        ctx.close()
    # Changing any field in an exported batch would invalidate its identity.
    # Notes are redacted before the batch identity is computed.
    safe = result if result.get("format") == "ptz.revision.v1" else redact_diagnostic(result, ctx.redact)
    for finding in safe.get("findings", []):
        for issue in finding.get("issues", []):
            issue["hint"] = ctx.redact(issue["hint"])
    if as_json:
        _emit(safe, True)
    else:
        console.print(safe, markup=False)
    if code:
        raise typer.Exit(code)


@contextmanager
def _local(ctx):
    path = ctx.cfg.state_location / "agent.db"
    if path.is_file():
        with Store(path, readonly=True) as store:
            yield store
    else:
        yield None


@revise_app.command("export-batch")
def export_cmd(
    ids: Annotated[list[int] | None, typer.Option("--id", min=1, help="精确选择词条，可重复")] = None,
    input_path: Annotated[Path | None, typer.Option("--input", help="精确查证 JSON 清单")] = None,
    file_id: Annotated[int | None, typer.Option("--file-id", min=1)] = None,
    stage: Annotated[int | None, typer.Option("--stage")] = None,
    query: Annotated[str, typer.Option("--query", "-q")] = "",
    allow_reviewed: Annotated[bool, typer.Option("--allow-reviewed")] = False,
    limit: Limit = 100,
    out: Annotated[Path | None, typer.Option("--out", help="配合 --yes 写入新文件")] = None,
    dry_run: Dry = True,
    config: Config = None,
    mock: Mock = False,
    as_json: Json = False,
):
    """导出已译基线与术语快照，编辑 new_translation、target_stage 和 reason。"""
    with _command(config, mock, as_json, platform=True) as (ctx, result), _local(ctx) as store:
        if not dry_run and out is None:
            raise ValueError("--yes 仅用于配合 --out 写入新文件")
        if out is not None and not dry_run and (out.exists() or out.is_symlink()):
            raise ValueError("目标已存在，不覆盖修订批次")
        queries = read_queries(input_path) if input_path is not None else []
        batch = export_batch(
            ctx.client, ctx.cfg, store, mock=mock, limit=limit, ids=ids or [], queries=queries,
            file_id=file_id, stage=stage, query=query, allow_reviewed=allow_reviewed,
            redact_note=ctx.redact,
        )
        if out is None or dry_run:
            result.update(batch.model_dump())
            return
        try:
            with out.open("x", encoding="utf-8") as stream:
                stream.write(batch.model_dump_json(indent=2) + "\n")
        except FileExistsError as exc:
            raise ValueError("目标已存在，不覆盖修订批次") from exc
        result.update(mock=mock, project_id=batch.project_id, batch_id=batch.batch_id,
                      count=len(batch.items), truncated=batch.truncated, output=ctx.redact(str(out)))


@revise_app.command("validate-batch")
def validate_cmd(
    path: Path,
    allow_stage_upgrade: Upgrade = False,
    config: Config = None,
    mock: Mock = False,
    as_json: Json = False,
):
    """离线检查批次格式、阶段和快照术语，无需 API Token。"""
    with _command(config, mock, as_json) as (ctx, result):
        # FakeParaTranz.client() uses the fixed demonstration project.
        project = 6896 if mock else ctx.cfg.project.id
        batch = read_batch(path, ctx.cfg, project, mock)
        result.update(validate_batch(batch, ctx.cfg, allow_stage_upgrade=allow_stage_upgrade))


@revise_app.command("apply-batch")
def apply_cmd(
    path: Path,
    dry_run: Dry = True,
    allow_stage_upgrade: Upgrade = False,
    config: Config = None,
    mock: Mock = False,
    as_json: Json = False,
):
    """默认预览。--yes 提交，分块写前回读，逐条确认，可用原批次恢复。"""
    with _command(config, mock, as_json, platform=True, readonly=dry_run) as (ctx, result):
        batch = read_batch(path, ctx.cfg, ctx.client.project_id, mock)
        with _local(ctx) as store:
            result.update(apply_batch(
                batch, ctx.client, ctx.cfg, store, dry_run=dry_run,
                allow_stage_upgrade=allow_stage_upgrade, open_store=lambda: ctx.store,
            ))


@revise_app.command("audit")
def audit_cmd(
    batch_id: Annotated[str | None, typer.Option("--batch-id")] = None,
    limit: Limit = 50,
    config: Config = None,
    mock: Mock = False,
    as_json: Json = False,
):
    """只读查看修订审计，按时间倒序显示。"""
    with _command(config, mock, as_json) as (ctx, result):
        events = audit(ctx.cfg.state_location, batch_id=batch_id, limit=limit)
        result.update(events=events, count=len(events))
