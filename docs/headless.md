# 用 ptz 在本地完成提取与同步预览

外部 Harness 负责分析样本和维护项目规则。CLI 读取原始游戏目录，生成可复用的提取记录，给后续校验、平台同步和回写使用。命令直接运行，无需启动后台服务。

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
ptz validate-extraction $id --json
if ($LASTEXITCODE -ne 0) { throw "校验失败" }
ptz sync-extraction $id --mock --path demo --dry-run --json
```

预期提取一条 `data/menu.json::/label`，控制值 `go` 不进入原文。模拟预览的 `totals.files_create` 和 `totals.strings_added` 均为 1。重跑后续操作时，传入同一个 `extraction_id`。同步的 `--path demo` 把范围限制在模拟平台的独立目录。

## Harness 调用约定

- 配置默认从当前目录的 `config/agent.yaml` 读取。多个项目建议每次显式传同一份 `--config`。相对 `state_dir` 以配置文件所在目录为基准，环境变量 `PTZ_STATE_DIR` 优先。CLI 不自动复用 WebUI 的 settings.json。Windows 的 run.bat 会切到仓库根目录，跨目录调用时请用绝对路径。
- `--opt 名称=值` 可重复。规则文件路径相对命令执行目录解析。提取参数会写入记录，请勿传入密钥。外部规则应由 Harness 在游戏样本上验证，特别注意单字符、符号和空白。不要把五字段译文表当作原始提取记录。
- 使用退出码判断成功后再解析 stdout。新命令的 JSON 输出包含 `ok`，实际提取成功还返回 `extraction_id`、`stats`、`errors` 和 `warnings`。校验在去重前执行。提取器运行失败或校验发现重复键返回 1，缺失配置、未确认风险、空结果或不完整的记录返回 2。命令行语法错误由参数解析器写入 stderr。
- 默认提取预览只解析参数与脚本路径。实际执行需要 `--yes --accept-risk`。这两个参数仅授权本地提取。同步和回写分别预览，分别决定是否执行。真实平台使用单独的配置、状态目录和有效凭据，核对目标项目、文件范围与变更统计后再写入。
- 使用 `ptz writeback <ID> --mock --dry-run --json` 可以预览回写。模拟平台没有对应已检查译文时，写入数为零。默认门槛是已检查，疑问项始终排除。原包保持只读，交付时指定独立 `--out-dir`。
- 旧 WebUI 和自修改补丁管理需要 `python -m pip install -e ".[web]"`。日常 CLI 不依赖这组包。

## 回归测试

`python -m pip install . pytest` 后运行 `python -m pytest tests/test_headless_cli.py`。测试在临时目录中运行内置提取器，写入模拟平台，构造疑问与已检查译文，再回写到独立副本。完整开发测试使用 `.[dev]`。
