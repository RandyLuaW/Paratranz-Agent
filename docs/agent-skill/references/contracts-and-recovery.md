# CLI contracts and recovery

## Read each result before continuing

Capture the process exit code, stdout and stderr separately. For single-invocation recipes that support `--json`, parse stdout as one JSON value. When the payload includes `ok`, require exit code 0 and `ok: true` before moving to the next step. A failed command can still return JSON with useful details. A parser error may return usage on stderr and leave stdout empty.

| Exit code | Typical meaning | Agent action |
| --- | --- | --- |
| 0 | The command completed | Check the command's result fields and confirm the intended effect. A successful lookup can contain misses. A successful preview may propose zero changes. |
| 1 | Execution or validation failed | Read the structured result if present. Separate QA failures, conflicts, incomplete reads and partial writes before deciding what to do. |
| 2 | Arguments or a prerequisite need correction | Check stderr, the payload if present, and the command's `--help`. Fix the input or configuration before trying again. |

The top-level `init` and `version` commands are text-only. Parse `watch --json` as a stream of per-round objects with `round` and `totals`. The `qa` result uses `passed` for the candidate's QA outcome. In `doctor`, consult `blocking` on individual checks and use the top-level `ok` for readiness.

## Review effects and protect data

- A preview can read the live platform. Model-backed commands such as `review` and `blocked review` can also invoke a configured provider. `--mock` replaces the platform backend. Use isolated state and disable model-backed steps or supply a local stub for a no-network run.
- Review platform writes, local output, settings or cache changes, and cleanup as separate effects. Preview flags are command-specific. Check `--help` and the proposed scope before execution. Agent-generated recipes may prepare arguments and summarize results. The operator approves effects that require authorization.
- Use stable identifiers and a minimal status summary in shared logs. Keep credentials, raw stderr, full settings, original strings, translations and batch payloads out of shared logs. Read detailed outputs in the approved workspace.

## Decide how to resume an interrupted write

1. **Pause further writes.** Retain the original batch, the same project configuration and the same state directory. Record the batch ID and affected IDs. Previously confirmed chunks are durable. The platform has no atomic conditional update, so another writer can change a string between readback and write.
2. **Read the evidence.** Inspect `written`, `unconfirmed`, `conflicts` and `error` when present. Use `ptz string STRING_ID --config CONFIG --json` for exact platform readback. For revisions, also inspect `ptz revise audit --batch-id BATCH_ID --config CONFIG --json`. An audit intent or a successful HTTP request alone does not confirm a string write.
3. **Preview again with the same batch.** Remove `--yes` and use `--dry-run` on the matching `apply-batch` command. Compare its scope with the authorization. Handle the result per item:
   - `conflicts`: read the current platform value and determine whether a new batch needs to be prepared. Leave the old baseline intact. If revision preflight finds any conflict, the batch is refused.
   - `unconfirmed`: use readback and the checkpoint to establish the outcome before authorizing another write.
   - `recoverable`: matching platform state plus a local checkpoint permits bookkeeping recovery. The next authorized execution records the item in `recovered` without resubmitting its write.
   - `ready`: eligible for submission after the new preview is reviewed. An `already_applied` revision needs no further write.
4. **Check the new result.** Examine confirmed writes, recovered entries and remaining conflicts. When bookkeeping or progress refresh returns warnings, use the platform string as evidence of current text and stage. For a blocked queue conflict after a confirmed platform write, inspect the queue entry and string independently before deciding on another action.
5. **Inspect local outputs before retrying writeback.** A failed command may already have produced some files. Check `failed_files`, `pulled_truncated`, `errors` and the output directory. If `report_saved: false`, read `report_save_error` and inspect existing output before deciding whether to retry. Use `extraction-show` to inspect the saved `last_report` and preview cleanup separately.
