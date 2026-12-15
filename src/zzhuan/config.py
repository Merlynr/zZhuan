from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, model_validator

from zzhuan.delivery import RetryPolicy, TelegramTarget, WebhookTarget

DEFAULT_ALLOWED_EVENT_FIELDS = [
    "id", "source", "source_event_id", "event_type", "occurred_at", "summary", "level",
]

if TYPE_CHECKING:
    from zzhuan.ai import ModelAliasConfig


class SourceCredential(BaseModel):
    """Application or source credential with explicit read/write permissions."""

    name: str
    token: str | None = None
    token_env: str | None = None
    allowed_write_sources: list[str] = Field(default_factory=list)
    allowed_read_sources: list[str] = Field(default_factory=list)
    scopes: list[str] = Field(default_factory=lambda: ["events:write", "events:read"])
    allowed_privacy_levels: list[str] = Field(default_factory=lambda: ["public", "internal", "personal"])
    allowed_event_fields: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_EVENT_FIELDS))
    minimum_write_privacy_level: str = Field(default="personal", pattern="^(public|internal|personal|sensitive|secret)$")

    def resolved_token(self) -> str | None:
        if self.token:
            return self.token
        if self.token_env:
            return os.environ.get(self.token_env) or None
        return None


class ForwardRule(BaseModel):
    """Rule matching incoming events to downstream delivery targets."""

    name: str
    sources: list[str] = Field(default_factory=lambda: ["*"])
    event_types: list[str] = Field(default_factory=lambda: ["*"])
    levels: list[str] = Field(default_factory=lambda: ["*"])
    target_type: str = "webhook"
    target_name: str
    mode: str = Field(default="instant", pattern="^(instant|digest)$")
    digest_window_seconds: int = Field(default=3600, ge=60, le=86400)

    def matches(self, source: str, event_type: str, level: str) -> bool:
        return (
            ("*" in self.sources or source in self.sources)
            and ("*" in self.event_types or event_type in self.event_types)
            and ("*" in self.levels or level in self.levels)
        )


class UpstreamSyncConfig(BaseModel):
    """Configuration for a polled upstream source adapter."""

    enabled: bool = False
    base_url: str = ""
    token: str | None = None
    token_env: str | None = None
    access_client_id_env: str | None = None
    access_client_secret_env: str | None = None
    interval_seconds: float = Field(default=60.0, gt=0.0)
    quest_path: str = "/api/quests"

    def resolved_token(self) -> str | None:
        if self.token:
            return self.token
        if self.token_env:
            return os.environ.get(self.token_env)
        return None

    def resolved_access_client_id(self) -> str | None:
        return os.environ.get(self.access_client_id_env) if self.access_client_id_env else None

    def resolved_access_client_secret(self) -> str | None:
        return os.environ.get(self.access_client_secret_env) if self.access_client_secret_env else None


class NowledgeMemConfig(BaseModel):
    """Configuration for Nowledge Mem upstream client."""

    base_url: str = ""
    token: str | None = None
    token_env: str | None = None
    default_space: str | None = None
    timeout_seconds: float = Field(default=10.0, gt=0.0)
    sync_enabled: bool = True
    sync_interval_seconds: float = Field(default=300.0, gt=0.0)
    sync_memories: bool = True
    sync_threads: bool = True
    sync_working_memory: bool = True
    auto_distill_reviews: bool = True
    min_importance: float = Field(default=0.0, ge=0.0, le=1.0)
    push_min_importance: float = Field(default=0.7, ge=0.0, le=1.0)
    sync_unit_types: list[str] = Field(default_factory=list)

    def resolved_token(self) -> str | None:
        if self.token:
            return self.token
        if self.token_env:
            return os.environ.get(self.token_env)
        return None


class ExternalMcpServer(BaseModel):
    """Configuration for an external MCP server."""

    name: str
    url: str
    token: str | None = None
    token_env: str | None = None
    allowed_tools: list[str] = Field(default_factory=list)
    read_tools: list[str] | None = None
    write_tools: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_tool_scopes(self):
        if self.read_tools is None:
            self.read_tools = [tool for tool in self.allowed_tools if tool not in self.write_tools]
        if not set(self.read_tools + self.write_tools) <= set(self.allowed_tools):
            raise ValueError("read_tools and write_tools must be subsets of allowed_tools")
        return self

    def resolved_token(self) -> str | None:
        if self.token:
            return self.token
        if self.token_env:
            return os.environ.get(self.token_env)
        return None


class InboundWebhookConfig(BaseModel):
    """Trusted webhook source, environment-backed signing key, and field map."""

    name: str = Field(min_length=1, max_length=100)
    source: str = Field(min_length=1, max_length=128)
    secret_env: str = Field(min_length=1, max_length=200)
    field_paths: dict[str, str] = Field(default_factory=dict)
    defaults: dict[str, Any] = Field(default_factory=dict)
    max_skew_seconds: int = Field(default=300, ge=1, le=3600)

    def resolved_secret(self) -> str | None:
        return os.environ.get(self.secret_env)


