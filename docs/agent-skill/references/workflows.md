# Headless workflows

Each `ptz` line represents one invocation. Replace the uppercase placeholders with individual arguments through your runner's argument array, or quote each substituted value according to your shell. Do not run the example lines as a script. `CONFIG` is the chosen configuration file. `*_ID` values come from the corresponding lookup, extraction or queue result. Paths refer to files or directories supplied by the operator. For a no-network rehearsal, use isolated mock state, add `--mock` where supported and keep model-backed steps disabled unless using a local test stub.

Capture stdout, stderr and the process exit code separately. Check the exit code and JSON result before running the next command. Run each authorized action separately after reviewing its preview. The [recovery guide](contracts-and-recovery.md) describes how to handle failures.

## 1. Verify configuration and exact strings

```text
ptz settings validate --config CONFIG --json
ptz doctor --config CONFIG --json
ptz lookup-strings --key KEY --workers 6 --scan-mode auto --config CONFIG --json
ptz string STRING_ID --config CONFIG --json
ptz strings --local-only --local-hours 24 --limit 10 --config CONFIG --json
```

Use shared `settings.json` for the first command. Confirm the configured project before using the returned IDs. A successful lookup can include `matched`, `ambiguous` and `not_found` results. Resolve ambiguity using an exact ID or file-scoped input before preparing a write. `strings --local-only` starts from the local upload ledger and reads current platform rows for those IDs. It cannot establish that an absent key is missing from the project. In `doctor`, a check with `ok: false` and `blocking: false` can coexist with top-level `ok: true`. Commands that require the unavailable capability still have their own prerequisites.

## 2. Extract and sync source files

```text
ptz extractors --config CONFIG --json
ptz extract generic-json SOURCE_DIR --opt rules=RULES_PATH --opt key_format=pointer --config CONFIG --json
```

For a synthetic fixture, use `menu.json` with `{"label":"Open","action":"go"}` and a rules file with `{"include_patterns":["label"],"exclude_key_names":["action"]}`. The selected field should be `label`. Inspect the resolved extractor, source directory and rules. A project-local extractor can shadow a built-in one. The subprocess can access files and the network. After confirming that the script is trusted and local execution is authorized, run:

```text
ptz extract generic-json SOURCE_DIR --opt rules=RULES_PATH --opt key_format=pointer --yes --accept-risk --config CONFIG --json
```

Carry its `extraction_id` into validation and the sync preview.

```text
ptz validate-extraction EXTRACTION_ID --config CONFIG --json
ptz sync-extraction EXTRACTION_ID --path TARGET_PREFIX --dry-run --config CONFIG --json
```

Check key uniqueness, target scope and the planned file and string changes. After platform sync is separately authorized, run:

```text
ptz sync-extraction EXTRACTION_ID --path TARGET_PREFIX --yes --config CONFIG --json
```

## 3. Translate blank strings and preview scoped review

Inspect the proposed export first. Use the separate `--out` command to write a new local draft after authorization.

```text
ptz translate export-batch --file-id FILE_ID --limit 20 --config CONFIG --json
```

```text
ptz translate export-batch --file-id FILE_ID --limit 20 --out BATCH_PATH --yes --config CONFIG --json
```

In the `ptz.translation.v1` draft, edit only `items[].translation`. Keep the batch and its snapshots intact. Then validate and preview the proposed writes.

```text
ptz translate validate-batch BATCH_PATH --config CONFIG --json
ptz translate apply-batch BATCH_PATH --dry-run --config CONFIG --json
```

Apply only when the approved scope matches the preview. Batch apply can move a blank string from stage 0 to stage 1 even if the wider configuration permits overwrites elsewhere. Existing translations belong in the revision workflow.

```text
ptz translate apply-batch BATCH_PATH --yes --config CONFIG --json
```

Use the platform filename or an approved file pattern for `FILE_SCOPE`. Review preview may call a configured model. Check the returned file scope before deciding whether to authorize review writes.

```text
ptz review --file FILE_SCOPE --dry-run --config CONFIG --json
```

## 4. Revise existing translations

Choose an exact export by ID or a terminology scan. Preview the chosen route first.

