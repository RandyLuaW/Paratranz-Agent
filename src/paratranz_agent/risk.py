"""CLI 与 Web 工具共用的执行确认。入口先把参数解析为布尔值。"""

DANGEROUS_TOOLS = frozenset({"extract", "extractor_generate", "extractor_improve"})


def require_risk_ack(tool: str, accept_risk: bool) -> None:
    if tool in DANGEROUS_TOOLS and accept_risk is not True:
        raise PermissionError(
            f"{tool} 等于在本机执行任意代码，需要先勾选风险确认（accept_risk=true）"
        )
