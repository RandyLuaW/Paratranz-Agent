# Contributing to Paratranz Agent / 参与贡献

欢迎提交 Issue、缺陷修复、文档完善或新的内置提取器！在动手改代码前，请花两分钟了解本项目的架构约束与验收标准。

---

## 1. 四条产品红线（不可违反）

1. **不做「看起来在跑其实没翻」的降级**：未配置模型 Key 或模型不可用时直接报错，不引入 MockLLM 伪造产出。
2. **凭据仅存本机并统一脱敏**：ParaTranz Token 与模型 API Key 仅落盘在本地 `.ptz-state/settings.json`；日志、任务错误、SSE 事件流与 HTTP 异常响应统一走脱敏器。
3. **危险能力闸门落在工具层**：执行本机代码（提取器）或原地覆盖游戏文件必须有显式 `accept_risk` 确认，且校验位于 `server/tools.py` 工具层，确保路由、`/api/jobs` 与 `/api/agent` 三个入口均无法绕过。
4. **一个能力唯一实现，拒绝假成功**：界面或报表中的每个状态与数字必须严格等于平台或本地事实；列表接口形状异常、拉取失败必须显性报错，禁止静默返回空数组。

---

## 2. 开发环境准备

要求 Python 3.11+（CI 覆盖 Ubuntu 与 Windows 下的 Python 3.11 / 3.13）。

```bash
git clone https://github.com/RandyLuaW/Paratranz-Agent.git
cd paratranz-agent
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux / macOS:
source .venv/bin/activate

pip install -e ".[dev]"
```

前端位于 `src/paratranz_agent/server/webui/`，采用零构建原生 HTML/CSS/JS，修改后直接刷新浏览器即可生效，无需 Node 构建链。

---

## 3. 提交前必须通过的验证四件套（与 CI 同源）

请确保停掉本机占用的 `ptz` 进程且未设置 `PTZ_API_TOKEN` 环境变量，然后执行：

```bash
python -m ruff check --select F,E9,B,S102,S301,S307,S506,S608,ASYNC src tests smoke.py web_smoke.py tools
python -m pytest tests -o addopts="" -q
python smoke.py
python web_smoke.py
```

- 新增或修复缺陷时，请同步在 `tests/` 补充离线回归测试（基于内置 `FakeParaTranz`，不依赖真实网络），并在测试 docstring 中写明原缺陷的触发方式。
- 若新增 WebUI 可见中文文案，请同步在 `src/paratranz_agent/server/webui/i18n.en.js` 补齐英文词条，并避免把一句话拆进多个内联标签导致英文翻译粘连。

---

## 4. 目录速览

| 路径 | 职责 |
| --- | --- |
| `src/paratranz_agent/client.py` | ParaTranz OpenAPI 客户端、令牌桶限流、幂等重试与统一分页解包 |
| `src/paratranz_agent/store.py` | SQLite 本地状态（TM / 术语 / 账本 / 待复核队列）与顺序 schema 迁移 |
| `src/paratranz_agent/qa.py` | 确定性校对与占位符门禁 |
| `src/paratranz_agent/pipelines/` | 分派、翻译、校对、拦截复核、术语、规范六条流水线 |
| `src/paratranz_agent/writeback/` | 定位符解析、不重序列化手术写回（JSON Pointer / 行号）与安全护栏 |
| `src/paratranz_agent/server/` | FastAPI 服务、多 Worker 分域任务调度、提取器运行、WebUI 与统一脱敏 |
| `tests/` | 离线单元与端到端测试；`smoke.py` 与 `web_smoke.py` 为全链路冒烟 |

---

## 5. 许可说明

提交给本仓库的贡献将依照仓库根目录的 [`LICENSE`](LICENSE)（含第 9 条专利授权与第 2(f) 条网络服务修改版源码披露条款）发布。如需商业或替代授权，请新建 Issue 联系作者。
