"""无头管理与 WebUI 共用的 settings.json。"""
from __future__ import annotations

import json
import math
import os
import re
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit, urlunsplit

import typer
from pydantic import BaseModel

from .cli_context import CLI_EXIT_EXCEPTIONS, _emit
from .config import default_state_dir
from .server.redact import redact
from .server.settings import (
    ModelCfg,
    PromptCfg,
    ProviderCfg,
    RoutingCfg,
    RuntimeSettings,
    SettingsStore,
    join_ref,
    normalize_reasoning_effort,
)

settings_app = typer.Typer(no_args_is_help=True, help="管理本机共享设置 settings.json。")

Json = Annotated[bool, typer.Option("--json", help="输出 JSON")]
Config = Annotated[Path | None, typer.Option("--config", help="共享 settings.json 路径")]
_DEFAULT_BASE_URL = RuntimeSettings.model_fields["base_url"].default
_ENV_KEYS = ("PTZ_API_TOKEN", "PARATRANZ_TOKEN", "PTZ_LLM_API_KEY", "OPENAI_API_KEY")
_MASK = "***REDACTED***"
_ROUTE_SLOTS = ("translate", "review", "blocked_review", "glossary", "styleguide")
_SETTING_CHOICES = {
    "blocked_mode": ("queue", "dispute"),
    "review_pass_stage": (3, 5),
    "review_block_on": ("error", "warn", "info"),
    "writeback_mode": ("mirror", "patch"),
    "writeback_min_stage": (1, 3, 5),
    "writeback_placeholder_mode": ("safe", "strict", "off"),
    "hub_permission_mode": ("strict", "balanced", "autonomous"),
}
_SECRET_KEYS = {
    "apikey", "authorization", "proxyauthorization", "cookie", "setcookie", "credential",
    "credentials", "password", "passwd", "secret", "token", "accesstoken", "refreshtoken",
    "clientsecret", "privatekey",
}


def _path(value: Path | None) -> Path:
    return value.expanduser() if value is not None else default_state_dir() / "settings.json"


def _output(result: dict, as_json: bool, *, code: int = 0) -> None:
    if as_json:
        _emit(result, True)
    elif code:
        typer.echo(result["error"], err=True)
    else:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    if code:
        raise typer.Exit(code)


def _error(message: str, as_json: bool, code: int = 2) -> None:
    _output({"ok": False, "error": message}, as_json, code=code)


def _base_url(value: str) -> str:
    url = value.strip()
    try:
        parts = urlsplit(url)
        port = parts.port
        if (parts.scheme in ("http", "https") and parts.hostname and parts.username is None
                and parts.password is None and "?" not in url and "#" not in url
                and not any(c.isspace() or ord(c) < 32 for c in url) and "\\" not in url
                and (port is None or port > 0) and redact(url) == url):
            return url
    except ValueError:
        pass
    raise ValueError("--base-url 必须是无凭据、查询参数和片段的 HTTP(S) 地址")


@settings_app.command()
def init(
    out: Annotated[Path | None, typer.Option("--out", help="输出路径，默认状态目录下的 settings.json")] = None,
    project_id: Annotated[str, typer.Option("--project-id", help="ParaTranz 项目编号，0 表示未配置")] = "0",
    base_url: Annotated[str, typer.Option("--base-url", help="ParaTranz API 地址")] = _DEFAULT_BASE_URL,
    force: Annotated[bool, typer.Option("--force", help="替换已有文件并保留旧版备份")] = False,
    as_json: Json = False,
) -> None:
    """生成不含凭据的设置文件。"""
    try:
        pid = int(project_id)
        if pid < 0:
            raise ValueError("项目编号不能为负数")
    except ValueError:
        _error("--project-id 必须是非负整数", as_json)
        return
    try:
        url = _base_url(base_url)
    except ValueError as exc:
        _error(str(exc), as_json)
        return
    if any(secret in url for secret in _secrets()):
        _error("--base-url 不能包含已配置的凭据", as_json)
        return
    try:
        path = _path(out)
        if not force and (path.exists() or path.is_symlink()):
            _error("目标文件已存在，加 --force 才能替换", as_json)
            return
        settings = RuntimeSettings(project_id=pid, base_url=url)
        # save() 是合并更新，会读入环境凭据及旧设置。初始化只落盘新模型。
        SettingsStore(path)._persist(settings)
    except CLI_EXIT_EXCEPTIONS:
        raise
    except (OSError, RuntimeError, ValueError):
        _error("无法写入设置文件，请检查输出路径和权限", as_json, code=1)
        return
    _output({"ok": True, "path": _safe_text(str(path), _secrets()), "project_id": pid}, as_json)


def _load(config: Path | None) -> tuple[Path, RuntimeSettings]:
    path = _path(config)
    return path, SettingsStore(path, readonly=True).load()


def _secrets(settings: RuntimeSettings | None = None) -> list[str]:
    values = [os.getenv(k, "") for k in _ENV_KEYS]
    if settings is not None:
        values.extend((settings.token, settings.llm_key))
        for provider in settings.providers:
            values.extend((provider.api_key, provider.proxy, *provider.headers.values()))
    return sorted({value for value in values if value}, key=len, reverse=True)


