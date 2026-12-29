"""Settings: secrets from the environment, behaviour from config.yaml."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Secrets(BaseSettings):
    """Credentials and switches. Everything else lives in config.yaml."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: SecretStr | None = None
    database_url: SecretStr | None = None

    gorgias_domain: str | None = None
    gorgias_email: str | None = None
    gorgias_api_key: SecretStr | None = None

    shopify_store: str | None = None
    shopify_access_token: SecretStr | None = None

    fedex_client_id: str | None = None
    fedex_client_secret: SecretStr | None = None

    floship_api_key: SecretStr | None = None
    serpapi_api_key: SecretStr | None = None

    clickup_api_token: SecretStr | None = None
    clickup_workspace_id: str | None = None
    clickup_channel_id: str | None = None

    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str | None = None

    webhook_secret: SecretStr | None = None
    dry_run: bool = True
    log_level: str = "INFO"
    log_format: str = "console"


class Models(BaseModel):
    intent: str = "gpt-4.1"
    planner: str = "gpt-5.5"
    writer: str = "gpt-5.5"
    evaluator: str = "gpt-4.1-mini"
    fit_extractor: str = "gpt-4.1"
    lesson_checker: str = "gpt-5.5"
    embedding: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536


class Brand(BaseModel):
    name: str = "the store"
    timezone: str = "America/Los_Angeles"
    signature: str = "Customer Support Team"
    tracking_url_template: str = "https://www.fedex.com/fedextrack/?trknbr={tracking_number}"


class Helpdesk(BaseModel):
    """Who the agent replies as, and how to tell team messages from customer messages."""

    agent_user_id: int | None = None
    agent_name: str = "Virtual Assistant"
    from_address: str | None = None
    team_email_domains: list[str] = Field(default_factory=list)
    ignored_channels: list[str] = Field(default_factory=lambda: ["instagram-direct-message"])
    handoff_message: str = (
        "Hi {first_name},\n\nThanks for reaching out. I'm connecting you with our support "
        "team, and you can expect a reply within 2 business days.\n\nBest regards,\n{signature}"
    )
    handoff_marker: str = "within 2 business days"
    auto_reply_markers: list[str] = Field(
        default_factory=lambda: ["thanks for your patience", "this is an automated"]
    )


class Safety(BaseModel):
    allowed_link_domains: list[str] = Field(default_factory=lambda: ["fedex.com"])
    escalate_on_injection: bool = True
    max_concurrent_tickets: int = 4
    webhook_requests_per_minute: int = 120
    webhook_max_body_bytes: int = 256_000
    helpdesk_requests_per_20s: int = 60


class Retrieval(BaseModel):
    sop_k: int = 4
    kb_k: int = 4
    past_ticket_k: int = 3
    lesson_k: int = 3
    min_similarity: float = 0.3


class Thresholds(BaseModel):
    intent_min_confidence: float = 0.7
    max_rewrites: int = 1
    planner_max_tool_rounds: int = 4


class Learning(BaseModel):
    lookback_hours: int = 72
    min_draft_age_hours: int = 6


class AppConfig(BaseModel):
    brand: Brand = Field(default_factory=Brand)
    helpdesk: Helpdesk = Field(default_factory=Helpdesk)
    safety: Safety = Field(default_factory=Safety)
    models: Models = Field(default_factory=Models)
    retrieval: Retrieval = Field(default_factory=Retrieval)
    thresholds: Thresholds = Field(default_factory=Thresholds)
    learning: Learning = Field(default_factory=Learning)
    escalation_tag: str = "needs-human"
    handled_tag: str = "ai-handled"


class Settings(BaseModel):
    secrets: Secrets
    app: AppConfig


def load_app_config(path: Path | None = None) -> AppConfig:
    path = path or PROJECT_ROOT / "config.yaml"
    if not path.exists():
        return AppConfig()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AppConfig.model_validate(data)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(secrets=Secrets(), app=load_app_config())


class ConfigError(RuntimeError):
    """A required setting is missing."""


def require(value: SecretStr | str | None, name: str) -> str:
    """Return a configured value or fail with the env var to set."""
    if value is None or value == "":
        raise ConfigError(f"{name} is not set. Add it to your .env file.")
    return value.get_secret_value() if isinstance(value, SecretStr) else value
