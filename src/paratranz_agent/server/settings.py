"""运行期配置：WebUI 里填的东西，存 JSON，热生效。

模型是**三层结构**（提供商源 → 模型 → 任务路由）：

    Provider（源：base_url + key + 超时/代理/请求头）
      └── Model（模型：id + 能力 + 参数覆盖 + 上下文窗口 + 启用开关）

一个源可以聚合多个模型（中转站、聚合网关都这样），
任务路由指向 `provider_id::model_id`，而不是只指到源。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..config import AgentConfig

log = logging.getLogger("ptz.settings")

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"

MODEL_TASKS: tuple[str, ...] = (
    "agent", "agent_sub", "translate", "review", "blocked_review", "glossary", "styleguide", "extractor",
)
# 环节 id → 界面文案。「模型页的任务路由」与「提示词页的环节名」是同一批环节，
# 所以只存这一份表；英文界面用下面的 `_EN`，缺项回落中文。
TASK_LABELS = {
    "agent": "Agent 中台",
    "agent_sub": "子 Agent",
    "translate": "翻译",
    "review": "校对",
    "blocked_review": "拦截复核",
    "glossary": "术语抽取",
    "styleguide": "规范生成",
    "extractor": "提取脚本生成",
}
TASK_LABELS_EN = {
    "agent": "Agent Hub",
    "agent_sub": "Sub-Agent",
    "translate": "Translation",
    "review": "Review",
    "blocked_review": "Blocked review",
    "glossary": "Glossary extraction",
    "styleguide": "Style guide",
    "extractor": "Extractor script generation",
}

CAPABILITIES = ("text", "image", "audio", "tool")
CAP_LABELS = {"text": "文本", "image": "图像", "audio": "音频", "tool": "工具使用"}
CAP_LABELS_EN = {"text": "Text", "image": "Image", "audio": "Audio", "tool": "Tool use"}

# 思考档位（OpenAI 兼容 reasoning_effort，统一单一事实来源，供模型路由与 Agent 中台共用）
REASONING_EFFORTS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh")
REASONING_EFFORT_LABELS: dict[str, str] = {
    "": "模型默认",
    "none": "关闭思考 (none)",
    "minimal": "极低 (minimal)",
    "low": "低 (low)",
    "medium": "中 (medium)",
    "high": "高 (high)",
    "xhigh": "极高 (xhigh)",
}
REASONING_EFFORT_LABELS_EN: dict[str, str] = {
    "": "Model default",
    "none": "Off (none)",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra high (xhigh)",
}


def normalize_reasoning_effort(raw: Any, *, allow_empty: bool = True) -> str:
    """校验并规范化思考档位值；非法值直接抛 ValueError（拒绝静默吞掉拼错的配置）。"""
    if raw is None:
        return "" if allow_empty else _raise_bad_effort(raw)
    if not isinstance(raw, str):
        raise ValueError(f"思考档位必须是字符串，可选：{', '.join(REASONING_EFFORTS)} 或留空")
    val = raw.strip().lower()
    if val in ("", "default", "auto"):
        if allow_empty:
            return ""
        raise ValueError(f"思考档位不能为空，可选：{', '.join(REASONING_EFFORTS)}")
    if val == "off":
        return "none"
    if val not in REASONING_EFFORTS:
        raise ValueError(f"不支持的思考档位：{raw!r}，可选：{', '.join(REASONING_EFFORTS)} 或留空")
    return val


def _raise_bad_effort(raw: Any) -> str:
    raise ValueError(f"不支持的思考档位：{raw!r}，可选：{', '.join(REASONING_EFFORTS)}")

SEP = "::"  # provider::model 的分隔符


def join_ref(pid: str, mid: str) -> str:
    return f"{pid}{SEP}{mid}" if pid and mid else ""


def split_ref(ref: str) -> tuple[str, str]:
    if not ref:
        return "", ""
    if SEP in ref:
        pid, mid = ref.split(SEP, 1)
        return pid, mid
    return ref, ""


class ModelCfg(BaseModel):
    """一个具体模型。参数留空表示继承 provider 的默认值。"""

    id: str
    name: str = ""
    enabled: bool = True
    capabilities: list[str] = Field(default_factory=lambda: ["text"])
    context_window: int = 0          # 0 = 未知
    temperature: float | None = None
    max_tokens: int | None = None
    extra_params: dict[str, Any] = Field(default_factory=dict)  # 附加请求体参数
    note: str = ""

    @property
    def label(self) -> str:
        return self.name or self.id

    def as_dict(self) -> dict[str, Any]:
        return self.model_dump()


class ProviderCfg(BaseModel):
    """一个模型源。下面挂 models 列表。"""

    id: str
    name: str = ""
    base_url: str = DEFAULT_BASE_URL
    api_key: str = ""
    timeout: float = 120.0
    max_retries: int = 3
    concurrency: int = 4
    proxy: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True
    note: str = ""
    models: list[ModelCfg] = Field(default_factory=list)
    # 兼容旧配置：单模型字段。迁移后置空，不再由界面写入。
    model: str = ""

    def model_by_id(self, mid: str) -> ModelCfg | None:
        for m in self.models:
            if m.id == mid:
                return m
        return None

    @property
    def usable_models(self) -> list[ModelCfg]:
        return [m for m in self.models if m.enabled]

    def masked(self) -> dict[str, Any]:
        from .redact import mask_tail

        d = self.model_dump(exclude={"api_key", "models"})
        d["masked_key"] = mask_tail(self.api_key)
        d["has_key"] = bool(self.api_key)
        # 自定义请求头里经常直接放鉴权（`Authorization: Bearer xxx`），
        # 原样回显等于把凭据吐给前端与日志；只回键名 + 掩码值。
        d["headers"] = {k: mask_tail(str(v)) if v else "" for k, v in (self.headers or {}).items()}
        d["models"] = [m.as_dict() for m in self.models]
        return d


class RoutingCfg(BaseModel):
    """任务 → `provider::model` 及思考档位（reasoning_effort）的映射。"""

    default: str = ""
    fallback: list[str] = Field(default_factory=list)
    by_tool: dict[str, str] = Field(default_factory=dict)
    default_effort: str = ""
    effort_by_tool: dict[str, str] = Field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "default": self.default,
            "fallback": list(self.fallback),
            "by_tool": dict(self.by_tool),
            "default_effort": self.default_effort,
            "effort_by_tool": dict(self.effort_by_tool),
        }


class PromptCfg(BaseModel):
    """提示词配置。

    - `prefix` 是**总前置提示词**，注入所有环节的 system prompt 最前面；
    - 各环节留空表示使用 pipeline 里的内置默认值（可随时恢复）。
    """

    prefix: str = ""
    translate: str = ""
    review: str = ""
    blocked_review: str = ""
    glossary: str = ""
    styleguide: str = ""
    agent: str = ""
    agent_sub: str = ""
    extractor: str = ""


PROMPT_TASKS: tuple[str, ...] = (
    "translate", "review", "blocked_review", "glossary", "styleguide", "agent", "agent_sub", "extractor"
)
# 提示词环节清单。展示用文案统一走 `TASK_LABELS`（与「模型 → 任务路由」
# 是同一批环节，各存一份表必然漂移，所以只留一份）。

class RuntimeSettings(BaseModel):
    # ---- 平台 ----
    project_id: int = 0
    token: str = ""
    base_url: str = "https://paratranz.cn/api"
    rate_limit_per_min: int = 420

    # ---- 模型：源 + 模型 + 路由 ----
    providers: list[ProviderCfg] = Field(default_factory=list)
    routing: RoutingCfg = Field(default_factory=RoutingCfg)

    # ---- 提示词 ----
    prompts: PromptCfg = Field(default_factory=PromptCfg)

    # ---- 旧字段（仅用于迁移，界面不再写） ----
    llm_base_url: str = DEFAULT_BASE_URL
    llm_model: str = DEFAULT_MODEL
    llm_key: str = ""
    llm_concurrency: int = 4
    llm_temperature: float = 0.2
    llm_max_tokens: int = 0
    llm_timeout: float = 120.0
    llm_max_retries: int = 3
    # 这里曾有 `llm_fallback_models`（单模型时代的「备用模型名列表」）：只被
    # `GET /api/models` 回显，运行时没有任何消费点 —— 界面上写着能配、实际
    # 永不生效。现在真正的回退链是 `routing.fallback`（由 `FallbackLLM` 执行），
    # 所以字段与 property 一并删掉；老 settings.json 里的残留键在 `load()` 里剔除。
    # 这里曾经还有 llm_context_max_turns / llm_keep_recent_ratio / agent_max_steps /
    # agent_tool_timeout：四个「界面能存、代码从不读」的死配置（只被 GET /api/models
    # 回显）。死配置比没配置更坑 —— 用户以为调了参。要恢复上下文裁剪/步数上限，
    # 先把消费点写出来再往这里加字段。
    # 注意：没有 system_prompt_prefix。曾经有过一个同名字段，但它既不进
    # `prompt_for()` 也不进 `to_agent_config()`，界面填了完全没效果 ——
    # 全局前置提示词的唯一入口是 `prompts.prefix`。死配置比没配置更坑，
    # 所以直接删掉而不是留着"兼容"。

    # ---- 成本 ----
    budget: dict[str, Any] = Field(default_factory=dict)
    pricing_overrides: dict[str, Any] = Field(default_factory=dict)

    # ---- 翻译 / 校对 ----
    style: str = "简体中文，口语自然，保留角色语气与口癖；专有名词严格遵循术语表"
    batch_size: int = 40
    batch_max_chars: int = 6000
    tm_max_chars: int = 3000
    blocked_mode: str = "queue"
    review_pass_stage: int = 3
    review_block_on: str = "error"

    # ---- 任务 ----
    max_strings_per_task: int = 800
    task_prefix: str = "[自动分派]"

    # ---- 回写（提取的反向链路）----
    # 输出目录留空 = 用 `<游戏目录>_cn`；填了就固定往这里产出汉化版。
    writeback_out_dir: str = ""
    # mirror = 目标目录是一份完整可跑的游戏（不影响的文件直接复制）
    # patch  = 只放被改动的文件（体积最小，适合先比对）
    writeback_mode: str = "mirror"
    # 只回写达到该 stage 的译文：1 已翻译 / 3 已检查 / 5 已审核
    writeback_min_stage: int = 3
    # 回写占位符校验默认模式：safe（与待复核安全护栏对齐）/ strict（严格一致）/ off（关闭）
    writeback_placeholder_mode: str = "safe"

    # ---- 行为 ----
    dry_run: bool = True
    per_run_limit: int = 200

    # ---- Agent 中台 ----
    # strict（谨慎：L1/L2/L3 均需审批）| balanced（标准：L0/L1 自动，L2/L3 审批）
    # | autonomous（自主：L0/L1/L2 自动，仅 L3 强制审批）
    hub_permission_mode: str = "balanced"
    # 单轮最大步数：0 = 不按固定步数打断（仍受重复死循环熔断器保护），2~300 = 显式上限
    hub_max_steps: int = 80
    # Layer 2 软件源码自修改高危总开关（默认关闭；必须用户显式开启且仍走 L3 审批卡）
    hub_self_patch_enabled: bool = False

    # ------------------------------------------------------------------ 查询
    def prompt_for(self, task: str) -> str:
        """取某环节的 system prompt（含总前置）。返回空串表示用 pipeline 内置默认。"""
        base = (getattr(self.prompts, task, "") or "").strip()
        prefix = (self.prompts.prefix or "").strip()
        if prefix and base:
            return prefix + '\n\n' + base
        return prefix or base

    def provider(self, pid: str) -> ProviderCfg | None:
        for p in self.providers:
            if p.id == pid:
                return p
        return None

    def resolve(self, ref: str) -> tuple[ProviderCfg, ModelCfg] | None:
        """`pid::mid` → (provider, model)。model 可省略（取该源第一个启用的）。"""
        pid, mid = split_ref(ref)
        p = self.provider(pid)
        if p is None:
            return None
        if mid:
            m = p.model_by_id(mid)
            return (p, m) if m is not None else None
        ms = p.usable_models
        return (p, ms[0]) if ms else None

    def _first_usable(self) -> tuple[ProviderCfg, ModelCfg] | None:
        for p in self.providers:
            if p.enabled and p.api_key:
                ms = p.usable_models
                if ms:
                    return p, ms[0]
        return None

    def _ref_for_task(self, task: str) -> str:
        """取某环节的目标模型 ref（`agent_sub` 留空时自动继承 `agent` 路由，再回落 default）。"""
        direct = self.routing.by_tool.get(task)
        if direct:
            return direct
        if task == "agent_sub":
            inherited = self.routing.by_tool.get("agent")
            if inherited:
                return inherited
        return self.routing.default

    def effort_for(self, task: str = "") -> str:
        """取某环节生效的思考档位（`agent_sub` 留空继承 `agent`，再回落 `default_effort`）。"""
        direct = (self.routing.effort_by_tool.get(task) or "").strip().lower()
        if direct in REASONING_EFFORTS:
            return direct
        if task == "agent_sub":
            inherited = (self.routing.effort_by_tool.get("agent") or "").strip().lower()
            if inherited in REASONING_EFFORTS:
                return inherited
        default_eff = (self.routing.default_effort or "").strip().lower()
        return default_eff if default_eff in REASONING_EFFORTS else ""

    def resolve_ref_reason(
        self, ref: str
    ) -> tuple[tuple[ProviderCfg, ModelCfg] | None, str]:
        """严格解析指定的 `pid::mid`（绝不做隐式回退），返回 `((provider, model) | None, 原因码)`。"""
        if not ref:
            return None, "none"
        pid, mid = split_ref(ref)
        p = self.provider(pid)
        if p is None:
            return None, "missing"
        if not p.enabled:
            return None, "provider_off"
        if not p.api_key:
            return None, "no_key"
        if mid:
            m = p.model_by_id(mid)
            if m is None:
                return None, "missing"
            if not m.enabled:
                return None, "model_off"
            return (p, m), "ok"
        ms = p.usable_models
        if not ms:
            return None, "model_off"
        return (p, ms[0]), "ok"

    def resolve_reason(
        self, task: str = ""
    ) -> tuple[tuple[ProviderCfg, ModelCfg] | None, str]:
        """按任务解析模型，同时回答「为什么是这个」。**唯一的解析实现**。

        `resolve_for()` 只是取第一项。

        只有一种情况允许自动挑：路由里一个 ref 都没配（`by_tool` 与
        `default` 皆空）——那是「没指定」，取第一个可用源不算偷偷换模型；
        原因码记 `auto`，界面照实写出来。

        只要配了具体 ref 就必须严格照着走：目标被删、源停用、没填 Key、
        模型停用，一律返回 `None` 并给出原因码，由调用方**明确报错**。
        原来的实现遇到不可用的配置直接静默退回 `_first_usable()`，后果是
        「任务路由」页显示 opus、实际跑的是 deepseek-flash、`usage.db` 记的
        也是 flash —— 属于「看起来成功其实不是」，与产品底线冲突。

        原因码：`ok` / `auto` / `none` / `missing` / `provider_off` /
        `no_key` / `model_off`。
        """
        ref = self._ref_for_task(task)
        if not ref:
            got = self._first_usable()
            return got, ("auto" if got else "none")
        return self.resolve_ref_reason(ref)

    def resolve_for(self, task: str = "") -> tuple[ProviderCfg, ModelCfg] | None:
        """按任务取 (provider, model)。解析不出可用模型时返回 `None`。

        语义就是「配置能不能用」，不再有第四个隐式兜底 —— 兜底会把
        「配置坏了」伪装成「正常运行」。要回退请显式配 `routing.fallback`。
        """
        return self.resolve_reason(task)[0]

    @staticmethod
    def _format_ref_problem(ref: str, note: str, *, scope: str = "任务路由") -> str:
        pid, _ = split_ref(ref)
        if note == "none":
            return "尚未配置模型 API。请到「模型」页添加一个源并填写 API Key。"
        if note == "missing":
            return f"{scope}指向的模型 {ref} 不存在（源或模型已被删除），请改选可用模型。"
        if note == "provider_off":
            return f"{scope}用的源 {pid} 已停用，请到「模型」页启用它或改选其它源。"
        if note == "no_key":
            return f"{scope}用的源 {pid} 没有填写 API Key，请到「模型」页补上。"
        return f"{scope}指向的模型 {ref} 已停用，请到「模型」页启用它或改选其它模型。"

    def ref_problem(self, ref: str, *, scope: str = "会话指定模型") -> str:
        got, note = self.resolve_ref_reason(ref)
        if got:
            return ""
        return self._format_ref_problem(ref, note, scope=scope)

    def routing_problem(self, task: str = "") -> str:
        """配置无效时给用户看的一句话；有效时返回空串。"""
        got, note = self.resolve_reason(task)
        if got:
            return ""
        ref = self._ref_for_task(task)
        return self._format_ref_problem(ref, note, scope="任务路由")

    def _append_fallbacks(
        self, primary: tuple[ProviderCfg, ModelCfg]
    ) -> list[tuple[ProviderCfg, ModelCfg]]:
        out: list[tuple[ProviderCfg, ModelCfg]] = [primary]
        seen: set[str] = {join_ref(primary[0].id, primary[1].id)}
        for ref in self.routing.fallback:
            got = self.resolve(ref)
            if not got:
                continue
            p, m = got
            key = join_ref(p.id, m.id)
            if p.enabled and p.api_key and m.enabled and key not in seen:
                out.append(got)
                seen.add(key)
        return out

    def chain_for(self, task: str = "") -> list[tuple[ProviderCfg, ModelCfg]]:
        """主 + 回退链（只含启用、有 key、模型启用的）。

        **主模型解析失败时返回空链**，绝不拿 fallback 顶替主模型：
        「配了 A 却跑 B」和「A 跑挂了临时用 B」是两件事，后者才是回退链的语义。
        回退链只解决运行时故障（超时/429/5xx），不掩盖配置错误。
        """
        primary = self.resolve_for(task)
        if primary is None:
            return []
        return self._append_fallbacks(primary)

    def chain_for_ref(self, ref: str) -> list[tuple[ProviderCfg, ModelCfg]]:
        """按显式指定的 `pid::mid` 构造主 + 回退链；指定模型不可用时返回空链。"""
        primary, _ = self.resolve_ref_reason(ref)
        if primary is None:
            return []
        return self._append_fallbacks(primary)

    def masked(self) -> dict[str, Any]:
        """给前端的版本：凭据只回显尾号。"""
        from .redact import mask_tail

        d = self.model_dump(exclude={"providers"})
        for k in ("token", "llm_key"):
            v = d.get(k) or ""
            d[k] = mask_tail(v) if v else ""
        d["has_token"] = bool(self.token)
        d["providers"] = [p.masked() for p in self.providers]
        d["routing"] = self.routing.as_dict()
        d["tasks"] = [
            {"id": t, "label": TASK_LABELS[t], "label_en": TASK_LABELS_EN.get(t, "")}
            for t in MODEL_TASKS
        ]
        d["prompts"] = self.prompts.model_dump()
        d["effective"] = {}
        d["effective_note"] = {}
        d["configured"] = {}
        d["effective_effort"] = {}
        for t in MODEL_TASKS:
            got, note = self.resolve_reason(t)
            d["effective"][t] = join_ref(got[0].id, got[1].id) if got else ""
            # 原因码给界面用：`auto`（没配路由，自动挑了第一个）与其余
            # 非 `ok` 的码都要显式标出来，否则用户以为「配置生效了」。
            d["effective_note"][t] = note
            d["configured"][t] = self._ref_for_task(t) or ""
            d["effective_effort"][t] = self.effort_for(t)
        d["reasoning_efforts"] = [
            {
                "id": e,
                "label": REASONING_EFFORT_LABELS[e],
                "label_en": REASONING_EFFORT_LABELS_EN[e],
            }
            for e in ("", *REASONING_EFFORTS)
        ]
        return d

    def to_agent_config(
        self, base_dir: Path, resolved: tuple[ProviderCfg, ModelCfg] | None = None
    ) -> AgentConfig:
        """把「落盘/界面形态」翻译成「领域形态」，是两者之间**唯一**的桥。

        为什么保留两套形态而不是并成一套：
        - `RuntimeSettings` 的形状由持久化与界面决定 —— 扁平的键、
          `providers`/`routing`/`prompts`/`budget` 这些 WebUI 概念，
          CLI 用不上，YAML 里也没有。
        - `AgentConfig` 的形状由流水线决定 —— `translate.batch_size`、
          `review.pass_stage` 这类调参项集中在各自环节下，
          它们在界面上不暴露，写进 yaml 的人才会关心。

        真正的重复不是这两个模型，而是**手抄字段表**：凡是靠人肉同步的地方
        都会漂移（`PUT /api/settings` 的补丁模型就吃过这个亏，现在改成从
        `RuntimeSettings` 自动派生）。所以这里刻意只保留一处映射，
        新增字段就在这里加一行，别处不再有自己的配置实现。

        共享设置的环境变量兜底由 SettingsStore 统一处理。此处直接转换已解析的值，
        避免 CLI 和 WebUI 选中不同项目、目录或模型。

        旧单模型字段（`llm_base_url` / `llm_model` / `llm_key`）**只在一个源
        都没配的历史配置里兜底**。配了源却解析不出可用模型时不许退回它们：
        那会让报表/日志显示一个根本不会被调用的模型名，属于数字不是事实。
        """
        got = resolved or self.resolve_for("")
        p, m = got if got else (None, None)
        legacy = not self.providers
        cfg = AgentConfig.model_validate(
            {
                "project": {"id": self.project_id, "name": "", "style": self.style},
                "api": {
                    "token": self.token,
                    "base_url": self.base_url,
                    "rate_limit_per_min": self.rate_limit_per_min,
                },
                "llm": {
                    "base_url": p.base_url if p else (self.llm_base_url if legacy else ""),
                    "model": m.id if m else (self.llm_model if legacy else ""),
                    "api_key": p.api_key if p else (self.llm_key if legacy else ""),
                    "concurrency": p.concurrency if p else self.llm_concurrency,
                    "batch_size": self.batch_size,
                    "temperature": (
                        m.temperature if (m and m.temperature is not None)
                        else self.llm_temperature
                    ),
                    "max_tokens": (
                        m.max_tokens if (m and m.max_tokens is not None)
                        else self.llm_max_tokens
                    ),
                    "timeout": p.timeout if p else self.llm_timeout,
                    "max_retries": p.max_retries if p else self.llm_max_retries,
                    "reasoning_effort": self.effort_for(""),
                },
                "translate": {
                    "batch_size": self.batch_size,
                    "batch_max_chars": self.batch_max_chars,
                    "tm_max_chars": self.tm_max_chars,
                    "blocked_mode": "dispute" if self.blocked_mode == "dispute" else "queue",
                },
                "review": {
                    "pass_stage": self.review_pass_stage,
                    "block_on": self.review_block_on,
                },
                "tasks": {
                    "max_strings_per_task": self.max_strings_per_task,
                    "title_prefix": self.task_prefix,
                },
                "state_dir": str(base_dir),
            }
        )
        return cfg


class SettingsStore:
    """JSON 落盘 + 凭据文件权限收紧。"""

    def __init__(self, path: str | Path, *, readonly: bool = False):
        self.path = Path(path)
        self.readonly = readonly
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._cache: RuntimeSettings | None = None
        # 写操作都是 read-modify-write，FastAPI 的 sync 端点跑在线程池，
        # 不加锁并发保存会互相覆盖（丢配置）
        self._lock = threading.RLock()

    def load(self) -> RuntimeSettings:
        with self._lock:
            if self._cache is not None:
                return self._cache
            data: dict[str, Any] = {}
            if self.path.exists():
                try:
                    data = json.loads(self.path.read_text(encoding="utf-8-sig"))
                except (json.JSONDecodeError, OSError) as exc:
                    # **绝不静默回默认值**：配置里是 Token 与 API Key，
                    # 以前这里 `data = {}` 会让「文件坏掉」表现为「凭据全没了」，
                    # 用户只会以为是自己填错。先试 .bak 回滚，再不行就明确报错。
                    if self.readonly:
                        raise ValueError("共享设置无法读取，请用 WebUI 检查或恢复") from exc
                    data = self._recover(exc)
            elif self.readonly:
                raise FileNotFoundError(self.path)
            if not isinstance(data, dict):
                raise ValueError("settings.json 必须包含一个 JSON 对象")
            if not data.get("token"):
                data["token"] = os.getenv("PTZ_API_TOKEN") or os.getenv("PARATRANZ_TOKEN", "")
            if not data.get("llm_key"):
                data["llm_key"] = os.getenv("PTZ_LLM_API_KEY") or os.getenv("OPENAI_API_KEY", "")
            if not data.get("project_id"):
                raw = os.getenv("PTZ_PROJECT_ID", "")
                if raw.isdigit():
                    data["project_id"] = int(raw)

            # 遗留键在 validate 之前剔除：`RuntimeSettings` 是 `extra="forbid"`，
            # 字段删了但老 settings.json 里还留着它（`model_dump` 会写全部字段），
            # 不剔除就会让「打开设置页」直接校验失败。
            for _stale in ("llm_fallback_models",):
                data.pop(_stale, None)

            data["providers"] = self._migrate_providers(data)
            self._cache = RuntimeSettings.model_validate(data)
            return self._cache

    @staticmethod
    def _migrate_providers(data: dict[str, Any]) -> list[dict[str, Any]]:
        """两代迁移：单模型配置 → provider；provider.model → provider.models[]。"""
        provs = data.get("providers")
        if not provs:
            provs = [
                {
                    "id": "default",
                    "name": "默认",
                    "base_url": data.get("llm_base_url") or DEFAULT_BASE_URL,
                    "api_key": data.get("llm_key") or "",
                    "timeout": data.get("llm_timeout", 120.0),
                    "max_retries": data.get("llm_max_retries", 3),
                    "concurrency": data.get("llm_concurrency", 4),
                    "enabled": True,
                    "note": "由单模型配置自动迁移",
                    "models": [
                        {
                            "id": data.get("llm_model") or DEFAULT_MODEL,
                            "enabled": True,
                            "temperature": data.get("llm_temperature", 0.2),
                            "max_tokens": data.get("llm_max_tokens", 0),
                        }
                    ],
                }
            ]
            data["routing"] = {"default": "default", "fallback": [], "by_tool": {}}
            return provs

        # 第二代：provider 只有 model 字段，补成 models[]
        for p in provs:
            if isinstance(p, dict) and not p.get("models"):
                mid = p.get("model") or DEFAULT_MODEL
                p["models"] = [
                    {"id": mid, "enabled": True, "temperature": p.get("temperature", 0.2)}
                ]
            if isinstance(p, dict):
                p.pop("model", None)
                p.pop("temperature", None)
                p.pop("max_tokens", None)
        # 路由从裸 provider id 升级成 pid::mid
        routing = data.get("routing") or {}
        by_id = {p["id"]: p for p in provs if isinstance(p, dict)}

        def upgrade(ref: str) -> str:
            if not ref or SEP in ref:
                return ref
            p = by_id.get(ref)
            if not p:
                return ref
            ms = p.get("models") or []
            return join_ref(ref, ms[0]["id"]) if ms else ref

        raw_def_eff = routing.get("default_effort", "")
        try:
            def_eff = normalize_reasoning_effort(raw_def_eff)
        except ValueError:
            def_eff = ""
        eff_by_tool: dict[str, str] = {}
        for k, v in (routing.get("effort_by_tool") or {}).items():
            if k not in MODEL_TASKS:
                continue
            try:
                nv = normalize_reasoning_effort(v)
            except ValueError:
                continue
            if nv:
                eff_by_tool[k] = nv

        data["routing"] = {
            "default": upgrade(routing.get("default", "")),
            "fallback": [upgrade(x) for x in (routing.get("fallback") or [])],
            "by_tool": {k: upgrade(v) for k, v in (routing.get("by_tool") or {}).items()},
            "default_effort": def_eff,
            "effort_by_tool": eff_by_tool,
        }
        return provs

    def save(self, patch: dict[str, Any]) -> RuntimeSettings:
        with self._lock:
            cur = self.load().model_dump()
            for k, v in patch.items():
                if k not in RuntimeSettings.model_fields:
                    continue
                if k in ("token", "llm_key") and isinstance(v, str) and "*" in v:
                    continue
                cur[k] = v
            settings = RuntimeSettings.model_validate(cur)
            return self._persist(settings)

        # ------------------------------------------------------------- providers
    def upsert_provider(self, payload: dict[str, Any]) -> RuntimeSettings:
        with self._lock:
            """新增或更新一个源。api_key 传空/脱敏值则保留原值。"""
            s = self.load()
            pid = str(payload.get("id") or "").strip()
            if not pid:
                raise ValueError("provider id 不能为空")
            existing = s.provider(pid)
            data = existing.model_dump() if existing else {"id": pid}
            for k, v in payload.items():
                if k in ("masked_key", "has_key"):
                    continue
                if k == "api_key" and isinstance(v, str) and (not v or "*" in v):
                    continue
                if k == "headers":
                    # 掩码值不能回流：`masked()` 返回 `********abcd`，脚本
                    # 「读 provider → 改一项 → 整条 PUT 回来」会把真 Key 写成掩码串
                    if not isinstance(v, dict):
                        raise ValueError("headers 必须是对象")
                    cur_h = dict((existing.headers if existing else {}))
                    for hk, hv in v.items():
                        if isinstance(hv, str) and "*" in hv:
                            continue
                        cur_h[str(hk)] = str(hv)
                    data["headers"] = cur_h
                    continue
                if k == "models":
                    continue  # 模型走独立接口
                # 注意：**不判 `v is None`**。`null` 是「清空该字段」的合法输入
                # （前端清空 temperature 时发的就是 null），丢掉它会让
                # 「留空 = 继承源默认值」保存后不生效、旧值原样回来。
                if k in ProviderCfg.model_fields:
                    data[k] = v
            ProviderCfg.model_validate(data)
            if existing:
                s.providers = [
                    ProviderCfg.model_validate(data) if p.id == pid else p for p in s.providers
                ]
            else:
                s.providers = [*s.providers, ProviderCfg.model_validate(data)]
            if not s.routing.default:
                p = s.provider(pid)
                if p and p.usable_models:
                    s.routing.default = join_ref(pid, p.usable_models[0].id)
            return self._persist(s)

    def delete_provider(self, pid: str) -> RuntimeSettings:
        with self._lock:
            s = self.load()
            s.providers = [p for p in s.providers if p.id != pid]
            s.routing.by_tool = {
                k: v for k, v in s.routing.by_tool.items() if split_ref(v)[0] != pid
            }
            s.routing.fallback = [x for x in s.routing.fallback if split_ref(x)[0] != pid]
            if split_ref(s.routing.default)[0] == pid:
                # 删源后重挑默认：**必须带 Key**。只看 enabled + 有模型会把默认
                # 指向一个没填 Key 的源，配置看起来正常、跑起来必然报错。
                first = next(
                    (
                        join_ref(p.id, p.usable_models[0].id)
                        for p in s.providers
                        if p.enabled and p.api_key and p.usable_models
                    ),
                    "",
                )
                s.routing.default = first
            return self._persist(s)

        # ---------------------------------------------------------------- models
    def upsert_model(self, pid: str, payload: dict[str, Any]) -> RuntimeSettings:
        with self._lock:
            s = self.load()
            p = s.provider(pid)
            if p is None:
                raise ValueError("provider 不存在")
            mid = str(payload.get("id") or "").strip()
            if not mid:
                raise ValueError("model id 不能为空")
            existing = p.model_by_id(mid)
            data = existing.model_dump() if existing else {"id": mid}
            for k, v in payload.items():
                # `null` = 清空（清空 temperature/max_tokens 就是「继承源默认」，
                # 前端发的正是 null）。以前整条跳过，于是弹窗关掉再打开旧值又回来。
                if k in ModelCfg.model_fields:
                    data[k] = v
            ModelCfg.model_validate(data)
            new_models = [
                ModelCfg.model_validate(data) if m.id == mid else m for m in p.models
            ]
            if existing is None:
                new_models.append(ModelCfg.model_validate(data))
            p.models = new_models
            if not s.routing.default:
                s.routing.default = join_ref(pid, mid)
            return self._persist(s)

    def delete_model(self, pid: str, mid: str) -> RuntimeSettings:
        with self._lock:
            s = self.load()
            p = s.provider(pid)
            if p is None:
                raise ValueError("provider 不存在")
            p.models = [m for m in p.models if m.id != mid]
            ref = join_ref(pid, mid)
            s.routing.by_tool = {k: v for k, v in s.routing.by_tool.items() if v != ref}
            s.routing.fallback = [x for x in s.routing.fallback if x != ref]
            if s.routing.default == ref:
                s.routing.default = ""
            return self._persist(s)

    def batch_models(
        self, pid: str, action: str, ids: list[str]
    ) -> tuple[RuntimeSettings, dict[str, Any]]:
        """对同一个源下的多个模型执行单次原子批量操作（enable / disable / delete / add）。"""
        if action not in ("enable", "disable", "delete", "add"):
            raise ValueError(f"未知批量动作：{action}")
        if not isinstance(ids, list) or not ids:
            raise ValueError("ids 必须是非空字符串数组")
        if len(ids) > 500:
            raise ValueError("单次批量操作最多 500 个模型")
        cleaned = list(dict.fromkeys(str(x or "").strip() for x in ids if str(x or "").strip()))
        if not cleaned:
            raise ValueError("没有有效的模型 id")
        with self._lock:
            s = self.load()
            p = s.provider(pid)
            if p is None:
                raise ValueError("provider 不存在")
            count = 0
            skipped = 0
            if action in ("enable", "disable"):
                want = action == "enable"
                target = set(cleaned)
                for m in p.models:
                    if m.id in target:
                        m.enabled = want
                        count += 1
            elif action == "delete":
                target = set(cleaned)
                before = len(p.models)
                p.models = [m for m in p.models if m.id not in target]
                count = before - len(p.models)
                refs = {join_ref(pid, mid) for mid in target}
                s.routing.by_tool = {
                    k: v for k, v in s.routing.by_tool.items() if v not in refs
                }
                s.routing.fallback = [x for x in s.routing.fallback if x not in refs]
                if s.routing.default in refs:
                    s.routing.default = ""
            elif action == "add":
                existing = {m.id for m in p.models}
                for mid in cleaned:
                    if mid in existing:
                        skipped += 1
                        continue
                    p.models.append(ModelCfg.model_validate({"id": mid, "enabled": True, "capabilities": ["text"]}))
                    existing.add(mid)
                    count += 1
                if not s.routing.default and p.models:
                    s.routing.default = join_ref(pid, p.models[0].id)
            saved = self._persist(s)
            return saved, {"action": action, "count": count, "skipped": skipped}

    def save_routing(self, payload: dict[str, Any]) -> RuntimeSettings:
        """保存任务路由。

        **三个键语义一致：不传 = 不变，显式给空 = 清空。** 原来 `default`
        缺省时保留、而 `fallback` / `by_tool` 缺省时会被清空 —— 同一个接口两种
        语义，脚本里「只改默认模型」一次 PUT 就顺手把回退链抹掉了。
        `fallback` 必须是字符串数组：传 `"a::m1, b::m2"` 这种逗号串会被当成
        逐字符的 list，链上全是幻影源（静默失效），所以直接拒绝。
        """
        with self._lock:
            s = self.load()
            if "fallback" in payload:
                raw = payload["fallback"]
                if raw is None:
                    raw = []
                if not isinstance(raw, list) or any(not isinstance(x, str) for x in raw):
                    raise ValueError("fallback 必须是字符串数组，例如 [\"pid::mid\"]")
                fallback = [x for x in raw if x]
            else:
                fallback = list(s.routing.fallback)
            if "by_tool" in payload:
                raw_tool = payload["by_tool"] or {}
                if not isinstance(raw_tool, dict):
                    raise ValueError("by_tool 必须是对象，例如 {\"translate\": \"pid::mid\"}")
                by_tool = {
                    k: v for k, v in raw_tool.items()
                    if k in MODEL_TASKS and isinstance(v, str) and v
                }
            else:
                by_tool = dict(s.routing.by_tool)
            if "default_effort" in payload:
                default_effort = normalize_reasoning_effort(payload["default_effort"])
            else:
                default_effort = s.routing.default_effort
            if "effort_by_tool" in payload:
                raw_eff = payload["effort_by_tool"]
                if raw_eff is None:
                    raw_eff = {}
                if not isinstance(raw_eff, dict):
                    raise ValueError("effort_by_tool 必须是对象，例如 {\"agent\": \"high\"}")
                effort_by_tool: dict[str, str] = {}
                for k, v in raw_eff.items():
                    if k not in MODEL_TASKS:
                        continue
                    nv = normalize_reasoning_effort(v)
                    if nv:
                        effort_by_tool[k] = nv
            else:
                effort_by_tool = dict(s.routing.effort_by_tool)
            s.routing = RoutingCfg.model_validate(
                {
                    "default": payload.get("default", s.routing.default),
                    "fallback": fallback,
                    "by_tool": by_tool,
                    "default_effort": default_effort,
                    "effort_by_tool": effort_by_tool,
                }
            )
            return self._persist(s)

    def _recover(self, exc: Exception) -> dict[str, Any]:
        """配置解析失败时的补救：优先从 `.bak` 回滚，否则明确报错。

        返回 dict 表示已成功回滚；抛 `RuntimeError` 表示无法补救——
        宁可让界面弹一条「配置文件损坏，请从 xxx.bak 恢复」，也不能装作没事
        然后用空配置继续跑（那会让用户以为凭据丢了）。
        """
        bak = self.path.with_suffix(self.path.suffix + ".bak")
        if bak.exists():
            try:
                data = json.loads(bak.read_text(encoding="utf-8"))
                shutil.copy2(bak, self.path)
                log.warning("settings.json 解析失败（%s），已从 %s 回滚", exc, bak.name)
                return data
            except (json.JSONDecodeError, OSError) as exc2:
                raise RuntimeError(
                    f"配置文件损坏且备份也无法解析：{self.path}（备份 {bak}）：{exc2}"
                ) from exc2
        raise RuntimeError(
            f"配置文件损坏且没有备份：{self.path}（{exc}）。"
            f"请删除该文件后重新填写凭据，或用你之前的备份覆盖它。"
        ) from exc

    def _persist(self, s: RuntimeSettings) -> RuntimeSettings:
        with self._lock:
            if self.readonly:
                raise PermissionError("此设置文件以只读方式打开")
            data = json.dumps(s.model_dump(), ensure_ascii=False, indent=2)
            # **原子写**：先写临时文件再 os.replace。直接 write_text 时若进程在
            # 写窗口内被杀（web.bat/loop.bat 那种崩了自动重启的用法很常见），
            # 文件会只剩半截 JSON —— 而配置里放的是 Token 与 API Key，
            # 半截文件等于「所有凭据静默消失」。
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(data, encoding="utf-8")
            if self.path.exists():
                try:  # 留一份上一版，供 load() 在解析失败时回滚
                    shutil.copy2(self.path, self.path.with_suffix(self.path.suffix + ".bak"))
                except OSError:
                    pass
            os.replace(tmp, self.path)
            self._tighten()
            # **必须换一个新实例**：`cfg_for()` 用「设置对象身份」做缓存键，
            # upsert_provider / upsert_model / save_routing 都是原地改 `s` 再落盘，
            # 把同一个对象塞回缓存 = 身份没变 = 缓存命中 = 改了并发数仍跑旧配置。
            self._cache = RuntimeSettings.model_validate(s.model_dump())
            return self._cache

    def _tighten(self) -> None:
        """把凭据文件权限收到只有当前用户可读写。"""
        try:
            os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        if os.name == "nt":
            try:
                import subprocess

                user = os.getenv("USERNAME") or os.getenv("USER") or ""
                if user:
                    subprocess.run(
                        ["icacls", str(self.path), "/inheritance:r", "/grant:r", f"{user}:F"],
                        capture_output=True,
                        timeout=10,
                        check=False,
                    )
            except (OSError, subprocess.SubprocessError):
                pass

    def invalidate(self) -> None:
        self._cache = None
