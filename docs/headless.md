# ParaTranz Agent 无头 CLI 指南

本指南适用于 v0.6 系列。外部 Harness 负责分析样本和维护项目规则。`ptz` 可完成提取、校验、平台同步、翻译和回写，基础安装无需启动后台服务。Windows 免安装包使用 PowerShell 中的 `.\ptz.bat`，源码安装使用 `ptz`。需要把无头 CLI 直接接入任意外部 Agent Harness 时，也可参考便携编排包 [docs/agent-skill/SKILL.md](agent-skill/SKILL.md)。

## 离线最小示例

在 Python 3.11 以上的虚拟环境里，从仓库根目录执行 `python -m pip install -e .`。以下 PowerShell 示例使用新建的临时项目。示例不需要真实 Token、模型或本机技能。保持同一个终端，若配置过 `PTZ_STATE_DIR`，请先在测试进程中清空该变量，以便隔离模拟数据。

```powershell
$demo = Join-Path ([IO.Path]::GetTempPath()) ("ptz-demo-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path "$demo/01-original/Game/data" | Out-Null
Set-Location $demo
Set-Content -Encoding utf8 -Path ./01-original/Game/data/menu.json -Value '{"label":"Open","action":"go"}'
Set-Content -Encoding utf8 -Path ./rules.json -Value '{"include_patterns":["label"],"exclude_key_names":["action"]}'
ptz init
ptz extractors --json
$opts = @("generic-json", "./01-original/Game", "--opt", "rules=rules.json", "--opt", "key_format=pointer")
ptz extract @opts --json
```

预览返回实际脚本路径、原包与状态目录，不执行脚本。项目内同名提取器优先于内置版本。确认预览指向受信任的脚本后，才执行下一段。提取器可以访问本机文件和网络，进程资源限制并不隔离这些资源。

```powershell
$result = ptz extract @opts --yes --accept-risk --json | ConvertFrom-Json
if ($LASTEXITCODE -ne 0 -or !$result.ok -or !$result.extraction_id) { throw "提取失败" }
$id = $result.extraction_id
ptz extractions --limit 10 --json
if ($LASTEXITCODE -ne 0) { throw "读取提取记录失败" }
ptz validate-extraction $id --json
if ($LASTEXITCODE -ne 0) { throw "校验失败" }
ptz sync-extraction $id --mock --path demo --dry-run --json
```

预期提取一条 `data/menu.json::/label`，控制值 `go` 不进入原文。模拟预览的 `totals.files_create` 和 `totals.strings_added` 均为 1。重跑后续操作时，传入同一个 `extraction_id`。同步的 `--path demo` 把范围限制在模拟平台的独立目录。

`ptz extractions [--limit N] [--config PATH] [--json]` 只读本地记录，默认最多返回 50 条，取值范围为 1 到 500。JSON 包含 `ok` 和 `extractions`。可从列表取 `job_id` 传给 `validate-extraction`、`sync-extraction` 和 `writeback`。

## Harness 调用约定

- 优先使用显式 `--config`。省略时先在 `PTZ_STATE_DIR` 指定的目录（默认当前目录下的 `.ptz-state`）查找 WebUI 的 `settings.json`，找不到才读取当前目录的 `config/agent.yaml`。共享设置存在但无法读取时直接报错。`settings.json` 的所在目录就是状态目录，`--mock` 使用其 `mock/` 子目录。旧 YAML 的相对 `state_dir` 以配置文件所在目录为基准，仍可用 `PTZ_STATE_DIR` 覆盖。多个项目建议使用绝对路径显式指定配置，Windows 的 run.bat 会切到仓库根目录。
- `--opt 名称=值` 可重复。规则文件路径相对命令执行目录解析。提取参数会写入记录，请勿传入密钥。外部规则应由 Harness 在游戏样本上验证，特别注意单字符、符号和空白。不要把五字段译文表当作原始提取记录。
- 自动化需同时检查进程退出码和 JSON 的 `ok`，失败时也可读取结构化诊断。常见退出码为 0（成功）、1（执行或校验失败）、2（参数或前置条件错误）。参数解析器可能只向 stderr 写用法提示。持续运行的 `watch --json` 按轮输出，与单次命令分开处理。实际提取成功还返回 `extraction_id`、`stats`、`errors` 和 `warnings`。校验在去重前执行。提取器运行失败或发现重复键返回 1，缺失配置、未确认风险、空结果或不完整的记录返回 2。
- 默认提取预览只解析参数与脚本路径。实际执行需要 `--yes --accept-risk`。这两个参数仅授权本地提取。同步和回写分别预览，分别决定是否执行。真实平台使用单独的配置、状态目录和有效凭据，核对目标项目、文件范围与变更统计后再写入。
- 使用 `ptz writeback <ID> --mock --dry-run --json` 可以预览回写。模拟平台没有对应已检查译文时，写入数为零。默认门槛是已检查，疑问项始终排除。原包保持只读，交付时指定独立 `--out-dir`。
- 自动化回写请同时检查退出码和 JSON 的 `ok`。文件写入失败或译文拉取不完整时可能已生成部分文件，需检查报告中的 `failed_files`、`pulled_truncated` 和 `errors`。占位符拦截与阶段跳过分别报告。`ptz writeback --yes` 执行后会以原子替换落盘脱敏的 `last_report`（涵盖部分失败），并在 JSON 中返回 `report_saved`（落盘失败时另附 `report_save_error`，不推翻已完成的文件写入）；`--dry-run` 预览不写也不覆盖已有报告。
- 旧 WebUI 和自修改补丁管理需要 `python -m pip install -e ".[web]"`。日常 CLI 不依赖这组包。

