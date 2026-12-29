"""外部 Harness 使用的镜像与只读命令。"""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from itertools import islice
from pathlib import Path
from typing import Annotated

import httpx
import typer

from .cli_context import CLI_EXIT_EXCEPTIONS, Ctx, _ctx, _emit, console
from .mirror import LocalMirror, checked_path, export_local
from .models import STAGE_ZH, FileItem, Term, history_rows, string_view
from .pipelines.term_sync import sync_terms_from_platform
from .pipelines.translation_batch import apply_batch, export_batch, read_batch, validate_batch
from .qa import candidate_qa, name_terms
from .server.redact import redact_diagnostic
from .server.usage import UsageStore
from .store import BLOCKED_KINDS, Store

harness = typer.Typer()
translation = typer.Typer()
tm = typer.Typer()
blocked = typer.Typer()
harness.add_typer(tm, name="tm", help="只读翻译记忆")
harness.add_typer(blocked, name="blocked", help="只读复核队列")

Config = Annotated[str | None, typer.Option("--config", help="共享 settings.json 或旧版 YAML")]
Mock = Annotated[bool, typer.Option("--mock")]
Json = Annotated[bool, typer.Option("--json")]
Dry = Annotated[bool, typer.Option("--dry-run/--yes", help="默认预览，--yes 执行")]
Prefix = Annotated[str, typer.Option("--path", help="平台相对目录前缀")]
Limit = Annotated[int, typer.Option("--limit", min=1, max=500)]
Offset = Annotated[int, typer.Option("--offset", min=0)]
Query = Annotated[str, typer.Option("--query", "--keyword", "-q")]
FileID = Annotated[int | None, typer.Option("--file-id", "--file", min=1)]


@contextmanager
def _command(config, mock, as_json, *, platform=True, readonly=True):
    ctx = _ctx(config, mock, as_json=as_json, platform=platform)
    ctx.read_only = readonly
    result = {"ok": True, "mock": mock}
    code = 0
    try:
        result["project_id"] = ctx.client.project_id if platform or mock else ctx.cfg.project.id
        yield ctx, result
        if not result["ok"]:
            code = 1
    except CLI_EXIT_EXCEPTIONS:
        raise
    except (ValueError, OSError, RuntimeError, sqlite3.Error, httpx.HTTPError) as exc:
        code = 2 if isinstance(exc, ValueError) else 1
        result = {"ok": False, "error": str(exc)}
    finally:
        ctx.close()

    safe = redact_diagnostic(result, ctx.redact)
    if as_json:
        _emit(safe, True)
    else:
        console.print(safe, markup=False)
    if code:
        raise typer.Exit(code)


def _upload(root, path, dry_run, config, mock, as_json, *, create_only):
    from .server.extraction import execute_version_sync

    with _command(config, mock, as_json, readonly=dry_run) as (ctx, result):
        if path:
            checked_path(path)
        if ctx.cfg.state_location.resolve().is_relative_to(root.resolve()):
            raise ValueError("状态目录必须在输入镜像之外")
        mirror = LocalMirror.read(root, create_only=create_only)
        result.update(execute_version_sync(
            ctx.client, ctx.cfg.state_location, "", mirror=mirror, path=path,
            store=None if dry_run else ctx.store, migrate_translations="off",
            use_cache=False, dry_run=dry_run,
        ))
        result.pop("extraction_id")
        result.update(source_dir=str(root.resolve()), create_only=create_only)


@harness.command("import-local")
def import_local(root: Path, path: Prefix = "", dry_run: Dry = True,
                 config: Config = None, mock: Mock = False, as_json: Json = False):
    """校验五字段镜像并仅新建缺少的文件，跳过已有文件。"""
    _upload(root, path, dry_run, config, mock, as_json, create_only=True)


@harness.command("sync-local")
def sync_local(root: Path, path: Prefix = "", dry_run: Dry = True,
               config: Config = None, mock: Mock = False, as_json: Json = False):
    """按镜像路径与原 key 增量更新，保留平台已有译文，不删除。"""
    _upload(root, path, dry_run, config, mock, as_json, create_only=False)


@harness.command("export-local")
def export_local_cmd(out: Path, path: Prefix = "", min_stage: int = 3, dry_run: Dry = True,
                     config: Config = None, mock: Mock = False, as_json: Json = False):
    """按阶段筛选平台 JSON 镜像，导出到新目录或空目录。"""
    with _command(config, mock, as_json) as (ctx, result):
        result.update(export_local(ctx.client, out, prefix=path, min_stage=min_stage, dry_run=dry_run))


def _page(rows, limit, offset):
    items = list(islice(rows, offset, offset + limit + 1))
    return dict(items=items[:limit], offset=offset, limit=limit, truncated=len(items) > limit)