class DataRule(BaseModel):
    """Deterministic event governance rule evaluated before persistence."""

    name: str
    sources: list[str] = Field(default_factory=lambda: ["*"])
    event_types: list[str] = Field(default_factory=lambda: ["*"])
    levels: list[str] = Field(default_factory=lambda: ["*"])
    action: str = Field(default="retain", pattern="^(retain|drop|tag)$")
    tags: list[str] = Field(default_factory=list)
    retention_class: str | None = Field(default=None, pattern="^(ephemeral|short|standard|important|archive)$")
    privacy_level: str | None = Field(default=None, pattern="^(public|internal|personal|sensitive|secret)$")
    cooldown_seconds: int = Field(default=0, ge=0, le=604800)

    def matches(self, event: Any) -> bool:
        return (("*" in self.sources or event.source in self.sources)
                and ("*" in self.event_types or event.event_type in self.event_types)
                and ("*" in self.levels or event.level in self.levels))


class Settings(BaseModel):
    """Hub runtime configuration loaded from TOML and environment variables."""

    timezone: str = "Asia/Shanghai"
    db_path: str = "./data/zzhuan.db"
    retention_days: int = Field(default=90, ge=0)
    backup_dir: str = "./backups"
    credentials: list[SourceCredential] = Field(default_factory=list)
    forward_rules: list[ForwardRule] = Field(default_factory=list)
    data_rules: list[DataRule] = Field(default_factory=list)
    max_event_hops: int = Field(default=4, ge=1, le=8)
    prune_interval_seconds: int = Field(default=3600, ge=60)
    telegram_bots: list[TelegramTarget] = Field(default_factory=list)
    webhook_targets: list[WebhookTarget] = Field(default_factory=list)
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    stock_web: UpstreamSyncConfig = Field(default_factory=UpstreamSyncConfig)
    helloman: UpstreamSyncConfig = Field(default_factory=UpstreamSyncConfig)
    nowledge_mem: NowledgeMemConfig = Field(default_factory=NowledgeMemConfig)
    external_mcp_servers: list[ExternalMcpServer] = Field(default_factory=list)
    inbound_webhooks: list[InboundWebhookConfig] = Field(default_factory=list)
    ai_models: list[ModelAliasConfig] = Field(default_factory=list)
    enable_background_workers: bool = False

    @classmethod
    def _ensure_model_built(cls) -> None:
        if not cls.__pydantic_complete__:
            from zzhuan.ai import ModelAliasConfig

            cls.model_rebuild(_types_namespace={"ModelAliasConfig": ModelAliasConfig})

    def __init__(self, /, **data: Any) -> None:
        type(self)._ensure_model_built()
        super().__init__(**data)

    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Settings:
        cls._ensure_model_built()
        return super().model_validate(obj, **kwargs)

    @classmethod
    def model_validate_json(cls, json_data: str | bytes | bytearray, **kwargs: Any) -> Settings:
        cls._ensure_model_built()
        return super().model_validate_json(json_data, **kwargs)

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def match_forward_rules(self, source: str, event_type: str, level: str) -> list[ForwardRule]:
        return [r for r in self.forward_rules if r.matches(source, event_type, level)]


def __getattr__(name: str) -> Any:
    if name == "ModelAliasConfig":
        from zzhuan.ai import ModelAliasConfig

        Settings.model_rebuild(_types_namespace={"ModelAliasConfig": ModelAliasConfig})
        globals()["ModelAliasConfig"] = ModelAliasConfig
        return ModelAliasConfig
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def load_settings(config_path: str | Path | None = None) -> Settings:
    path_str = str(config_path) if config_path is not None else os.environ.get("ZZHUAN_CONFIG_PATH")
    data: dict = {}
    if path_str:
        path = Path(path_str)
        if path.exists():
            with path.open("rb") as f:
                data = tomllib.load(f)

    if env_db := os.environ.get("ZZHUAN_DB_PATH"):
        data["db_path"] = env_db
    if env_tz := os.environ.get("ZZHUAN_TIMEZONE"):
        data["timezone"] = env_tz
    if env_retention := os.environ.get("ZZHUAN_RETENTION_DAYS"):
        data["retention_days"] = int(env_retention)
    if env_backup_dir := os.environ.get("ZZHUAN_BACKUP_DIR"):
        data["backup_dir"] = env_backup_dir
    if env_workers := os.environ.get("ZZHUAN_ENABLE_BACKGROUND_WORKERS"):
        data["enable_background_workers"] = env_workers.strip().lower() in {"1", "true", "yes", "on"}

    settings = Settings.model_validate(data)
    # Validate timezone early on startup.
    _ = settings.zone
    return settings