## 直接接入外部五字段工程

已有 `02-paratranz/convert/` 时，从这里开始。保留外部脚本的游戏目录和键格式，无需生成提取记录。每个镜像文件都是非空 UTF-8 JSON 数组，允许 BOM。每条严格包含五个字段。

```json
[
  {"key":"/label","original":"Open","translation":"打开","context":"主菜单","stage":3},
  {"key":"/quit","original":"Exit","translation":"退出","context":"主菜单","stage":2}
]
```

文件从 `convert` 起的路径原样保留，例如 `a/menu.json.json` 和 `b/menu.json.json` 的 `/label` 是两条独立词条。不得跨文件合并、给 key 补前缀或再次追加扩展名。前四个字段为字符串，key 和原文不能为空，stage 为整数 -1、0、1、2、3、5 或 9。重复字段、同表重复键、大小写路径冲突或非法路径会阻止上传。请把状态目录放在镜像之外。

在已运行过 `ptz init` 的工程根目录执行。示例用独立模拟目录 `demo`。生产使用时去掉 `--mock`，每次指定相同的 `--config`，并核对 `project_id` 和 `--path`。省略 `--path` 时范围是平台根目录。

```powershell
$src = "./02-paratranz/convert"
$dst = "./02-paratranz/download"
$scope = @("--mock", "--path", "demo", "--json")
ptz import-local $src @scope --dry-run
# 确认预览成功且新建清单符合预期后执行
ptz import-local $src @scope --yes
ptz sync-local $src @scope --dry-run
# 以后更新游戏时，重新提取，再预览和执行 sync-local
ptz export-local $dst @scope --min-stage 3 --dry-run
ptz export-local $dst @scope --min-stage 3 --yes
```

| 命令 | 预览与执行语义 |
| --- | --- |
| `import-local` | 只创建缺少的文件，已有文件整表跳过。新增文件保留五字段并回读比对。 |
| `sync-local` | 新建缺少的文件，在已有文件中新增 key、更新原文与非空上下文。新增 key 可带译文和阶段。已有 key 的译文以平台为准，原文变更时保留旧译并标疑问。缺失 key 只报告，不删除，也不跨文件迁移。 |
| `export-local` | 从所选平台目录递归读取 JSON 文件，去掉目录前缀。只输出通过门槛的五字段词条，无合格译文的文件省略。新目录或空目录才可写入，避免混入上次交付内容。 |

三个命令都默认预览。预览会读取平台。每步检查退出码和 `ok`，预览核对 `totals`、`warnings`，实际同步核对 `applied`、`failed_count` 和 `failed_files`。平台不提供跨文件事务，上传成功后回读失败也会报错。失败时先查询平台现状再决定如何续跑。重复同步不会用本地草稿覆盖已有 key。需要提交译文修订时请使用专门的翻译或复核流程。

`sync-local` 的 `totals.strings_removed` 统计新版源表中缺失的键，`applied.strings_removed` 统计平台实际删除的词条。缺失的键留在平台，因此前者可以大于零，后者仍为零。

