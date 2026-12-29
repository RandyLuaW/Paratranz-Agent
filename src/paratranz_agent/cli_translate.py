"""Headless provider translation with bounded output and project handoff."""
from __future__ import annotations

from .cli_context import Ctx
from .llm import LLMNotConfigured
from .pipelines.translate import TranslatePipeline, WriteInterrupted
from .project_memory import counters


def translate_with_provider(
    ctx: Ctx, *, limit: int | None, dry_run: bool, files: list[str] | None = None,
    sync_terms: bool = True,
) -> dict:
    limit = ctx.run_limit(limit)
    route = ctx.redact(ctx.model_route("translate"))
    memory = ctx.project_memory()
    memory.init()
    scope = files if files is not None else ctx.cfg.translate.files
    with ctx.model_job("translate") as job_id:
        task = {
            "job_id": job_id, "status": "运行中或已中断", "dry_run": dry_run,
            "limit": limit if limit is not None else "流水线上限",
            "files": [ctx.redact(path) for path in scope], "route": route,
        }
        memory.record(task)
        data: dict = {}
        error_kind = ""
        error = ""
        before = ctx.legacy_usage() if ctx.settings is None else None
        try:
            ctx.check_budget(job_id, "translate")
            pipe = ctx.pipeline("translate", TranslatePipeline, job_id=job_id)
            data = pipe.run(limit=limit, dry_run=dry_run, files=files, sync_terms=sync_terms).as_dict()
        except WriteInterrupted as exc:
            data = exc.stats.as_dict()
            error_kind = "WriteInterrupted"
        except KeyboardInterrupt:
            error_kind = "KeyboardInterrupt"
        except LLMNotConfigured as exc:
            error_kind = type(exc).__name__
            error = ctx.redact(str(exc))[:240]
        except Exception as exc:  # CLI boundary. Keep raw provider messages in process.
            error_kind = type(exc).__name__
            if ctx.settings is not None:
                ctx.runtime.logs.add(ctx.redact(str(exc))[:500], level="error",
                                     job_id=job_id, source="cli")

        for key, kind in (
            ("budget_stopped", "BudgetExceeded"), ("write_chunks_failed", "WriteInterrupted"),
            ("manual_risk", "PlatformRecheckFailed"), ("files_unmatched", "NoMatchingFiles"),
            ("failed", "TranslationFailed"), ("errors", "TranslationFailed"),
        ):
            if not error_kind and data.get(key):
                error_kind = kind
        if not error_kind and data.get("blocked") and not data.get("would_write" if dry_run else "written"):
            error_kind = "QABlocked"

        term_sync = data.get("terms_sync") or {}
        terms_status = term_sync.get("reason") if term_sync else "not_run"
        warnings = data.get("warnings") or []
        if ctx.settings is not None:
            for level, messages in (("warn", warnings), ("error", data.get("errors") or [])):
                for message in messages[:5]:
                    ctx.runtime.logs.add(ctx.redact(str(message))[:500], level=level, job_id=job_id, source="cli")
            usage = ctx.runtime.usage.spent("job", job_id=job_id)
        else:
            after = ctx.legacy_usage()
            usage = {key: after[key] - before[key] for key in after}
            usage["tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        task.update(status="待检查" if error_kind else "本轮结束",
                    stats=counters(data), usage=usage, error_kind=error_kind)
        summary = {
            "ok": not error_kind, "project_id": memory.project_id, "job_id": job_id,
            "dry_run": dry_run, "limit": limit, "model_route": route[:180],
            "memory": str(memory.path), **task["stats"],
            "terms_status": terms_status,
            "warning_count": len(warnings) + int(term_sync.get("ok") is False),
            "usage": usage,
        }
        try:
            memory.record(task)
        except OSError as exc:
            summary.update(ok=False, handoff_updated=False)
            error_kind = error_kind or "HandoffWriteFailed"
            error = error or ctx.redact(str(exc))[:240]
        if error_kind:
            summary["error_kind"] = error_kind
        if error:
            summary["error"] = error
        return summary
