r"""`PUT /api/routing` 的键语义与参数校验（第九轮对抗审计补）。

原来的坏法，两条都属于「一次 PUT 顺手改坏别的东西」：

1. **同一接口两种语义**：`default` 缺省时保留旧值，`fallback` / `by_tool`
   缺省时却被清空。脚本里只想改默认模型，发一个 `{"default": ...}` 就会把
   用户配好的回退链与任务映射一起抹掉，而且返回 200 看不出任何异常。
2. **`fallback` 接受任何东西**：传 `"a::m1, b::m2"`（逗号串）会被
   `[x for x in ...]` 逐**字符**展开成 `["a", ":", ":", "m", ...]`，
   链上全是幻影源、静默失效。认不出的形状要 400 说清楚。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from paratranz_agent.server.app import create_app  # noqa: E402
from paratranz_agent.server.settings import SettingsStore  # noqa: E402


def _store(tmp_path: Path) -> SettingsStore:
    st = SettingsStore(tmp_path / "settings.json")
    st.save({
        "providers": [
            {"id": "a", "base_url": "http://a/v1", "api_key": "sk-a",
             "models": [{"id": "m1"}]},
            {"id": "b", "base_url": "http://b/v1", "api_key": "sk-b",
             "models": [{"id": "m2"}]},
        ],
        "routing": {
            "default": "a::m1",
            "fallback": ["b::m2"],
            "by_tool": {"translate": "b::m2"},
        },
    })
    return st


def test_omitted_keys_are_preserved(tmp_path):
    """只发 default，不得顺手抹掉回退链与任务映射。"""
    st = _store(tmp_path)
    s = st.save_routing({"default": "b::m2"})
    assert s.routing.default == "b::m2"
    assert s.routing.fallback == ["b::m2"]
    assert s.routing.by_tool == {"translate": "b::m2"}


def test_explicit_empty_clears(tmp_path):
    st = _store(tmp_path)
    s = st.save_routing({"fallback": [], "by_tool": {}})
    assert s.routing.fallback == []
    assert s.routing.by_tool == {}
    assert s.routing.default == "a::m1"  # 没提到的键仍保留


def test_comma_string_is_rejected(tmp_path):
    st = _store(tmp_path)
    with pytest.raises(ValueError, match="字符串数组"):
        st.save_routing({"fallback": "a::m1, b::m2"})


def test_bad_by_tool_shape_is_rejected(tmp_path):
    st = _store(tmp_path)
    with pytest.raises(ValueError, match="by_tool"):
        st.save_routing({"by_tool": ["translate"]})


def test_unknown_task_keys_are_dropped(tmp_path):
    """非环节键（如已删除的工具名）不进路由表，避免死配置。"""
    st = _store(tmp_path)
    s = st.save_routing({"by_tool": {"translate": "a::m1", "nope": "b::m2"}})
    assert s.routing.by_tool == {"translate": "a::m1"}


def test_api_returns_400_on_bad_fallback(tmp_path):
    app = create_app(state_dir=tmp_path, mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        r = c.put("/api/routing", json={"fallback": "a::m1,b::m2"})
        assert r.status_code == 400, r.text
        assert "字符串数组" in r.json()["error"]


def test_api_keeps_other_keys_when_patching_default(tmp_path):
    app = create_app(state_dir=tmp_path, mock=True)
    with TestClient(app, base_url="http://127.0.0.1") as c:
        c.post("/api/providers", json={"id": "a", "base_url": "http://a/v1",
                                       "api_key": "sk-a"})
        c.post("/api/providers/a/models", json={"id": "m1"})
        c.post("/api/providers", json={"id": "b", "base_url": "http://b/v1",
                                       "api_key": "sk-b"})
        c.post("/api/providers/b/models", json={"id": "m2"})
        c.put("/api/routing", json={"default": "a::m1", "fallback": ["b::m2"],
                                    "by_tool": {"translate": "b::m2"}})
        r = c.put("/api/routing", json={"default": "a::m1"})
        assert r.status_code == 200
        view = r.json()
        assert view["routing"]["fallback"] == ["b::m2"]
        assert view["routing"]["by_tool"] == {"translate": "b::m2"}