@harness.command()
def files(query: Query = "", limit: Limit = 100, offset: Offset = 0,
          config: Config = None, mock: Mock = False, as_json: Json = False):
    """列出平台文件和进度，按路径子串过滤。"""
    with _command(config, mock, as_json) as (ctx, result):
        rows = (f.model_dump(include=set(FileItem.model_fields)) for f in ctx.client.list_files()
                if query.casefold() in f.name.casefold())
        result.update(_page(rows, limit, offset))


@harness.command()
def strings(file_id: FileID = None, query: Query = "", stage: int | None = None,
            key: str | None = None, original: str | None = None,
            limit: Limit = 100, offset: Offset = 0, config: Config = None,
            mock: Mock = False, as_json: Json = False):
    """查词条。--key 和 --original 精确匹配，-q 搜索键、原译文和上下文。"""
    with _command(config, mock, as_json) as (ctx, result):
        if stage is not None and stage not in STAGE_ZH:
            raise ValueError("未知的词条阶段")
        def matches():
            for row in ctx.client.iter_strings(file=[file_id] if file_id else None,
                                               stage=stage, strict=True):
                if file_id and row.file_id != file_id:
                    raise ValueError("平台返回的词条不属于指定文件")
                if stage is not None and row.stage != stage:
                    continue
                if key is not None and row.key != key:
                    continue
                if original is not None and row.original != original:
                    continue
                if not query or any(query.casefold() in v.casefold() for v in
                                    (row.key, row.original, row.translation, row.context or "")):
                    yield string_view(row)
        result.update(_page(matches(), limit, offset))


@contextmanager
def _local(ctx: Ctx, result: dict | None = None):
    path = ctx.cfg.state_location / "agent.db"
    if result is not None:
        result["database_exists"] = path.is_file()
    if path.is_file():
        with Store(path, readonly=True) as store:
            yield store
    else:
        yield None


@harness.command()
def string(string_id: int, config: Config = None, mock: Mock = False, as_json: Json = False):
    """读取单条、平台改动历史及本机账本。"""
    with _command(config, mock, as_json) as (ctx, result), _local(ctx, result) as store:
        item = ctx.client.get_string(string_id)
        result.update(item=string_view(item), history=history_rows(getattr(item, "history", [])),
                      local_history=store.ledger_for_item(string_id, project=result["project_id"])
                      if store else [])


@harness.command()
def terms(query: Query = "", limit: Limit = 100, offset: Offset = 0,
          config: Config = None, mock: Mock = False, as_json: Json = False):
    """查平台术语、译名、变体和备注，不更新本地缓存。"""
    with _command(config, mock, as_json) as (ctx, result):
        rows = (t.model_dump(include=set(Term.model_fields)) for t in ctx.client.iter_terms(strict=True)
                if not query or any(query.casefold() in v.casefold() for v in
                                    (t.term, t.translation, t.note or "", *t.variants)))
        result.update(_page(rows, limit, offset))


@harness.command("sync-terms")
def sync_terms_cmd(
    dry_run: Annotated[bool, typer.Option("--dry-run/--yes", help="默认写入本地缓存，--dry-run 仅统计不落盘")] = False,
    config: Config = None,
    mock: Mock = False,
    as_json: Json = False,
):
    """从平台严格拉取完整术语表并刷新本地项目缓存（只读平台）。"""
    with _command(config, mock, as_json, readonly=True) as (ctx, result):
        if dry_run:
            with _local(ctx, result) as store:
                res = sync_terms_from_platform(
                    ctx.client, store, dry_run=True, raise_on_error=False
                )
        else:
            res = sync_terms_from_platform(
                ctx.client, lambda: ctx.store, dry_run=False, raise_on_error=False
            )
            result["database_exists"] = (ctx.cfg.state_location / "agent.db").is_file()
        result.update(res, dry_run=dry_run)


@tm.command("lookup")
def lookup(source: str, limit: Limit = 5, min_score: Annotated[float, typer.Option(min=0, max=1)] = 0.45,
           config: Config = None, mock: Mock = False, as_json: Json = False):
    """查询本机项目与共享 TM，精确命中优先。"""
    with _command(config, mock, as_json, platform=False) as (ctx, result), _local(ctx, result) as store:
        hits = store.tm_search(source, project=result["project_id"], top_k=limit,
                               min_score=min_score) if store else []
        result["items"] = [asdict(h) for h in hits]


