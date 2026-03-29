"""
Конфигурация через переменные окружения.
Pydantic-settings автоматически читает .env файл и env vars.
"""

from typing import List

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Redis
    redis_url: str = "redis://localhost:6379/0"
    cache_ttl_seconds: int = 300

    # Model
    model_path: str = "models/model.onnx"

    # API Security — stored as comma-separated str, parsed via properties
    allowed_api_keys: str = ""
    cors_origins: str = "*"

    # App
    debug: bool = False
    log_level: str = "info"
    port: int = 8000
    workers: int = 4

    @property
    def allowed_api_keys_list(self) -> List[str]:
        if not self.allowed_api_keys:
            return []
        return [k.strip() for k in self.allowed_api_keys.split(",") if k.strip()]

    @property
    def cors_origins_list(self) -> List[str]:
        if not self.cors_origins:
            return ["*"]
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]
