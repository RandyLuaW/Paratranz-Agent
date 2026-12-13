"""配置类：项目/凭据设置、提示词、预算。"""

from __future__ import annotations

from typing import Literal

from fastapi import FastAPI, HTTPException
from pydantic import Field, create_model

from ...client import ParaTranzError
from ...pipelines.blocked_review import BLOCKED_REVIEW_SYSTEM
from ...pipelines.glossary import PROPOSE_SYSTEM
from ...pipelines.review import REVIEW_SYSTEM
from ...pipelines.styleguide import STYLE_SYSTEM
from ...pipelines.translate import SYSTEM_PROMPT as TRANSLATE_SYSTEM
from ..deps import Deps
from ..extractor_agent import SYSTEM_PROMPT as EXTRACTOR_SYSTEM
from ..hub import HUB_SUBAGENT_SYSTEM, HUB_SYSTEM_PROMPT
from ..params import as_int
from ..settings import PROMPT_TASKS, RuntimeSettings, TASK_LABELS, TASK_LABELS_EN

# 这几个字段各有专用端点（providers/routing/prompts/budget/pricing），
# 不走「打补丁」这条路，所以补丁模型里排除它们。
_PATCH_EXCLUDE = {"providers", "routing", "prompts", "budget", "pricing_overrides"}

# 值域约束**只加在补丁模型上**，不加在 `RuntimeSettings` 上：
# 落盘校验会对老配置做一次体检，用户库里存过一个越界值（比如早期版本写进去的
# `writeback_min_stage=99`）就会连「打开设置页」都失败。补丁是「正在写入的新值」，
# 才是该拦的地方。
_PATCH_CONSTRAINTS: dict[str, tuple] = {
    # 项目编号：0 = 未配置
    "project_id": (int | None, Field(default=None, ge=0)),
    # 平台限流按用户算，超过 480 必被平台拒；留点余量给别处并发
    "rate_limit_per_min": (int | None, Field(default=None, ge=1, le=480)),
    "batch_size": (int | None, Field(default=None, ge=1, le=200)),
    "batch_max_chars": (int | None, Field(default=None, ge=0, le=200000)),
    "tm_max_chars": (int | None, Field(default=None, ge=0, le=50000)),
    "blocked_mode": (Literal["queue", "dispute"] | None, None),
    "max_strings_per_task": (int | None, Field(default=None, ge=1)),
    "per_run_limit": (int | None, Field(default=None, ge=1)),
    "llm_concurrency": (int | None, Field(default=None, ge=1, le=64)),
    "llm_max_retries": (int | None, Field(default=None, ge=0, le=10)),
    "llm_max_tokens": (int | None, Field(default=None, ge=0)),
    "llm_timeout": (float | None, Field(default=None, gt=0)),
    "llm_temperature": (float | None, Field(default=None, ge=0, le=2)),
    # 回写门槛只有 1/3/5 三个合法值（与回写路由、报告文案共用同一套语义）
    "writeback_min_stage": (Literal[1, 3, 5] | None, None),
    # 校对打回的严重度档位（qa.Severity 的三个名字）
    "review_block_on": (Literal["error", "warn", "info"] | None, None),
    "review_pass_stage": (Literal[3, 5] | None, None),
    "writeback_mode": (Literal["mirror", "patch"] | None, None),
    "writeback_placeholder_mode": (Literal["safe", "strict", "off"] | None, None),
    "hub_permission_mode": (Literal["strict", "balanced", "autonomous"] | None, None),
    # 0 = 不限步数（由重复死循环熔断器兜底），或 2~300
    "hub_max_steps": (int | None, Field(default=None, ge=0, le=300)),
    "hub_self_patch_enabled": (bool | None, None),
}

# `PUT /api/settings` 的补丁模型：字段表由 `RuntimeSettings` **自动派生**。
# 手抄一份的代价已经付过 —— 新增 `writeback_*` 三项时忘了同步，
# pydantic 把未知字段静默丢掉：PUT 返回 200，配置却没落盘，界面从此对不上。
# 派生之后新增字段自动进补丁，这类漂移不可能再发生。
# 语义：全部字段可选，只应用非 None 的那些（留空 = 不改）。
SettingsPatch = create_model(
    "SettingsPatch",
    **{
        name: _PATCH_CONSTRAINTS.get(name, (f.annotation | None, None))
        for name, f in RuntimeSettings.model_fields.items()
        if name not in _PATCH_EXCLUDE
    },
)


DEFAULT_PROMPTS = {
    "translate": TRANSLATE_SYSTEM,
    "review": REVIEW_SYSTEM,
    "blocked_review": BLOCKED_REVIEW_SYSTEM,
    "glossary": PROPOSE_SYSTEM,
    "styleguide": STYLE_SYSTEM,
    "agent": HUB_SYSTEM_PROMPT,
    "agent_sub": HUB_SUBAGENT_SYSTEM,
    "extractor": EXTRACTOR_SYSTEM,
}


