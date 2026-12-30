"""环境配置（.env / 环境变量）。业务阈值存于 app_config 表，不在此硬编码为逻辑常量。"""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_port: int = Field(default=8890, alias="APP_PORT")
    app_host: str = Field(default="127.0.0.1", alias="APP_HOST")
    db_path: str = Field(default="./data/polymarket.db", alias="DB_PATH")
    ui_access_token: str = Field(default="", alias="UI_ACCESS_TOKEN")

    allow_live_trading: bool = Field(default=False, alias="ALLOW_LIVE_TRADING")
    a09_verified: bool = Field(default=False, alias="A09_ORDER_IDENTITY_VERIFIED")
    # 人工准入标志（Phase 0/1 验收与用户明确批准后由用户在 .env 显式设置，默认 false）
    live_manual_approval: bool = Field(default=False, alias="LIVE_MANUAL_APPROVAL")
    live_automated_approval: bool = Field(default=False, alias="LIVE_AUTOMATED_APPROVAL")

    poly_private_key: str = Field(default="", alias="POLY_PRIVATE_KEY")
    poly_private_key_file: str = Field(default="", alias="POLY_PRIVATE_KEY_FILE")
    poly_funder_address: str = Field(default="", alias="POLY_FUNDER_ADDRESS")
    poly_signature_type: int | None = Field(default=None, alias="POLY_SIGNATURE_TYPE")

    http_proxy: str = Field(default="", alias="HTTP_PROXY")
    https_proxy: str = Field(default="", alias="HTTPS_PROXY")
    polymarket_gamma_url: str = Field(default="https://gamma-api.polymarket.com", alias="POLYMARKET_GAMMA_URL")
    polymarket_clob_url: str = Field(default="https://clob.polymarket.com", alias="POLYMARKET_CLOB_URL")
    polymarket_data_url: str = Field(default="https://data-api.polymarket.com", alias="POLYMARKET_DATA_URL")
    external_timeout_sec: float = Field(default=20.0, alias="EXTERNAL_TIMEOUT_SEC")
    submit_timeout_sec: float = Field(default=30.0, alias="SUBMIT_TIMEOUT_SEC")

    deepseek_api_key: str = Field(default="", alias="DEEPSEEK_API_KEY")
    deepseek_base_url: str = Field(default="https://api.deepseek.com", alias="DEEPSEEK_BASE_URL")
    deepseek_model: str = Field(default="deepseek-flash", alias="DEEPSEEK_MODEL")

    scheduler_lock_ttl_sec: int = Field(default=30, alias="SCHEDULER_LOCK_TTL_SEC")
    scheduler_heartbeat_sec: int = Field(default=10, alias="SCHEDULER_HEARTBEAT_SEC")
    scheduler_enabled: bool = Field(default=True, alias="SCHEDULER_ENABLED")
    archive_enabled: bool = Field(default=False, alias="ARCHIVE_ENABLED")

    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @field_validator("poly_signature_type", mode="before")
    @classmethod
    def _empty_sig_type_to_none(cls, v):
        if v is None or (isinstance(v, str) and v.strip() == ""):
            return None
        return v

    @property
    def proxy_url(self) -> str | None:
        return self.https_proxy or self.http_proxy or None

    @property
    def resolved_private_key(self) -> str | None:
        if self.poly_private_key:
            return self.poly_private_key.strip()
        if self.poly_private_key_file:
            p = Path(self.poly_private_key_file)
            if p.exists():
                return p.read_text(encoding="utf-8").strip()
        return None


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}