**交付边界**　`--min-stage` 可选 1、3（默认）、5、9。锁定项可交付，疑问项即使指定 1 也排除，未译、隐藏及空译文排除。该目录仅供还原，不能拿来替换完整的源表或备份。导出范围以平台目录为准，可能含上版保留的旧键。外部还原脚本仍要校验原文、控制键和占位符。JSON 工程请在提取和还原时使用同一份规则，例如为 `{name}` 配置 `"placeholder_regex": "\\{[^}]+\\}"`。已检查阶段本身不能保证变量齐全。把结果写入独立的 `03-result/`，保留 `01-original/` 原件。

## API 商源翻译与项目接力

如果由 `ptz` 调用已配置的模型，直接运行 `ptz translate`。它读取 TM、平台术语和待翻译词条，执行 QA，并在加 `--yes` 时提交合格译文。用 WebUI 保存的 `settings.json` 可复用翻译路由、备用模型、提示词、批量大小和预算，无需在执行时启动 WebUI。旧版 YAML 仍可用，按旧单模型配置运行。

```powershell
$cfg = 'C:/path/to/settings.json'
ptz project-memory --config $cfg --json
ptz translate --config $cfg --file 'chapter-01/' --limit 20 --json
```

- `project-memory` 无需请求平台或模型。它在状态目录的 `projects/<项目ID>/` 初始化 `PROJECT_MEMORY.md` 和 `NOTES.md`，并返回两份文件的路径。人工目标、规则和决策写入 `NOTES.md`，后续命令会保留。自动摘要只保留最近一次商源翻译，明细从平台、本机账本和日志查询。
- `--file` 可重复，填写平台文件全名或目录前缀。未匹配会报错。`--limit` 省略时沿用共享设置的 `per_run_limit`。默认预览仍会调用模型、产生费用并写本机记录。确认项目、范围和 `would_write` 后，再将相同命令加 `--yes`。`--mock` 只模拟 ParaTranz，模型仍走所配端点。
- `--json` 返回任务编号、计数、`terms_status`、用量和交接路径。共享设置按 `job_id` 和实际调用模型记账，可用 `ptz usage --config $cfg --json` 查明细。预算在任务开始前和翻译批次前检查，已发出的并发请求仍可能产生费用。
- 出错或中断时先看 `ok`、`error_kind`、`written` 和任务编号，再用 `ptz history --pipeline translate --config $cfg --json` 及平台词条复核。若报告 `handoff_updated=false`，或交接文件停在“运行中或已中断”，先查实际平台状态再继续。成功提交的词条仍为阶段 1，交付前需要复核。
- `ptz review` 支持与 `translate` 相同语义的 `--file` 范围过滤（可重复或逗号分隔，按文件全名或目录前缀匹配），可配合 `--task` 取交集；未匹配任何平台文件时置 `files_unmatched=1` 并以非零退出，避免退化成全项目校对。

## 外部翻译批次

如果由译者或外部 Harness 填写译文，使用 `ptz translate` 的三个子命令。它们都不调用模型。直接运行 `ptz translate` 仍走原有 TM 和模型翻译流程。把所有选项放在子命令之后。

下面的 PowerShell 示例在**全新模拟工程**里运行。先按本文开头的方式隔离状态目录并执行 `ptz init`。示例中的两个 ID 和译文只适用于模拟数据。

```powershell
$batch = "./草稿 01.json"
ptz translate export-batch --mock --file-id 101 --limit 2 --out $batch --yes --json
if ($LASTEXITCODE) { throw "导出失败" }
$draft = Get-Content -Raw -Encoding utf8 $batch | ConvertFrom-Json
if (($draft.items.id -join ',') -ne '1003,1004') { throw "请使用全新的模拟工程" }
$draft.items[0].translation = "早上好，农夫。"
$draft.items[1].translation = "这里的河水很深。"
$draft | ConvertTo-Json -Depth 20 | Set-Content -Encoding utf8 $batch
ptz translate validate-batch $batch --mock --json
if ($LASTEXITCODE) { throw "请先修正草稿" }
ptz translate apply-batch $batch --mock --dry-run --json
if ($LASTEXITCODE) { throw "请核对平台变化" }
```

预览时应看到 `ready=[1003,1004]`、`written=[]`。确认后再执行以下命令。