def register(app: FastAPI, d: Deps) -> None:
    """把本组路由挂到 app 上。"""
    ctx, store, bus = (
        d.ctx,
        d.store,
        d.bus,
    )

    @app.get("/api/settings")
    def get_settings() -> dict:
        return {"settings": store.load().masked()}

    @app.put("/api/settings")
    def put_settings(patch: SettingsPatch) -> dict:
        data = {k: v for k, v in patch.model_dump().items() if v is not None}
        if data.get("hub_max_steps") == 1:
            raise HTTPException(400, "hub_max_steps 需为 0（不限步数）或 2~300")
        saved = store.save(data)
        bus.publish({"type": "settings", "settings": saved.masked()})
        return {"ok": True, "settings": saved.masked()}

    @app.post("/api/settings/test")
    def test_settings(body: dict | None = None) -> dict:
        """测试连接：**用界面上正在填的值**测，不回读已保存的那份。

        以前这个端点不接收参数，只测 `settings.json` 里的配置：改了项目编号/
        Token 却不点「保存」就直接测，测的还是上一次的值 —— 用户看到「编号明明
        是对的却报 404」，无从对账。这一点加上「错误里没有真实 URL 和项目编号」
        就是第一个用户反馈的那个 404 的全部成因。

        失败时返回 `ok=false` + `hints`（结构化排查结论），不再只丢一坨 500/400：
        平台对「项目不存在 / 私有项目未加入 / Token 无效」**回的是同一个 404**，
        不给上下文等于什么都没说。检测失败不是服务端故障，所以状态码仍是 200。
        """
        s = store.load()
        body = body or {}
        project_id = as_int(body.get("project_id"), name="project_id", default=s.project_id)
        base_url = (str(body.get("base_url") or "").strip() or s.base_url or "").rstrip("/")
        # Token 只在界面上新填了才用新的；留空表示「沿用已保存的」
        token = str(body.get("token") or "").strip() or s.token
        if not token:
            raise HTTPException(400, "未配置 Token")
        if not project_id:
            raise HTTPException(400, "未配置项目编号")

        same = (
            project_id == s.project_id
            and base_url == (s.base_url or "").rstrip("/")
            and token == s.token
        )
        client = ctx.client if same else ctx.client_for(
            token=token,
            project_id=project_id,
            base_url=base_url,
            rate_limit_per_min=s.rate_limit_per_min,
        )
        try:
            info = client.get_project()
            members = 0
            try:
                members = len(client.list_members())
            except ParaTranzError:
                pass
        except ParaTranzError as exc:
            hints = client.diagnose_project_access() if exc.status == 404 else []
            return {
                "ok": False,
                "error": str(exc),
                "url": exc.url or "",
                "project_id": project_id,
                "hints": hints,
            }
        finally:
            if not same:
                client.close()
        return {
            "ok": True,
            "project": {
                "id": info.id,
                "name": info.name,
                "source": info.source,
                "dest": info.dest,
                "members": members,
                "task_enabled": bool(info.extra.get("task")),
                "api_edit_disabled": bool(info.extra.get("disableApiEdit")),
                "review_mode": info.review_mode,
            },
            "warnings": _warnings(info),
        }

    @app.get("/api/prompts")
    def get_prompts() -> dict:
        s = store.load()
        return {
            "prompts": s.prompts.model_dump(),
            "defaults": DEFAULT_PROMPTS,
            "tasks": [
                {"id": t, "label": TASK_LABELS[t], "label_en": TASK_LABELS_EN.get(t, "")}
                for t in PROMPT_TASKS
            ],
            "prefix_effective": bool((s.prompts.prefix or "").strip()),
        }

    @app.put("/api/prompts")
    def put_prompts(body: dict) -> dict:
        cur = store.load().prompts.model_dump()
        for k in ("prefix", *PROMPT_TASKS):
            if k in (body or {}) and isinstance(body[k], str):
                cur[k] = body[k]
        store.save({"prompts": cur})
        ctx.logs.add("更新提示词配置", source="prompt")
        return {"ok": True, **get_prompts()}

    @app.post("/api/prompts/reset")
    def reset_prompts(body: dict) -> dict:
        """恢复默认：task 为空表示全部恢复（含 prefix）。"""
        task = (body or {}).get("task", "")
        cur = store.load().prompts.model_dump()
        if task in PROMPT_TASKS:
            cur[task] = ""
        else:
            cur = {"prefix": "", **{t: "" for t in PROMPT_TASKS}}
        store.save({"prompts": cur})
        ctx.logs.add(f"恢复默认提示词：{task or '全部'}", source="prompt")
        return {"ok": True, **get_prompts()}

    @app.get("/api/budget")
    def get_budget() -> dict:
        return {"budget": ctx.budget_cfg.as_dict()}

    @app.put("/api/budget")
    def put_budget(body: dict) -> dict:
        # 预算配置要过类型校验：以前直接把任意 body 存进 settings，
        # `{"per_job": "5"}` 这种字符串会让所有写操作任务在预算护栏里 TypeError 失败，
        # 等于「护栏自己把功能打挂了」。
        #
        # 注意形状：GET 返回的就是**嵌套**的 `{per_job: {...rule}, daily: {...}}`，
        # 所以「前端把 GET 结果改一改再 PUT 回来」必须合法——一层 dict 允许，
        # 只拦「dict 里还套 dict/list」以及顶层非标量。
        from ..usage import BudgetConfig

        body = body or {}
        bad: list[str] = []
        for k, v in body.items():
            if isinstance(v, dict):
                bad += [f"{k}.{kk}" for kk, vv in v.items() if isinstance(vv, (dict, list))]
            elif not isinstance(v, (int, float, str, bool, type(None))):
                bad.append(k)
        if bad:
            raise HTTPException(400, f"预算字段类型不合法：{bad}")
        try:
            normalized = BudgetConfig.from_dict(body).as_dict()
        except (TypeError, ValueError) as exc:
            raise HTTPException(400, f"预算配置不合法：{exc}") from exc
        store.save({"budget": normalized})
        return {"ok": True, "budget": ctx.budget_cfg.as_dict()}

    def _warnings(info) -> list[str]:
        out: list[str] = []
        if not info.extra.get("task"):
            out.append("项目未开启「任务」功能，自动分派会失败（可在项目设置里启用）")
        if info.extra.get("disableApiEdit"):
            out.append("项目禁止非管理员通过 API 写入，翻译/校对会 403")
        if info.review_mode == 0:
            out.append("项目设置为「无须校对」，review 写入 stage=3 可能无意义")
        return out
