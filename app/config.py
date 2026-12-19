"""Configuration loader for environment secrets and fixed safety rules."""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # QwenCloud / DashScope
    dashscope_api_key: str = ""
    qwen_base_url: str = "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    qwen_writer_model: str = "qwen-flash"
    qwen_copilot_model: str = "qwen-plus"
    qwen_tts_model: str = "qwen-audio-3.1-tts-flash"
    qwen_asr_model: str = "qwen3-asr-flash-realtime"

    # Optional Nosana self-hosted open Qwen writer (manual demo only)
    use_nosana_writer: bool = False
    nosana_endpoint: str = ""
    nosana_api_key: str = ""
    nosana_model: str = "Qwen/Qwen2.5-7B-Instruct"

    # Daytona sandboxes
    daytona_api_key: str = ""
    daytona_url: str = "https://app.daytona.io/api"
    daytona_default_cpu: int = 1
    daytona_default_memory_gib: int = 1
    daytona_auto_stop_minutes: int = 5

    # Telegram Bot API
    telegram_bot_token: str = ""
    telegram_bot_username: str = ""
    telegram_webhook_secret: str = ""
    telegram_duty_officer_chat_id: str = ""

    # Singapore Gov APIs
    data_gov_sg_api_key: str = ""
    onemap_email: str = ""
    onemap_password: str = ""

    # App settings
    database_url: str = f"sqlite:///{BASE_DIR / 'heatwave.db'}"
    rules_config_path: str = str(BASE_DIR / "config" / "rules.yaml")
    api_base_url: str = "http://localhost:8000"
    scheduler_enabled: bool = True
    demo_mode: bool = True

    def is_qwen_configured(self) -> bool:
        return bool(self.dashscope_api_key and not self.dashscope_api_key.startswith("paste-"))

    def is_daytona_configured(self) -> bool:
        return bool(self.daytona_api_key and not self.daytona_api_key.startswith("paste-"))

    def is_nosana_configured(self) -> bool:
        return bool(self.nosana_endpoint and self.nosana_endpoint.startswith("http"))

    def is_telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and ":" in self.telegram_bot_token)

    def is_onemap_configured(self) -> bool:
        return bool(self.onemap_email and self.onemap_password)

    def is_token_plan_key(self) -> bool:
        return self.dashscope_api_key.startswith("sk-sp-") or "token-plan" in self.qwen_base_url


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_rules(path: str | Path | None = None) -> dict[str, Any]:
    rules_path = Path(path or get_settings().rules_config_path)
    if not rules_path.is_absolute():
        rules_path = BASE_DIR / rules_path
    with rules_path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


@lru_cache
def get_rules() -> dict[str, Any]:
    return load_rules()