```powershell
ptz translate apply-batch $batch --mock --yes --json
if ($LASTEXITCODE) { throw "保留原批次并检查写入结果" }
ptz translate apply-batch $batch --mock --dry-run --json
ptz history --pipeline translate --mock --json
```

首次提交应返回 `written=[1003,1004]`，再次预览时这两条进入 `matched`。检查账本后可继续导出下一批。

### 换成自己的工程

- 每步指定同一份 `--config`，真实平台去掉 `--mock`。导出和提交预览需要读取平台词条及术语。先核对项目、文件范围、源语言与目标语言。模拟批次无法转交真实项目。
- `export-batch` 选择 stage 0 且译文为空的词条，遵守 `translate.files` 和 `min_length`，跳过本机待复核项。默认取 100 条，最多 500 条。`truncated=true` 表示还有后续词条。空列表表示当前范围没有候选。仅用 `--json` 即返回完整快照。使用 `--out <新路径> --yes` 时，完整快照写入新文件且 stdout 只返回 `output`、`batch_id`、`count` 等摘要。已有文件不会被覆盖。
- 保留完整的 `ptz.translation.v1` 对象、顺序和术语，**只填每条的 `items[].translation`**，保存为 UTF-8。批次 ID 用于发现误改，不能用来验证文件来源。`validate-batch` 用快照术语和本地 QA 配置离线检查，无需 Token。检查 `blocked` 和 `findings`，有拦截时整批退回。
- `apply-batch` 默认预览。它按最新术语重新检查，返回 `terms_changed`，并核对文件、原键、原文、上下文、译文、阶段与复核队列。预检遇到 `conflicts` 时整批不写。即使配置了 `force_overwrite`，也只给空白未译条目写入 **stage 1**。交付前仍需复核。

### 中断后如何续跑

平台写入分块执行，每块写前复核、写后回读。读写之间仍可能发生并发修改，避免多人同时提交同一组词条。遇到冲突或回读失败，已完成的块不会回滚。即使退出码非零，也要检查 JSON 中的 `written`、`unconfirmed`、`conflicts` 和 `error`。

保留原批次文件和状态目录，先用原命令去掉 `--yes` 重新预览。若平台已有相同的阶段 1 译文且本机保留了未确认记录，预览会列入 `recoverable`。确认执行后只补记 TM 和账本，结果列入 `recovered`。仍在 `ready` 的词条才会提交。遇到冲突先用 `ptz string <ID>` 核对现译，勿修改快照字段强行通过。文件进度刷新失败时检查 `warnings`，以词条本身为准。

## 已译词条受控修订批次

`ptz translate apply-batch` 始终只向空白未译条目写入阶段 1。需要批量修订已有译文时，使用独立的 `ptz revise` 命令组与 `ptz.revision.v1` 格式：

```powershell
$rev = "./修订 01.json"
ptz revise scan-terms --term "farm" --term-source platform --out-batch $rev --dry-run --mock --json
ptz revise scan-terms --term "farm" --term-source platform --out-batch $rev --yes --mock --json
ptz revise export-batch --id 1002 --out "./修订 02.json" --yes --mock --json
# 仅编辑每条的 new_translation、target_stage（可选）和 reason（可选），保留基线与 batch_id
ptz revise validate-batch $rev --mock --json
ptz revise apply-batch $rev --mock --dry-run --json
ptz revise apply-batch $rev --mock --yes --json
ptz revise audit --limit 20 --mock --json
```

- `scan-terms` 用于术语/修订协同：只读扫描存量已译词条（默认阶段 `1/2/3` 非空译文，`5` 需 `--allow-reviewed`，排除 `0/-1/9`），复用完整术语表消解人名冲突与 QA 检查规则（当前 QA 不使用平台 `caseSensitive` 开关），本地按 `--term`（词面或变体）与 `--names-only` 筛选并透出脱敏术语 `note`。`--term-source` 支持 `platform`（默认严格拉取，不改写本地缓存）或 `cache`；完整并发扫描完成后，配合 `--out-batch <新路径> --yes` 导出标准 `ptz.revision.v1` 草稿（`new_translation` 与 `target_stage` 保持基线值，仅预填 `reason`，严禁自动替换写平台；`scan_complete` 与导出 `truncated` 独立报告，分页失败不导出，拒绝覆盖已有文件与符号链接/目录联接）。