@blocked.command("list")
def blocked_list(query: Query = "", status: str = "pending", kind: str = "all",
                 limit: Limit = 100, offset: Offset = 0, config: Config = None,
                 mock: Mock = False, as_json: Json = False):
    """查询本机待复核队列。"""
    with _command(config, mock, as_json, platform=False) as (ctx, result), _local(ctx, result) as store:
        if status not in ("pending", "approved", "discarded", "all"):
            raise ValueError("status 可选 pending、approved、discarded、all")
        if kind not in BLOCKED_KINDS:
            raise ValueError(f"未知分类，可选 {BLOCKED_KINDS}")
        result.update(store.blocked_list(project=result["project_id"], q=query, status=status,
                                         kind=kind, limit=limit, offset=offset)
                      if store else dict(items=[], total=0, pending_count=0))
        result.update(offset=offset, limit=limit, truncated=offset + limit < result["total"])


@harness.command()
def qa(string_id: int, translation: str | None = None, config: Config = None,
       mock: Mock = False, as_json: Json = False):
    """对平台词条或指定候选译文执行确定性检查，不调用模型，不更改阶段。"""
    with _command(config, mock, as_json) as (ctx, result), _local(ctx, result) as store:
        item = ctx.client.get_string(string_id)
        dst = item.translation if translation is None else translation
        cfg = ctx.cfg.review
        terms = store.term_all(project=result["project_id"]) if store else {}
        names = name_terms(terms) if ctx.cfg.translate.enforce_terms else {}
        report = candidate_qa(item.original, dst, cfg, terms, names)
        result.update(item=string_view(item), candidate=dst, cached_terms=len(terms),
                      passed=report.ok and bool(dst.strip()), issues=[i.as_dict() for i in report.issues])


@harness.command()
def history(string_id: int | None = None, pipeline: str = "", limit: Limit = 100, offset: Offset = 0,
            config: Config = None, mock: Mock = False, as_json: Json = False):
    """查询本机写入账本，可按词条 ID、流水线过滤。"""
    with _command(config, mock, as_json, platform=False) as (ctx, result), _local(ctx, result) as store:
        rows = store.ledger_recent(project=result["project_id"], item_id=string_id, pipeline=pipeline,
                                   limit=limit + 1, offset=offset) if store else []
        result.update(items=rows[:limit], truncated=len(rows) > limit, limit=limit, offset=offset)


@harness.command()
def usage(days: Annotated[int, typer.Option(min=1, max=365)] = 7,
          config: Config = None, mock: Mock = False, as_json: Json = False):
    """读取状态目录的用量账本，包含共享此目录的所有项目。"""
    with _command(config, mock, as_json, platform=False) as (ctx, result):
        path = ctx.cfg.state_location / "usage.db"
        result.pop("project_id")
        result.update(database_exists=path.is_file(), days=days, summary=None)
        if path.is_file():
            with closing(UsageStore(path, readonly=True)) as db:
                result["summary"] = db.summary(days=days)


@translation.command("export-batch")
def export_batch_cmd(limit: Limit = 100, file_id: FileID = None,
                     out: Path | None = None, dry_run: Dry = True, config: Config = None,
                     mock: Mock = False, as_json: Json = False):
    """导出待翻译快照。--out 文件名 --yes 将完整快照写入新文件，仅输出摘要。"""
    with _command(config, mock, as_json) as (ctx, result), _local(ctx) as store:
        batch = export_batch(ctx.client, ctx.cfg, store, mock=mock, limit=limit, file_id=file_id)
        result.update(batch.model_dump())
        if out is not None and not dry_run:
            with out.open("x", encoding="utf-8") as stream:
                json.dump(result, stream, ensure_ascii=False, indent=2)
            result.clear()
            result.update(ok=True, mock=mock, project_id=batch.project_id, batch_id=batch.batch_id,
                          count=len(batch.items), truncated=batch.truncated, output=str(out.resolve()))


@translation.command("validate-batch")
def validate_batch_cmd(path: Path, config: Config = None, mock: Mock = False,
                       as_json: Json = False):
    """离线检查快照和草稿，使用导出时的术语，不请求平台或模型。"""
    with _command(config, mock, as_json, platform=False) as (ctx, result):
        batch = read_batch(path, ctx.cfg, result["project_id"], mock)
        result.update(validate_batch(batch, ctx.cfg))


@translation.command("apply-batch")
def apply_batch_cmd(path: Path, dry_run: Dry = True, config: Config = None,
                    mock: Mock = False, as_json: Json = False):
    """按最新平台状态复核。默认预览，--yes 只向空白未翻译词条提交阶段 1。"""
    with _command(config, mock, as_json, readonly=dry_run) as (ctx, result):
        batch = read_batch(path, ctx.cfg, result["project_id"], mock)
        if dry_run:
            with _local(ctx) as store:
                result.update(apply_batch(batch, ctx.client, ctx.cfg, store, dry_run=True))
        else:
            result.update(apply_batch(batch, ctx.client, ctx.cfg, ctx.store, dry_run=False))
