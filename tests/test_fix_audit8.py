r"""第九轮盘点里 8 个问题的回归断言。

每条都写明「原来的坏法」——它们同属一类缺陷：
**看起来成功了，但事实不是那样**。

覆盖：
1. 路由配了停用模型 → 原来静默改用「第一个可用模型」，界面显示 A、实际跑 B；
2. `create_app(mock=True)` 不给 state_dir → 原来落到 `cwd/.ptz-state`，
   把假平台样例项目（6896）写进真实账本，污染「任务→词条」与「最近写入」；
3. `UnavailableLLM` 只有一句「尚未配置」→ 配了但配坏时把人引去重填 Key；
4. `ExtractionResult.files_scanned` 恒为 0 的死字段（全仓无赋值点）。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from paratranz_agent.llm import LLMNotConfigured, UnavailableLLM  # noqa: E402
from paratranz_agent.server.app import create_app  # noqa: E402
from paratranz_agent.server.settings import (  # noqa: E402
    ModelCfg,
    ProviderCfg,
    RoutingCfg,
    RuntimeSettings,
)


def _settings(**routing) -> RuntimeSettings:
    """一个源两个模型：`good` 可用、`off` 停用。"""
    p = ProviderCfg(
        id="src",
        base_url="http://127.0.0.1:9/v1",
        api_key="sk-live",
        models=[ModelCfg(id="good"), ModelCfg(id="off", enabled=False)],
    )
    return RuntimeSettings(providers=[p], routing=RoutingCfg(**routing))


# ---------------------------------------------------------------- ① 路由解析


def test_routing_disabled_model_is_not_silently_replaced():
    """配了停用模型必须解析失败。

    原实现 `resolve_for` 见命中结果不可用就 `return self._first_usable()`：
    于是「任务路由」页显示 opus、实际跑 deepseek-flash、`usage.db` 也记 flash。
    """
    s = _settings(default="src::off")
    assert s.resolve_for("translate") is None
    got, note = s.resolve_reason("translate")
    assert got is None
    assert note == "model_off"
    assert "已停用" in s.routing_problem("translate")


def test_routing_enabled_model_is_used_verbatim():
    s = _settings(default="src::good")
    got, note = s.resolve_reason("translate")
    assert note == "ok"
    assert got is not None and got[0].id == "src" and got[1].id == "good"
    assert s.routing_problem("translate") == ""


def test_routing_task_mapping_wins_over_default():
    s = _settings(default="src::off", by_tool={"translate": "src::good"})
    got, note = s.resolve_reason("translate")
    assert note == "ok" and got is not None and got[1].id == "good"
    # 同一个 settings，别的环节仍按 default 解析 → 停用 → 不静默
    assert s.resolve_for("review") is None


def test_routing_missing_ref_reports_missing():
    s = _settings(default="nosrc::nomodel")
    got, note = s.resolve_reason("translate")
    assert got is None and note == "missing"
    assert "不存在" in s.routing_problem("translate")


def test_routing_provider_without_key_reports_no_key():
    p = ProviderCfg(id="src", base_url="http://x/v1", api_key="", models=[ModelCfg(id="m")])
    s = RuntimeSettings(providers=[p], routing=RoutingCfg(default="src::m"))
    got, note = s.resolve_reason("translate")
    assert got is None and note == "no_key"
    assert "API Key" in s.routing_problem("translate")


def test_routing_empty_is_auto_and_says_so():
    """一个 ref 都没配 = 没指定，允许自动挑，但原因码必须说清楚。"""
    s = _settings()
    got, note = s.resolve_reason("translate")
    assert note == "auto"
    assert got is not None and got[1].id == "good"


def test_routing_nothing_configured_reports_none():
    s = RuntimeSettings()
    got, note = s.resolve_reason("translate")
    assert got is None and note == "none"
    assert "尚未配置模型 API" in s.routing_problem("translate")


def test_masked_exposes_reason_and_configured_ref():
    """界面要能解释「当前生效」——只有 ref 字符串不足以看出配置坏了。"""
    s = _settings(default="src::off")
    d = s.masked()
    assert d["effective"]["translate"] == ""
    assert d["effective_note"]["translate"] == "model_off"
    assert d["configured"]["translate"] == "src::off"


# ------------------------------------------------------- ② 假平台不许落真实账本


def test_mock_app_without_state_dir_does_not_touch_cwd(tmp_path, monkeypatch):
    """`create_app(mock=True)` 不得在 cwd 建状态目录。

    原来的默认值是 `Path.cwd()/".ptz-state"`，测试一跑就把假平台记录
    （ledger 里 23 条 project=6896）写进开发机的真实账本。
    """
    monkeypatch.chdir(tmp_path)
    app = create_app(mock=True)
    try:
        assert not (tmp_path / ".ptz-state").exists(), "假平台又写到 cwd 了"
        state = Path(app.state.ctx.state_dir)
        assert state.is_dir()
        assert tmp_path not in state.parents and state != tmp_path
    finally:
        # 没走 lifespan（没用 TestClient）就没有 close：usage.db 还开着，
        # Windows 上 rmtree 会因文件锁失败并留下残壳。所以先关再删。
        app.state.ctx.close()
        shutil.rmtree(Path(app.state.ctx.state_dir), ignore_errors=True)


def test_mock_app_honours_explicit_state_dir(tmp_path):
    app = create_app(state_dir=tmp_path / "s", mock=True)
    try:
        assert Path(app.state.ctx.state_dir) == (tmp_path / "s")
        assert (tmp_path / "s").is_dir()
    finally:
        app.state.ctx.close()


# --------------------------------------------------- ③ 不可用模型要给出真原因


def test_unavailable_llm_carries_specific_reason():
    llm = UnavailableLLM("任务路由指向的模型 src::off 已停用，请启用它。")
    with pytest.raises(LLMNotConfigured) as err:
        llm.chat([])
    assert "已停用" in str(err.value)
    assert "API Key" not in str(err.value)


def test_unavailable_llm_default_message_unchanged():
    llm = UnavailableLLM()
    with pytest.raises(LLMNotConfigured) as err:
        llm.chat_json([])
    assert "尚未配置模型 API" in str(err.value)


# -------------------------------------------------------------- ④ 死字段已删


def test_extraction_result_has_no_dead_files_scanned():
    from paratranz_agent.server.extraction.runner import ExtractionResult

    r = ExtractionResult(job_id="j", extractor_id="e", game_dir="g", status="done", entries=3)
    assert "files_scanned" not in r.as_dict()
    assert not hasattr(r, "files_scanned")


# ------------------------------------------------- ③(下) smoke 不再污染 config/


def test_smoke_doctor_and_status_use_isolated_config():
    """doctor / status 会建状态目录，必须带 --config 走 .ptz-smoke。"""
    src = (ROOT / "smoke.py").read_text(encoding="utf-8")
    for line in ("doctor --mock", "doctor --json", "status --mock", "status --json"):
        assert f'run("{line}", base(' in src, f"{line} 又用默认配置了"