- `export-batch` 支持 `--id`（可重复）、`--input <queries.json>` 或 `--file-id`/`--stage`/`-q` 精确选条，仅导出已有非空译文且阶段为 `1/2/3/5` 的词条（排除未译 `0`、隐藏 `-1` 与锁定 `9`；已审核 `5` 默认排除，需显式 `--allow-reviewed`）。每条锁定基线（`id`/`file_id`/`file_name`/`key`/`original`/`context`/`base_translation`/`base_stage`）与防误改 `batch_id`。
- `validate-batch` 离线检查格式、`batch_id`、目标阶段（默认不高于 `base_stage`，升阶需 `--allow-stage-upgrade`）、空译文与无改动项，并以导出术语快照执行完整 QA。
- `apply-batch` 默认预览，加 `--yes` 才提交。写前逐条实时回读核对身份、原文、当前译文、当前阶段与待复核队列状态，任一冲突整批拒写；分块提交使用 `idempotent=False` 并逐条写后回读确认，断线中断后保留原批次重跑可按 `revision_batch:<batch_id>` 检查点恢复。平台未提供原子条件更新，写前回读与写入之间仍存在并发修改窗口；若后续分块发现冲突，已确认写入的块不会回滚。
- 每次确认写入会记录本机账本、更新 TM 并落盘脱敏审计日志 `<state_dir>/revisions/<batch_id>.jsonl`（不含原文、译文与理由明文，拒绝符号链接/目录联接/硬链接）；`ptz revise audit` 按时间倒序只读查看。

## 只读复核

以下命令均不调用模型、不改平台阶段。只读查询使用与写入命令相同的配置和状态目录。真实平台查询需 Token。本机账本、TM、复核队列和用量可离线读取，无须 Token。

```powershell
ptz files -q Map --mock --json
ptz strings --file-id 101 --stage 1 -q coins --mock --json
ptz strings --key m2 --original 'You got \V[2] coins.' --mock --json
ptz strings --local-only --local-hours 24 --mock --json
ptz lookup-strings --key m1 --key m2 --mock --json
ptz string 1001 --mock --json
ptz terms -q farm --mock --json
ptz tm lookup "Open" --mock --json
ptz blocked list --status pending --mock --json
ptz qa 1001 --translation '你获得了\V[2]金币。' --mock --json
ptz history --string-id 1001 --mock --json
ptz usage --days 7 --mock --json
```

- 列表用 `--limit`、`--offset` 分页。若 `truncated=true`，还有匹配项。查询失败、未查完或匹配多条时，先通过文件 ID、原 key 与原文核对身份。单条详情分别返回平台 `history` 和本机 `local_history`，平台历史可能缺少批量写入。
- `strings --local-only` 按本机账本筛出本机上传过的词条，可配合 `--local-hours`（1–8760）限定最近时间窗，无数据库时不初始化空库。需要一次性核对多条已知键或词条 ID 时，用 `ptz lookup-strings`（支持 `--input <queries.json>` 及重复 `--id`/`--key`/`--original`），返回每条查询的 `matched`、`ambiguous` 或 `not_found`，以及 `scanned`、`pages`、`workers`、`strategy` 与 `elapsed_ms`。
- `lookup-strings` 支持 `--workers`（1–8，默认 6，受平台 420 次/分钟限流约束；`--workers 1` 强制串行）与 `--scan-mode auto|full`：在无 `file_id`、全部查询均提供精确 `key` 或精确 `original` 且项目页数远超查询数时，`auto` 模式先在同阶段范围内探测服务端过滤，确认有效后并发窄化并本地精确复核（纯片段 `original_contains` 或服务端忽略过滤参数时自动退回单次全量并发分页）；`--scan-mode full` 显式执行全量严格并发分页。
- `strings`、`lookup-strings` 和 `terms` 会校验已读页的页码、重复 ID 与跨页声明总数。预览通过仅表示写入前检查通过。平台明确以 HTTP 401 或 403 拒绝批次写入时，`apply-batch` 返回 `http_status`，请检查账号权限与项目的 API 写入设置。
- `qa` 不传候选译文时检查当前译文。`ok` 表示查询是否完成，`passed` 才是检查结论。术语来自当前项目本机缓存，可检查 `cached_terms`。查询 `terms` 不写缓存，需要刷新时使用下节的 `sync-terms`。
- 缺少数据库时返回 `database_exists=false`，不初始化数据库。`usage` 汇总当前状态目录中已记录的调用，跨项目统计，`days` 控制每日序列，`total` 为累计值。历史共享记录的项目编号可能是 0。模拟平台项目编号为 6896，请隔离模拟和真实状态。

