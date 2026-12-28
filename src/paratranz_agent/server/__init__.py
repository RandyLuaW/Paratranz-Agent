"""保留 Web 入口，导入共享提取与回写代码时不加载 Web 依赖。"""
from __future__ import annotations

__all__ = ["create_app", "serve"]


def __getattr__(name: str):
    if name in __all__:
        from . import app

        return getattr(app, name)
    raise AttributeError(name)
