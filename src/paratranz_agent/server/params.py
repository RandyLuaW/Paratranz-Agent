"""请求参数的统一处理：数字转换（畸形入参变 400）与分页边界。

**为什么要数字转换**：FastAPI 只对**函数签名里声明了类型**的参数做校验
（路径/查询参数），而我们这些端点收的是 `body: dict`（前端历史上传的就是裸 JSON），
于是 `int(body.get("min_stage"))` 遇到 `"abc"` 会抛 `ValueError`，被全局异常
处理器接成 **500**。对前端来说 500 意味着「服务端坏了」，真实原因却是「你传了
非法值」—— 状态码骗人，排查方向也就跟着错。凡是把 body 里的值转成数字，都走这里。

**为什么要分页约束**：`limit` 如果是裸 `int`，三个实现的负数语义互不相同 ——
`list(self._order)[-limit:]` 在 `limit=0` 时返回全部、`limit=-1` 时把最新一条切掉；
SQLite 的 `LIMIT -1` 却是「不限制」。上层脚本拿到空列表会以为「没有任务」，
实际是参数写错了。把范围声明在签名上，FastAPI 直接返 422。
"""
from __future__ import annotations

from typing import Any

def _bad_param(message: str) -> Exception:
    # 共享工具也可在没有 Web 组件的 CLI 中调用。
    try:
        from fastapi import HTTPException
    except ModuleNotFoundError as exc:
        if exc.name != "fastapi":
            raise
        return ValueError(message)
    return HTTPException(400, message)


def as_int(value: Any, *, name: str, default: int = 0) -> int:
    """转 int。`None` / 空串取默认值；其余非法值一律 400。"""
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise _bad_param(f"{name} 必须是整数，收到的是 {value!r}") from exc


def as_float(value: Any, *, name: str, default: float = 0.0) -> float:
    """转 float。`None` / 空串取默认值；其余非法值一律 400。"""
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise _bad_param(f"{name} 必须是数字，收到的是 {value!r}") from exc


# 布尔入参的**唯一**解析口径。
# 为什么不能直接用 `bool(v)`：字符串 `"false"` 是 truthy，于是
#   `{"accept_risk": "false"}` 会通过危险动作闸门，
#   `{"dry_run": "false"}` 会走演练分支却返回 `dry_run=false`（调用方以为真跑了）。
# 这类入参从 `POST /api/jobs` 的裸 args、`/api/agent` 的模型输出都会进来，
# 所以必须显式收窄，而不是相信调用方给的是真 bool。
_TRUE_WORDS = frozenset({"1", "true", "yes", "y", "on", "t"})
_FALSE_WORDS = frozenset({"0", "false", "no", "n", "off", "f", ""})


def as_bool(value: Any, *, name: str, default: bool = False) -> bool:
    """转 bool。`None` 取默认值；认不出的字面量一律 400。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in _TRUE_WORDS:
            return True
        if v in _FALSE_WORDS:
            return False
    raise _bad_param(f"{name} 必须是布尔值（true/false），收到的是 {value!r}")


# 一次列 500 条已远超界面显示能力，再大只会把响应体撑大；
# 上限写在这里，免得每个端点各写一个数字。
MAX_PAGE = 500

def __getattr__(name: str):
    if name not in {"LIST_LIMIT", "PAGE_LIMIT", "LOG_LIMIT"}:
        raise AttributeError(name)
    from fastapi import Query

    default, maximum = {
        "LIST_LIMIT": (50, MAX_PAGE),
        "PAGE_LIMIT": (100, MAX_PAGE),
        "LOG_LIMIT": (300, MAX_PAGE * 4),
    }[name]
    return Query(default, ge=1, le=maximum, description=f"返回条数（1~{maximum}）")