## 处理待复核队列

```powershell
ptz blocked list --status pending --mock --json
ptz blocked edit 1 --translation "早上好，农夫。" --mock --yes --json
ptz blocked approve 1 --mock --dry-run --json
ptz blocked approve 1 --mock --yes --json
ptz blocked discard 2 --mock --yes --json
ptz blocked review --mock --dry-run --json
```

- `edit`、`approve`、`discard` 与 `review` 均默认预览，显式加 `--yes` 才执行。`review` 会调用已配置的模型（预览也可能产生模型费用）。
- `approve` 与 `review --yes` 在写入平台前均会逐条回读核对项目编号、文件归属、原键、原文与平台仍为空白未译状态（`stage=0` 且译文为空），并在发出写入前二次核对本地待复核快照；写后逐条回读确认并以条件快照原子更新本地队列、TM 与账本（并发修改/丢弃时保留本地变更并报告冲突，不以批量写接口计数推定成功）。`--force` 仅跳过 QA，不跳过身份、原文与冲突校验。平台未提供原子条件更新，写前回读与写入之间仍存在并发修改窗口。

## 本地运维与无头设置

```powershell
ptz settings init --project-id 6896 --json
ptz settings show --config ./.ptz-state/settings.json --json
ptz settings validate --config ./.ptz-state/settings.json --json
ptz doctor --config ./.ptz-state/settings.json --mock --json
ptz extraction-show <提取记录ID> --json
ptz extractions-clean --failed-only --dry-run --json
ptz writeback-clean --orphans --scope all --dry-run --json
```

- `settings init` 生成不含明文凭据的共享 `settings.json`（已有文件需 `--force` 才替换并备份）；`settings show` 全字段脱敏输出；`settings validate` 严格校验未知键、字段类型、HTTP(S) `base_url` 与运行配置转换，并列出五个核心槽位的路由状态。
- `ptz doctor` 的 `checks[]` 为每项标注 `blocking` 布尔值：可选的平台任务分派开关 `task_feature` 标记为 `blocking=false`（普通表格显示 `WARN`），未开启时不影响顶层 `ok` 与无头主流程预检；阻断项或任一路由槽位不可用时仍退出 1。
- `extractions-clean` 与 `writeback-clean` 默认只预览待删列表与预计释放字节数，加 `--yes` 才删除磁盘记录；两条命令均按实际目录名核对记录并拒绝跟随符号链接或 Windows 目录联接。

## 刷新本地术语缓存

```powershell
$configPath = "./config/agent.yaml"
ptz sync-terms --config $configPath --dry-run --json
ptz sync-terms --config $configPath --json
```

两条命令均只读取平台术语，无需模型配置。预览不会创建本地数据库，返回拉取条数 `count` 和预计过期条数 `would_retire`。默认执行模式刷新本地 `agent.db`，也可加 `--yes` 明示执行，返回实际标为过期的条数 `retired`。遇到平台拒绝访问或拉取失败时，保留已有缓存。收到空术语表且本地已有平台术语时，保留原有条目并返回 `note: empty_platform`。

## 回归测试

在干净虚拟环境中执行 `python -m pip install . pytest`，再运行以下命令。CI 在 Linux 和 Windows 上分别使用 Python 3.11 和 3.13 验证基础安装。

```powershell
python -c "import importlib.util as u; assert not any(u.find_spec(k) for k in ('fastapi', 'starlette', 'uvicorn'))"
python -m pytest tests/test_headless_cli.py tests/test_harness.py tests/test_provider_cli.py tests/test_term_sync.py tests/test_cli_json_contract.py tests/test_string_query.py tests/test_blocked_ops.py tests/test_cli_ops.py tests/test_cli_settings.py tests/test_revision_batch.py tests/test_v062_cli_contracts.py tests/test_term_audit.py tests/test_agent_skill_docs.py
```

测试在临时目录中运行内置提取器，使用模拟平台准备疑问与已检查译文，再回写到独立副本。商源测试模拟 HTTP 响应和用量，不请求真实模型。完整开发测试使用 `.[dev]`。
