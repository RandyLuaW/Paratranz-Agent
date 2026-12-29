"""CLI 共享配置、客户端、存储与输出。"""
from __future__ import annotations

import json as _json
from contextlib import contextmanager
from functools import cached_property
from pathlib import Path
from uuid import uuid4

import typer
import yaml
from rich.console import Console
from rich.panel import Panel

from .client import ParaTranzClient
from .config import DEFAULT_CONFIG, AgentConfig, default_state_dir, load_config
from .llm import Usage, build_llm
from .project_memory import ProjectMemory
from .server.redact import redact
from .server.settings import SettingsStore
from .store import Store

console = Console()

try:
    from click.exceptions import Exit as _ClickExit

    CLI_EXIT_EXCEPTIONS: tuple[type[BaseException], ...] = (typer.Exit, _ClickExit)
except ImportError:
    CLI_EXIT_EXCEPTIONS = (typer.Exit,)


def config_source(config_path: str | None) -> Path:
    if config_path is not None:
        return Path(config_path).resolve()
    shared = default_state_dir() / "settings.json"
    return shared if shared.exists() else Path(DEFAULT_CONFIG).resolve()


# --------------------------------------------------------------------- 上下文
class Ctx:
    def __init__(self, config_path: str | None, force_mock: bool = False):
        self.mock = force_mock
        self.source = config_source(config_path)
        self.settings_store = None
        self.settings = None
        self._runtime = None
        try:
            if self.source.suffix.lower() == ".json":
                self.settings_store = SettingsStore(self.source, readonly=True)
                self.settings = self.settings_store.load()
                state = self.source.parent
                if force_mock:
                    state = state / "mock"
                self.cfg = self.settings.to_agent_config(state)
            else:
                self.cfg = load_config(self.source)
        except FileNotFoundError:
            if not force_mock or config_path is not None or self.settings_store is not None:
                raise
            # mock 模式允许没有配置文件，用默认值演示
            self.cfg = AgentConfig.model_validate({}).resolve()
        self._client: ParaTranzClient | None = None
        self._store: Store | None = None
        self.read_only = False

    @cached_property
    def llm(self):
        return self.llm_for("")

    @cached_property
    def legacy_llm(self):
        return build_llm(self.cfg.llm)

    def legacy_usage(self) -> dict:
        llm = self.__dict__.get("legacy_llm")
        return (llm.usage if llm is not None else Usage()).as_dict()

    @property
    def runtime(self):
        if self._runtime is None:
            from .server.tools import AppContext

            self._runtime = AppContext(self.settings_store, self.cfg.state_location, mock=self.mock)
            self._runtime.usage.pricing.update(self.settings.pricing_overrides)
        return self._runtime

    def llm_for(self, task: str):
        if self.settings is not None:
            return self.runtime.llm_for(task)
        return self.legacy_llm

    def redact(self, message: str) -> str:
        secrets = [self.cfg.api.token, self.cfg.llm.api_key]
        if self.settings is not None:
            secrets.append(self.settings.llm_key)
            for p in self.settings.providers:
                secrets.extend((p.api_key, p.proxy, *p.headers.values()))
        return redact(message, secrets)

    @contextmanager
    def model_job(self, task: str, job_id: str = ""):
        """给共用账本、用量库和预算检查提供同一个任务编号。"""
        from .server.jobs import current_job

        job_id = job_id or uuid4().hex[:12]
        token = current_job.set((job_id, task))
        try:
            yield job_id
        finally:
            current_job.reset(token)

    def check_budget(self, job_id: str, task: str) -> None:
        if self.settings is not None:
            from .server.jobs import Job
            from .server.tools import budget_guard

            budget_guard(self.runtime, Job(job_id, task, {}, origin="cli"), None)

    @contextmanager
    def model_step(self, task: str):
        with self.model_job(task) as job_id:
            self.check_budget(job_id, task)
            yield job_id

    def project_memory(self) -> ProjectMemory:
        project = self.client.project_id if self.mock else self.cfg.project.id
        if project <= 0:
            raise ValueError("请先配置项目 ID")
        return ProjectMemory(self.cfg.state_location, project, self.source)

    def model_route(self, task: str) -> str:
        if self.settings is None:
            return self.cfg.llm.model
        from .server.settings import join_ref

        chain = self.settings.chain_for(task)
        return " → ".join(join_ref(p.id, m.id) for p, m in chain[:4]) or "未配置"

    def pipeline(self, kind: str, cls, *, job_id: str = "", **kwargs):
        if self.settings is None:
            return cls(self.client, self.cfg, self.store, self.llm, **kwargs)
        from .server.tools import pipeline_options

        llm = self.llm_for(kind)
        opts = pipeline_options(self.runtime, kind, job_id=job_id)
        return cls(self.client, self.runtime.cfg_for(kind), self.store, llm, **(opts | kwargs))

    def run_limit(self, limit: int | None) -> int | None:
        return self.settings.per_run_limit if self.settings is not None and limit is None else limit

    @property
    def client(self) -> ParaTranzClient:
        if self._client is None:
            if self.mock:
                from .fake import FakeParaTranz

                fake = FakeParaTranz(
                    persist_path=str(self.cfg.state_location / "fake_platform.json")
                )
                if self.read_only:
                    fake.persist_path = None
                self._client = fake.client()
                return self._client
            if not self.cfg.api.token:
                console.print(
                    Panel(
                        "缺少 API Token。\n\n"
                        "1. 打开 https://paratranz.cn/users/my 的「设置」标签页生成 Token\n"
                        "2. 设环境变量 [bold]PTZ_API_TOKEN[/bold]，或写进 .env\n\n"
                        "离线自测可用 [bold]--mock[/bold]（不发真实请求）。",
                        title="[red]未配置 Token",
                        border_style="red",
                    )
                )
                raise typer.Exit(2)
            if not self.cfg.project.id:
                console.print("[red]缺少项目 ID[/red]，请检查共享设置或 YAML 配置")
                raise typer.Exit(2)
            self._client = ParaTranzClient(
                token=self.cfg.api.token,
                project_id=self.cfg.project.id,
                base_url=self.cfg.api.base_url,
                rate_limit_per_min=self.cfg.api.rate_limit_per_min,
                timeout=self.cfg.api.timeout,
            )
        return self._client

    @property
    def store(self) -> Store:
        if self._store is None:
            from .server.jobs import current_job

            self._store = Store(self.cfg.state_path / "agent.db")
            self._store.set_job_provider(lambda: current_job.get()[0])
        return self._store

    def close(self) -> None:
        if self._client:
            self._client.close()
        if self._store:
            self._store.close()
        if self._runtime:
            self._runtime.close()
        close = getattr(self.__dict__.get("legacy_llm"), "close", None)
        if close is not None:
            close()


def _ctx(config: str | None, mock: bool, *, as_json: bool = False, platform: bool = True) -> Ctx:
    try:
        ctx = Ctx(config, force_mock=mock)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        msg = ("配置文件不存在，请在 WebUI 保存设置或运行 ptz init"
               if isinstance(exc, FileNotFoundError) else "请检查配置文件和环境变量")
        if as_json:
            _emit({"ok": False, "error": msg}, True)
        else:
            console.print(msg, style="red")
        raise typer.Exit(2) from exc
    if as_json and platform and not mock and (not ctx.cfg.api.token or not ctx.cfg.project.id):
        _emit({"ok": False, "error": "缺少 API Token 或 project.id"}, True)
        raise typer.Exit(2)
    return ctx


def _emit(data: dict, as_json: bool) -> None:
    if as_json:
        typer.echo(_json.dumps(data, ensure_ascii=False, default=str), color=False)