```text
ptz revise export-batch --id STRING_ID --config CONFIG --json
ptz revise scan-terms --term TERM --term-source platform --workers 6 --out-batch DRAFT_PATH --dry-run --config CONFIG --json
```

`scan-terms` defaults to nonempty translations in stages 1, 2 and 3. To include stage 5, explicitly select it with `--stage 5 --allow-reviewed` and obtain authorization for reviewed strings. `--term` filters locally after resolving terminology and name aliases. Current QA does not use the platform's `caseSensitive` setting. Review terminology notes within the string's context. Require `scan_complete` before exporting. Check `truncated` separately to see whether the draft or result covers every finding within the scan scope.

Write a new local draft through the chosen route after authorization. Use a new path. The scan draft preserves the baseline translation and stage and prefills `reason`.

```text
ptz revise export-batch --id STRING_ID --out DRAFT_PATH --yes --config CONFIG --json
```

```text
ptz revise scan-terms --term TERM --term-source platform --workers 6 --out-batch DRAFT_PATH --yes --config CONFIG --json
```

In `ptz.revision.v1`, edit only `new_translation`, `target_stage` and `reason`. Changing only `reason` leaves the item `unchanged`. Keep the baseline and batch identity intact. Retain the baseline stage unless the project workflow authorizes a change.

```text
ptz revise validate-batch DRAFT_PATH --config CONFIG --json
ptz revise apply-batch DRAFT_PATH --dry-run --config CONFIG --json
```

After explicit platform write authorization, apply and inspect the audit using the batch's `batch_id`.

```text
ptz revise apply-batch DRAFT_PATH --yes --config CONFIG --json
```

```text
ptz revise audit --batch-id BATCH_ID --config CONFIG --json
```

## 5. Resolve the blocked queue

List the queue, inspect its QA details and use its queue IDs. A queue ID identifies a queue entry. A platform string ID identifies the underlying text. Choose the action that fits the case and preview it.

```text
ptz blocked list --config CONFIG --json
ptz blocked edit QUEUE_ID --translation CANDIDATE --dry-run --config CONFIG --json
ptz blocked approve QUEUE_ID --stage 1 --dry-run --config CONFIG --json
ptz blocked discard QUEUE_ID --dry-run --config CONFIG --json
ptz blocked review --id QUEUE_ID --dry-run --config CONFIG --json
```

Run only the separately authorized action. If an edit changes the candidate, preview approval against the new state. Model review can call the configured model during preview. Approval with `--force` only bypasses QA. Identity, original text, stage, blank translation and queue checks still apply.

```text
ptz blocked edit QUEUE_ID --translation CANDIDATE --yes --config CONFIG --json
```

```text
ptz blocked approve QUEUE_ID --stage 1 --yes --config CONFIG --json
```

```text
ptz blocked discard QUEUE_ID --yes --config CONFIG --json
```

```text
ptz blocked review --id QUEUE_ID --yes --config CONFIG --json
```

If a confirmed platform write is reported alongside a queue conflict, inspect both the platform string and local queue entry before attempting another action.

## 6. Write back and inspect the report

Keep the original package unchanged. Choose a separate `OUTPUT_DIR` and set the intended minimum translation stage. The example uses stage 3.

```text
ptz extraction-show EXTRACTION_ID --config CONFIG --json
ptz writeback EXTRACTION_ID --out-dir OUTPUT_DIR --min-stage 3 --dry-run --config CONFIG --json
```

Check stage and placeholder skips, file failures and fetch completeness. After local output is authorized, run:

```text
ptz writeback EXTRACTION_ID --out-dir OUTPUT_DIR --min-stage 3 --yes --config CONFIG --json
```

```text
ptz extraction-show EXTRACTION_ID --config CONFIG --json
ptz writeback-clean --id EXTRACTION_ID --scope reports --dry-run --config CONFIG --json
```

Execution saves a redacted `last_report`, including partial failures. Preview leaves the previous report untouched. If `report_saved` is false, inspect `report_save_error` and the output directory before considering a retry. A report storage failure can occur after files were written. Check `failed_files`, `pulled_truncated` and `errors` before treating the output as ready. The cleanup preview is optional and confers no authorization to remove reports or backups.
