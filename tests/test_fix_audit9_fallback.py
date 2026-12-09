r"""`routing.fallback`（界面上的「回退链」）从假承诺变成真实现的回归断言。

审计发现（2026-12-09 第九轮对抗审计）：`chain_for()` 能算出链，但全仓**没有人
调用它** —— `llm_for()` 只取主模型，主模型超时/429 就直接把任务判失败，界面
上「回退链（主模型失败时按序尝试）」是一句假话（实测：主源指向死端口时
`LLMError: 重试耗尽: timed out`，备用源的 usage 记录为 0 条）。

现在的语义：
- 主模型**配不好**（停用 / 无 Key / 目标被删）→ 不进链、明确报错，不拿备用顶替；
- 主模型**跑挂了**（超时 / 429 / 5xx / 坏响应）→ 切备用，并写一条 warn 日志；
- 每次切换都留痕，`usage` 记的是真实出力的模型。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from paratranz_agent.llm import (  # noqa: E402
    BaseLLM,
    FallbackLLM,
    LLMError,
    LLMNotConfigured,
    UnavailableLLM,
)
from paratranz_agent.server.settings import (  # noqa: E402
    ModelCfg,
    ProviderCfg,
    RoutingCfg,
    RuntimeSettings,
    SettingsStore,
)
from paratranz_agent.server.tools import AppContext  # noqa: E402


class _Stub(BaseLLM):
    """可编排成功/失败的假 LLM。"""

    def __init__(self, name: str, *, boom: Exception | None = None,
                 warns: list[str] | None = None) -> None:
        super().__init__()
        self.name = name
        self._boom = boom
        self.json_warnings = list(warns or [])
        self.calls = 0

    def available(self) -> bool:
        return True

    def chat(self, messages, **kw):  # noqa: ANN001, ANN003
        self.calls += 1
        if self._boom is not None:
            raise self._boom
        return f"{self.name}-ok"

    def chat_json(self, messages, **kw):  # noqa: ANN001, ANN003
        self.calls += 1
        if self._boom is not None:
            raise self._boom
        return {"from": self.name}


# ------------------------------------------------- 链的行为（FallbackLLM 本体）


def test_switch_on_runtime_error_and_report():
    seen: list[tuple[str, str, str]] = []
    primary = _Stub("main", boom=LLMError("429 Too Many Requests"))
    backup = _Stub("backup", warns=["网关不支持 json_object"])
    chain = FallbackLLM(
        [("a::m1", primary), ("b::m2", backup)],
        on_switch=lambda f, t, e: seen.append((f, t, type(e).__name__)),
    )
    assert chain.chat([{"role": "user", "content": "hi"}]) == "backup-ok"
    assert primary.calls == 1 and backup.calls == 1
    assert seen == [("a::m1", "b::m2", "LLMError")]
    assert chain.used == ["b::m2"]
    # 子模型的 json 协商说明必须汇总，否则降级说明被吞掉
    assert chain.json_warnings == ["网关不支持 json_object"]


def test_main_ok_does_not_switch():
    seen: list[tuple[str, str, str]] = []
    chain = FallbackLLM(
        [("a::m1", _Stub("main")), ("b::m2", _Stub("backup"))],
        on_switch=lambda f, t, e: seen.append((f, t, str(e))),
    )
    assert chain.chat([]) == "main-ok"
    assert seen == []
    assert chain.used == ["a::m1"]


def test_not_configured_is_not_retried_on_backup():
    """配置类错误换模型救不了，必须原样暴露（不能靠备用"跑通"）。"""
    backup = _Stub("backup")
    chain = FallbackLLM(
        [("a::m1", _Stub("main", boom=LLMNotConfigured("没填 Key"))), ("b::m2", backup)]
    )
    with pytest.raises(LLMNotConfigured):
        chain.chat([])
    assert backup.calls == 0


def test_all_failed_raises_last_error():
    chain = FallbackLLM([
        ("a::m1", _Stub("main", boom=LLMError("第一段失败"))),
        ("b::m2", _Stub("backup", boom=LLMError("第二段失败"))),
    ])
    with pytest.raises(LLMError) as err:
        chain.chat([])
    assert "第二段失败" in str(err.value)
    # 抛的是最后一段的错误，但前面谁先挂的必须留在异常注解里（排障用）
    notes = " ".join(getattr(err.value, "__notes__", []))
    assert "a::m1" in notes and "第一段失败" in notes


def test_name_shows_chain_for_diagnostics():
    """`name` 会被 `ptz doctor` 打印，只写 "fallback" 等于没信息。"""
    chain = FallbackLLM([("a::m1", _Stub("main")), ("b::m2", _Stub("backup"))])
    assert chain.name == "a::m1 → b::m2"


def test_chat_json_uses_child_json_path():
    """必须走子模型的 chat_json（带各自的 json 协商），不是自己套 extract_json。"""
    chain = FallbackLLM([("a::m1", _Stub("main"))])
    assert chain.chat_json([]) == {"from": "main"}


# ------------------------------------------------------- 链的装配（chain_for）


def _settings(**routing) -> RuntimeSettings:
    return RuntimeSettings(
        providers=[
            ProviderCfg(id="a", api_key="sk-a", base_url="http://a/v1", models=[ModelCfg(id="m1")]),
            ProviderCfg(id="b", api_key="sk-b", base_url="http://b/v1", models=[ModelCfg(id="m2")]),
        ],
        routing=RoutingCfg(**routing),
    )


def test_chain_contains_primary_then_fallback():
    s = _settings(default="a::m1", fallback=["b::m2"])
    assert [(p.id, m.id) for p, m in s.chain_for("translate")] == [("a", "m1"), ("b", "m2")]


def test_chain_is_empty_when_primary_broken():
    """主模型配不好时链必须为空——否则就是「配了 A 却跑 B」。"""
    s = _settings(default="a::missing", fallback=["b::m2"])
    assert s.chain_for("translate") == []
    assert s.resolve_for("translate") is None


def test_chain_skips_unusable_fallback_entries():
    s = RuntimeSettings(
        providers=[
            ProviderCfg(id="a", api_key="sk-a", models=[ModelCfg(id="m1")]),
            ProviderCfg(id="b", api_key="", models=[ModelCfg(id="m2")]),      # 无 Key
            ProviderCfg(id="c", api_key="sk-c", models=[ModelCfg(id="m3", enabled=False)]),
            ProviderCfg(id="d", api_key="sk-d", models=[ModelCfg(id="m4")]),
        ],
        routing=RoutingCfg(default="a::m1", fallback=["b::m2", "c::m3", "d::m4"]),
    )
    assert [m.id for _, m in s.chain_for("translate")] == ["m1", "m4"]


# ------------------------------------------------------- 装配到 AppContext


def _ctx(tmp_path: Path, **routing) -> AppContext:
    store = SettingsStore(tmp_path / "settings.json")
    store.save({
        "providers": [
            {"id": "a", "base_url": "http://a/v1", "api_key": "sk-a",
             "models": [{"id": "m1"}]},
            {"id": "b", "base_url": "http://b/v1", "api_key": "sk-b",
             "models": [{"id": "m2"}]},
        ],
        "routing": routing or {"default": "a::m1", "fallback": ["b::m2"], "by_tool": {}},
    })
    return AppContext(store, tmp_path, mock=True)


def test_llm_for_wraps_chain_and_logs_switch(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path)
    stubs = {"m1": _Stub("main", boom=LLMError("timed out")), "m2": _Stub("backup")}
    monkeypatch.setattr(ctx, "_build_llm", lambda p, m: stubs[m.id])
    logs: list[tuple[str, str]] = []
    monkeypatch.setattr(ctx.logs, "add",
                        lambda msg, level="info", source="": logs.append((level, msg)))

    llm = ctx.llm_for("translate")
    assert isinstance(llm, FallbackLLM)
    assert llm.chat([]) == "backup-ok"
    assert ("warn", "模型 a::m1 调用失败（LLMError: timed out），已切到 b::m2") in logs
    ctx.close()


def test_llm_for_returns_bare_llm_without_fallback(tmp_path, monkeypatch):
    ctx = _ctx(tmp_path, default="a::m1", fallback=[], by_tool={})
    monkeypatch.setattr(ctx, "_build_llm", lambda p, m: _Stub("main"))
    llm = ctx.llm_for("translate")
    assert not isinstance(llm, FallbackLLM)
    assert llm.chat([]) == "main-ok"
    ctx.close()


def test_llm_for_reports_reason_when_primary_unusable(tmp_path):
    """主模型配坏 + 配了备用：仍然报错，不悄悄用备用。"""
    ctx = _ctx(tmp_path, default="a::nope", fallback=["b::m2"], by_tool={})
    llm = ctx.llm_for("translate")
    assert isinstance(llm, UnavailableLLM)
    assert "不存在" in llm.message
    ctx.close()


# ------------------------------------------------- 遗留死配置的迁移（旧字段）


def test_legacy_llm_fallback_models_key_is_dropped(tmp_path):
    """老的 `llm_fallback_models` 是死配置（只回显、运行时不读），已删字段。

    老 settings.json 里必然留着它（`model_dump` 会写全部字段），而
    `RuntimeSettings` 是 `extra="forbid"` —— 不在读取时剔除，用户一开设置页
    就会校验失败。这里同时验证「读得进来」和「不再回显」。
    """
    import json

    p = tmp_path / "settings.json"
    p.write_text(json.dumps({
        "project_id": 1,
        "llm_fallback_models": "gpt-4o-mini, qwen-plus",
        "providers": [{"id": "a", "base_url": "http://a/v1", "api_key": "sk-a",
                       "models": [{"id": "m1"}]}],
        "routing": {"default": "a::m1", "fallback": ["a::m1"], "by_tool": {}},
    }), encoding="utf-8")
    st = SettingsStore(p)
    s = st.load()
    assert s.project_id == 1
    assert "llm_fallback_models" not in s.model_dump()
    assert "llm_fallback_models" not in s.masked()