def _safe_text(value: str, secrets: list[str]) -> str:
    if secrets:
        value = re.sub("|".join(map(re.escape, secrets)), _MASK, value)
    return redact(value)


def _safe_url(value: str) -> str:
    try:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return _MASK if value else ""
        return urlunsplit((parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, "", ""))
    except ValueError:
        return _MASK


def _safe_settings(settings: RuntimeSettings, secrets: list[str]) -> dict:
    view = settings.masked()
    for provider in view["providers"]:
        provider["proxy"] = _MASK if provider["proxy"] else ""
        provider["headers"] = {key: _MASK if value else "" for key, value in provider["headers"].items()}
        provider["masked_key"] = _MASK if provider["has_key"] else ""

    def clean(value: Any, key: str = "") -> Any:
        name = re.sub(r"[^a-z0-9]", "", key.lower())
        if name in _SECRET_KEYS or name in {"llmkey", "maskedkey"}:
            return _MASK if value else ""
        if isinstance(value, dict):
            return {_safe_text(k, secrets): clean(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        if isinstance(value, str):
            if key in {"base_url", "llm_base_url"}:
                value = _safe_url(value)
            return _safe_text(value, secrets)
        return value

    return clean(view)


@settings_app.command()
def show(config: Config = None, as_json: Json = False) -> None:
    """只读显示脱敏后的设置。"""
    try:
        path, settings = _load(config)
        secrets = _secrets(settings)
        view = _safe_settings(settings, secrets)
    except FileNotFoundError:
        _error("设置文件不存在，请检查 --config 或先运行 ptz settings init", as_json)
        return
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError, IndexError):
        _error("无法读取设置文件，请检查 JSON 格式与配置字段", as_json)
        return
    _output({"ok": True, "path": _safe_text(str(path), secrets), "settings": view}, as_json)


def _json_object(pairs: list[tuple[str, Any]]) -> dict:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("JSON 不允许重复键")
    return data


def _invalid_constant(_: str) -> None:
    raise ValueError("JSON 不允许非有限数值")


def _json_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        _invalid_constant(raw)
    return value


def _reject_unknown(data: Any, schema: type[BaseModel]) -> None:
    if isinstance(data, dict) and data.keys() - schema.model_fields.keys():
        raise ValueError("未知设置字段")


def _validate_settings(data: Any, base_dir: Path) -> RuntimeSettings:
    if not isinstance(data, dict):
        raise TypeError("设置必须是 JSON 对象")
    # RuntimeSettings 的共享加载兼容旧文件。此处单独检查固定结构，保留扩展字典的任意键。
    _reject_unknown(data, RuntimeSettings)
    _reject_unknown(data.get("routing"), RoutingCfg)
    _reject_unknown(data.get("prompts"), PromptCfg)
    providers = data.get("providers")
    if isinstance(providers, list):
        for item in providers:
            _reject_unknown(item, ProviderCfg)
            if isinstance(item, dict) and isinstance(item.get("models"), list):
                for model in item["models"]:
                    _reject_unknown(model, ModelCfg)

    settings = RuntimeSettings.model_validate(data, strict=True)
    if settings.project_id < 0:
        raise ValueError("项目编号不能为负数")
    _base_url(settings.base_url)
    if settings.llm_base_url:
        _base_url(settings.llm_base_url)
    for provider in settings.providers:
        if provider.base_url:
            _base_url(provider.base_url)
    if any(getattr(settings, name) not in choices for name, choices in _SETTING_CHOICES.items()):
        raise ValueError("设置字段包含不支持的取值")
    normalize_reasoning_effort(settings.routing.default_effort)
    for effort in settings.routing.effort_by_tool.values():
        normalize_reasoning_effort(effort)
    settings.to_agent_config(base_dir)
    return settings


def _routes(settings: RuntimeSettings, secrets: list[str]) -> list[dict]:
    routes = []
    for slot in _ROUTE_SLOTS:
        got, reason = settings.resolve_reason(slot)
        configured = settings.routing.by_tool.get(slot) or settings.routing.default
        routes.append({
            "slot": slot,
            "ok": got is not None,
            "reason": reason,
            "configured": _safe_text(configured, secrets),
            "resolved": _safe_text(join_ref(got[0].id, got[1].id), secrets) if got else None,
        })
    return routes


@settings_app.command()
def validate(config: Config = None, as_json: Json = False) -> None:
    """验证磁盘上的设置格式，并离线检查模型路由。"""
    try:
        path = _path(config)
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_json_object,
                          parse_float=_json_float, parse_constant=_invalid_constant)
    except FileNotFoundError:
        _error("设置文件不存在，请检查 --config 或先运行 ptz settings init", as_json)
        return
    except (OSError, ValueError, RuntimeError):
        _error("无法读取设置文件，请检查文件权限和 JSON 格式", as_json)
        return
    try:
        settings = _validate_settings(data, path.parent)
    except (TypeError, ValueError, OSError, RuntimeError):
        # Pydantic 错误可能包含原始键名和值。仅返回固定文本。
        _error("设置校验失败，请检查 JSON 对象、未知键和字段取值", as_json)
        return
    secrets = _secrets(settings)
    _output({
        "ok": True,
        "path": _safe_text(str(path), secrets),
        "project_id": settings.project_id,
        "providers_count": len(settings.providers),
        "routes": _routes(settings, secrets),
    }, as_json)
