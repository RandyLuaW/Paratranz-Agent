<div align="center">

<img src="docs/assets/logo-full.jpg" width="760" alt="Paratranz Agent">

# Paratranz Agent

**A headless ParaTranz CLI for localization teams and external agents. Extract game text, sync revisions, translate, review and write back approved translations.**

[![CI](https://github.com/RandyLuaW/Paratranz-Agent/actions/workflows/ci.yml/badge.svg)](https://github.com/RandyLuaW/Paratranz-Agent/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/RandyLuaW/Paratranz-Agent?color=76bad9)](https://github.com/RandyLuaW/Paratranz-Agent/releases/latest)
[![License](https://img.shields.io/badge/license-source--available-lightgrey.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Linux-lightgrey.svg)](https://github.com/RandyLuaW/Paratranz-Agent/releases/latest)

[简体中文](README.md) ｜ English ｜ [WebUI Guide (in Chinese)](WebUI说明.md) ｜ [**Download for Windows**](https://github.com/RandyLuaW/Paratranz-Agent/releases/latest)

</div>

---

## ✨ What This Project Is For

Starting with v0.6, `ptz` is the primary interface for day-to-day localization and automation. An external agent prepares game-specific rules and handles exceptions. The CLI runs batches and can return JSON. Local extraction and validation work offline without a web server, browser, MCP server or model credentials. The WebUI remains available as an optional install.

Use `ptz import-local` to create files from five-field JSON mirrors, `ptz sync-local` for incremental updates, and `ptz export-local` to deliver checked translations. All three preview by default. Query strings, terms, QA findings and local records from the CLI without starting a server. See the [mirror workflow](docs/headless.md#直接接入外部五字段工程).

For drafts prepared outside the CLI, run `ptz translate export-batch`, fill in each translation, then run `ptz translate validate-batch` offline. Preview with `ptz translate apply-batch` before adding `--yes`. Only blank, untranslated entries are eligible. They enter stage 1 and still need review. See [batch translation and recovery](docs/headless.md#外部翻译批次) (Chinese). For batch lookup across large projects, terminology consistency audits, and controlled revisions of existing translations, use `ptz lookup-strings` (concurrent / server-narrowed paging without `file_id`) and `ptz revise` (`scan-terms` draft generation, `ptz.revision.v1` baseline checks, crash recovery and redacted audit). See [controlled revision batches](docs/headless.md#已译词条受控修订批次) (Chinese).

To use your configured model, preview with `ptz translate --config <settings.json>` and `ptz review --file <scope>`, then add `--yes` when you are ready to submit. A preview can incur model charges. Run `ptz project-memory` to find the local handoff files. See [provider translation and project handoff](docs/headless.md#api-商源翻译与项目接力) (Chinese).

Start with the [headless walkthrough in Chinese](docs/headless.md) or load the portable [external agent skill package](docs/agent-skill/SKILL.md). The download link above points to the current stable release. To try v0.6, choose a v0.6 package from [Releases](https://github.com/RandyLuaW/Paratranz-Agent/releases) or install from a source revision that includes the commands you need.

---

## 🚀 Features

### Optional WebUI (Global Agent Hub and Per-Project Customization)

The **Agent Hub** view under Workbench upgrades the single-turn command box into a three-pane, multi-session Harness console supporting both native OpenAI `tools` and automatic JSON-action fallback for gateways without tool-calling support:

- **Global orchestration & sub-agent delegation**: inspect project progress, strings, blocked queue, extractions, and writeback reports, dispatch any pipeline through the unified `JobRunner`, and delegate read-only research to isolated-context sub-agents (with a dedicated `agent_sub` model route that inherits `agent` when unset).
- **Game workspace I/O, direct extractor edits & controlled local commands**: bind a game directory to browse/search/read source files, patch or add localization helper files with Unified Diff approval cards and automatic pre-write snapshots (`.ptz-state/agent_backups/` with one-click restore), edit extractor scripts directly and trial-run them, and execute custom local commands under Job Object process-tree/timeout guards with credential env stripping.
- **Two-layer local self-customization**:
  - **Layer 1 hot customizations (upgrade-safe, no restart)**: stored in `.ptz-state/customizations/` for per-project QA/placeholder rules (extra placeholders, ignore list, forbidden patterns) and reusable macros dynamically mounted as `macro_<id>`.
  - **Layer 2 local source self-patch (high-risk switch + mandatory L3 approval)**: lets the agent inspect and patch the local `paratranz_agent` Python/WebUI source with mandatory pre-write syntax checks and full snapshots (`.ptz-state/self_patch_backups/`). Modifying `.py` files prompts the user to click **Restart server** manually (never auto-restarted by the agent), with one-click WebUI rollback and emergency CLI recovery (`ptz self-patch rollback --all`).
- **Tiered risk gates (L0–L3) & project memory**: `strict` / `balanced` / `autonomous` session modes where L3 critical actions (in-place game overwrite, platform deletions, destructive commands, source self-patching) always require explicit per-action approval; per-project Markdown memory (`.ptz-state/memory/`) is injected across sessions.

### Five pipelines (invocable from the `ptz` CLI or the UI)

| Pipeline | Responsibility | Implementation notes |
| --- | --- | --- |
| **Plan** `plan` | Shards work by directory, bins shards by untranslated volume, and produces task briefs with acceptance criteria | Directories are the sharding unit; deduplication keys exclude volatile counts, so repeated runs never create duplicate tasks |
| **Translate** `translate` | Exact translation-memory hits are reused directly; the remainder is submitted to the model in batches together with the glossary, TM references, and style requirements | Entries whose placeholders do not match are rejected locally and never written to the platform |
| **Review** `review` | Runs nine deterministic QA rule classes first; `error`-level findings are rejected outright, and the rest go to an LLM second pass | Verdicts are **fail-closed**: unless the model explicitly passes an entry, it does not pass |
| **Glossary** `glossary` | Extracts terms from source / finalized-translation sentence pairs, supplements them with frequency statistics, and imports them in bulk | The platform glossary is fetched before publishing; if that fetch fails, publishing is abandoned so that hand-maintained terms are never overwritten |
| **Style guide** `styleguide` | Generates Markdown from the project's actual file composition, progress, glossary, and QA rule set, then publishes it as an announcement | When an announcement with the same title exists, it is updated rather than created anew |

### Bidirectional link: game files ⇄ platform

This is what distinguishes the tool from the platform's own client: **extraction** and **writeback** share a single locator scheme.

```
 Game files ──extractor──▶ JSONL strings ──import──▶ platform ──translate/review──▶ confirmed strings
   ▲                                                                                                 │
   └─────────────────────── writeback (replace in place by key) ◀────────────────────────────────────┘
```

- **Extraction**: a pluggable extractor protocol — one directory maps to an `extractor.yaml` and an entry script, and outputs JSONL. Three extractors are built in (generic JSON with declarative path rules & schema probing, generic regex, and RPG Maker MV/MZ); supports 1:1 mirrored directory export and batch upload of 5-field ParaTranz JSON arrays (preserving `context`), and an agent can read a game directory, consult active local skills, generate an extractor, and trial-run writeback compatibility automatically.
- **Writeback**: writes confirmed translations that **meet the threshold** (default: checked) back into the game files with RFC 6901 JSON Pointer precision, pre-write placeholder parity checks, post-write syntax checks, and optional static override directory overlay (fonts/images), producing a runnable localized build.

**Key design: the key is the locator.** During extraction, the relative file path and the position within that file are encoded into the key (for example `data/Actors.json::[12].name`, `Map001.json::ev3p0[45]`, `cfg/ui.txt::L123#1`). Writeback therefore never has to re-parse a game format: it returns to the original position by key and replaces the text there.

Writeback enforces **three safety constraints** — better to skip a write than to write the wrong thing:

1. **Source-text verification**: the text currently in the file must match the source text recorded on the platform; otherwise the entry is skipped and reported as a "source text mismatch". After a game update, keys shift wholesale, and forcing a write would corrupt data.
2. **No in-place edit by default**: output goes to a separate directory. The default is a **full mirror**, in which unchanged files are copied verbatim and changed files are written as rewritten versions, so the target directory can replace the game directory directly; **changed files only** is also available.
3. **In-place edit requires explicit authorization and backs up automatically**: it needs a five-second countdown confirmation plus a mandatory backend `accept_risk` check. Backups are written to the state directory (never inside the game directory, where the next extraction would rescan them as source files) and a manifest is generated.

### String workbench

Translation and review modify remote data in batches, so failures need to be visible and fixable by a human:

- **Per-string progress**: every finished batch is pushed to the UI — the Jobs page shows which strings the model is handling right now, and in the Files page the matching rows update **in place** (translation, stage badge, status chip). A failed batch gives every string a terminal state instead of leaving rows "in flight". Dry-run only shows a "(dry run)" chip and never rewrites row content.
- **Every string of a file**: click any file row to expand all of its strings (paged), edit translations in place, filter by stage, or filter within the page.
- **Browse and filter**: page through strings by stage and file, with original, translation, stage and file. The platform offers no server-side full-text search, so filtering applies to the current page only (stated in the UI).
- **Batch actions**: tick several strings to change stage, clear translations, or **re-translate only the selected ones** (one platform batch request; re-translation submits a job restricted to those ids).
- **Manual edit written back**: edit a translation or a stage and save — it is written to the platform and the UI refreshes with the platform's read-back. If the platform does not confirm, the app reports an error rather than showing "saved".
- **Two record sources**: local processing log (what the pipelines did to that string) and the platform's manual change log (the platform only records edits made in its web UI; API batch writes do not appear there).

### Models and cost

- **Multi-provider management**: one source can host multiple models (useful for relays, aggregation gateways, and similar setups), each with independent parameters. Available models can be probed in one click, and connectivity and latency are checked per model.
- **Per-task model routing**: all 8 stages — Agent Hub, Sub-Agent (`agent_sub`, inheriting `agent` when unset), translate, review, blocked review, glossary, style guide, and extractor generation — route independently so lighter tasks can use smaller models.
- **Cost control**: every call is metered, with four budget dimensions (per call, per job, daily, monthly); when a limit is exceeded you can either warn only or hard-block.

### Other

- **Dark and light themes**: follow the system or switch manually; both palettes are chosen against contrast standards
- **Observability**: live logs over SSE, the job queue, usage and spend statistics, and data pages for strings, TM, glossary, and ledger
- **Native OS file & folder picker**: every directory/file input in the WebUI includes a "Browse…" button that opens the native OS file manager (including Windows portable builds)
- **Local plugin & skill dynamic linking**: auto-discovers local skill/plugin roots (following symlinks and Windows Junctions), supports zero-copy dynamic injection into Agent with on-demand loading or one-click local copy import, plus batch selection and management for SKILLs, plugins, and MCP servers
- **Configurable prompts**: the system prompt for all 8 stages plus the global prefix can be replaced in the UI; leaving a field empty falls back to the built-in default

---

## 🖥 Interface Preview

<table>
<tr>
<td width="50%"><img src="docs/screenshots/overview-dark.png" alt="Overview"><br/><sub><b>Overview</b>: progress, directory distribution, recent jobs, and run status on a single screen</sub></td>
<td width="50%"><img src="docs/screenshots/writeback-light.png" alt="Writeback"><br/><sub><b>Writeback</b> (light theme): select a record → set the threshold and output form → generate a report</sub></td>
</tr>
<tr>
<td><img src="docs/screenshots/extract-dark.png" alt="Extraction"><br/><sub><b>Extraction</b>: extractor management, risk warnings, and extraction records</sub></td>
<td><img src="docs/screenshots/models-dark.png" alt="Models"><br/><sub><b>Models</b>: source → model → task routing, three layers</sub></td>
</tr>
<tr>
<td><img src="docs/screenshots/strings-dark.png" alt="Strings Workbench"><br/><sub><b>Strings</b>: cross-page / full-file search, stage filter, batch actions, and read-back details</sub></td>
<td><img src="docs/screenshots/blocked-dark.png" alt="Review Queue"><br/><sub><b>Review Queue</b>: in-place editing, live placeholder checks, and dedicated-model Agent review</sub></td>
</tr>
<tr>
<td><img src="docs/screenshots/extensions-dark.png" alt="Plugins & Skills"><br/><sub><b>Plugins &amp; Skills</b>: local skill auto-discovery, zero-copy dynamic linking, and batch management</sub></td>
<td><img src="docs/screenshots/prefs-light.png" alt="Settings"><br/><sub><b>Settings</b> (English, light theme): theme modes, interface language and about</sub></td>
</tr>
</table>

> Screenshots were taken with `ptz serve --mock` (the built-in fake-platform demo mode, which never touches a real project).

---

## 🏁 Quick Start

### Option 1: Windows portable package (no programming environment required)

Download `paratranz-agent-x.y.z-win64.zip` from
[**Releases**](https://github.com/RandyLuaW/Paratranz-Agent/releases/latest) and extract it to any directory. The path may contain non-ASCII characters and spaces. Run `.\ptz.bat version` in PowerShell to check the version. The headless commands below require v0.6.

| File | Purpose |
| --- | --- |
| **`ptz.bat`** | Command-line entry point (equivalent to `ptz`; arguments pass through unchanged, e.g. `ptz.bat status`) |
| **`web.bat`** | Starts the optional visual console and opens `http://127.0.0.1:8787` in the browser |

**No Python installation and no online dependency install required**: the archive bundles the official Python runtime and all dependencies, about 20 MB in total.

- To preview the interface first: `web.bat --mock` (a built-in fake platform that exercises all five pipelines without touching a real project). This mode **simulates only the ParaTranz platform, not the model**: translation and review still require a working model API
- Data lives in `.ptz-state\` inside the extracted directory (tokens, keys, jobs, and extraction records); copying that directory is a complete backup, and moving it carries everything to another machine
- Uninstalling means deleting that directory: nothing is written to the registry and no system service is installed
- The package includes `快速上手.txt` (quick start), covering first-run configuration, common problems, and uninstall instructions

### Option 2: Install from source

```bash
git clone https://github.com/RandyLuaW/Paratranz-Agent.git
cd Paratranz-Agent
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux/macOS: source .venv/bin/activate
pip install -e .
```

Python 3.11 or newer is required. For the optional legacy WebUI, run the following commands.

```bash
pip install -e ".[web]"
ptz serve            # open http://127.0.0.1:8787
ptz serve --mock     # demo mode: no token required; the model API is still required
```

On Windows you can also double-click `web.bat` in the repository.

### Configure the project and models

For headless use, run `ptz init` to create `config/agent.yaml`, fill in `project.id`, and provide the platform token through `PTZ_API_TOKEN`. Configure a model endpoint, name and credentials when a task requires a model. To reuse existing WebUI settings, pass `--config <settings.json>`. See the [configuration lookup order](docs/headless.md#harness-调用约定) (Chinese).

For WebUI setup, use the Project and Models pages.

1. **Project page**: enter the ParaTranz API token and the project ID, then click **Test connection**
2. **Models page**: configure an OpenAI-compatible API (base URL, key, model name); **Fetch model list** probes it automatically

Once this is done, you can issue instructions directly on the Overview page or act from any feature page.

### Common commands

```bash
ptz doctor                       # health check: token, permissions, platform capability flags
ptz status                       # project progress overview
ptz extractions --json           # list local extraction records and their IDs for writeback
ptz sync-terms --dry-run --json   # preview local term cache refresh, then omit --dry-run to apply
ptz plan --dry-run               # dry-run the plan, no writes to the platform
ptz translate --limit 200 --yes  # translate 200 strings for real
ptz review --yes                 # review and write the results back to stage
ptz glossary --yes               # extract terms and publish them
ptz styleguide --yes             # generate the style guide and publish it as an announcement
ptz writeback <extraction-record-id> --yes  # write confirmed translations back into the game files
ptz watch                        # resident daemon: run jobs as they arrive, otherwise wait
```

Sync and writeback default to a preview. Use `--yes` to apply changes. Running an extractor also requires `--accept-risk`. Check each command’s `--help` for JSON support.

---

## 🔐 Security Design

This tool **executes code on the user's machine** (extractors), **modifies game files** (writeback), and **incurs model usage costs** (translation). The following measures follow from that:

| Risk | Mitigation |
| --- | --- |
| An extractor amounts to arbitrary code execution on the host | A persistent warning banner, a five-second countdown confirmation, and a mandatory backend `accept_risk` check; because the check sits in the **tool layer**, none of the three entry points — the router, `POST /api/jobs`, and `/api/agent` — can bypass it |
| Prompt injection steering the agent into a dangerous action | `/api/agent` never auto-executes dangerous tools; it lists the steps awaiting confirmation, which run only after the user approves them |
| Writeback overwriting game files | Output goes to a separate directory by default; in-place edit requires explicit authorization and backs up automatically with a generated manifest |
| Credential leakage | Stored only in the local `settings.json` with tightened file permissions; the API echoes only the last few characters; logs, SSE streams, and error responses are redacted uniformly |
| Any web page calling the local WebUI | `Host` and `Origin` are validated, defending against DNS rebinding and CSRF |
| Accidentally targeting a real project | Demo and real modes are clearly distinguished in the UI with a `DEMO` marker |

---

## 📚 Documentation

| Document | Contents |
| --- | --- |
| [WebUI Guide (in Chinese)](WebUI说明.md) | How to use each page, the two safety switches, and an API overview |
| [CONTRIBUTING](CONTRIBUTING.md) | Contribution guidelines, product invariants, and local verification commands |
| [config/agent.example.yaml](config/agent.example.yaml) | Configuration file template (everything can also be configured in the UI) |
| `ptz --help` / `<subcommand> --help` | Command-line usage (write operations default to a dry run and require `--yes`) |

---

## 🛠 Development

```bash
pip install -e ".[dev]"
python -m pytest tests -q      # unit and end-to-end tests (fully offline, using an in-memory fake platform)
python smoke.py                # full CLI smoke run
python web_smoke.py            # WebUI smoke test over real HTTP requests
python -m ruff check --select F,E9,B,S102,S301,S307,S506,S608,ASYNC src tests smoke.py web_smoke.py tools
```

CI runs Python 3.11 and 3.13 on both ubuntu and windows. The repository also ships several tools that validate against the real platform (they require your own token; use them with care):

- `tools/build_portable.py`: builds the Windows portable package (downloads the official embeddable Python, packs the zip, and generates self-check data and a sha256), completing a release in one command
- `tools/realcheck.py`: health check against the real platform, covering endpoint response shapes, QA rule distribution, sampling re-review, and stage reset
- `tools/verify_writeback_real.py`: end-to-end writeback validation against the real platform (creates its own temporary files and cleans them up afterwards)
- `tools/check_spec_coverage.py`: compares `client.py` with the official OpenAPI spec via AST to catch wrong endpoints and parameter names

---

## ⚖️ Disclaimer and Free-of-Charge Notice

### Scope of liability

This project is a **third-party tool** and is not affiliated with ParaTranz. It calls the ParaTranz API under the user's identity, so please confirm your project permissions and the platform's terms yourself.

Destructive actions (running extractor scripts, rewriting game files in place, sending write requests to a real project) all require explicit user confirmation, and **you bear the consequences**. Validate them in `--mock` demo mode or on an idle project before using a live one.

### This software is completely free

This software is **completely free of charge**. The only official distribution channel is this repository: <https://github.com/RandyLuaW/Paratranz-Agent>.

If you obtained it through any paid channel (paid download sites, resold bundles, paid installation services, "members-only" collections), please request a refund immediately and download it from the Releases page at no cost. The official repository never charges you, and there is no "activation code", "license key", or "insider build" to buy.

The same notice appears in the console on first launch (bilingual), and permanently under Settings → About. Full text: [`NOTICE.txt`](NOTICE.txt); the portable package also ships `免费声明.txt`.

---

## 📄 License

This project uses a [custom source-available license](LICENSE). It is **not** an OSI-approved open-source license; the English text in `LICENSE` is authoritative.

In short: free to use, modify and redistribute at no charge; redistribution must credit the original author (RandyLuaW) and include the official repository link <https://github.com/RandyLuaW/Paratranz-Agent>; providing this software (or a modified version) to third parties as a network service for a fee — in any form — is not permitted, and if you modify this software and offer it as a network service you must prominently provide the complete corresponding source code of your modified version to remote users free of charge under the same license. All rights not expressly granted are reserved by the author.

Third-party dependencies keep their own licenses; see [`THIRD-PARTY-LICENSES.txt`](THIRD-PARTY-LICENSES.txt).

A **commercial or alternative license** is available on request: if you need to use this software in a way the default license does not permit — charging for a network service built on it, or integrating it into a closed-source product — open an issue to discuss a separate written license. Until then every restriction applies in full. The license also carries a patent grant from contributors and a 30-day cure period after written notice of a breach.
