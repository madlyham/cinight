from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Core & network
    cinight_bind_host: str = "127.0.0.1"
    cinight_port: int = 8088
    cinight_db_path: str = "./data/cinight.db"
    backup_dir: str = "./data/backups"
    cookie_secure: bool = False
    session_secret: str = ""
    tz: str = "Asia/Bangkok"

    # External LLM APIs & OmniRouter
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    gemini_fallback_model: str = "gemini-2.5-flash-lite"

    aws_region: str = "ap-southeast-2"
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    aws_session_token: str = ""
    bedrock_use_default_credentials: bool = False
    bedrock_model_id: str = "global.moonshotai.kimi-k3"
    bedrock_fallback_model_id: str = "qwen.qwen3-235b-a22b-2507-v1:0"
    bedrock_max_tokens: int = 1536

    openai_compat_base_url: str = ""
    openai_compat_api_key: str = ""
    openai_compat_model: str = ""

    llm_temp_cooldown_seconds: int = 60
    llm_rate_limit_cooldown_seconds: int = 120
    gemini_timeout_seconds: int = 18
    llm_slot_timeout_seconds: int = 45

    # Metadata & Trope APIs
    tmdb_api_read_token: str = ""
    dtdd_api_key: str = ""

    # Local media stack
    jellyfin_url: str = "http://jellyfin:8096"
    jellyfin_api_key: str = ""
    radarr_url: str = "http://radarr:7878"
    radarr_api_key: str = ""
    radarr_quality_profile_id: int = 4
    radarr_root_folder: str = "/data/movies"
    sonarr_url: str = "http://sonarr:8989"
    sonarr_api_key: str = ""
    sonarr_quality_profile_id: int = 4
    sonarr_root_folder: str = "/data/tv"

    # Guardrails
    min_free_disk_gb: int = 50
    finale_buffer_days: int = 2
    daily_chat_limit: int = 25
    global_daily_chat_limit: int = 120
    max_pending_requests_per_user: int = 5
    max_watchlist_requests_per_user: int = 20
    enable_background_tasks: bool = True

    @field_validator("session_secret")
    @classmethod
    def validate_session_secret(cls, v: str) -> str:
        if not v or len(v.strip()) < 32:
            raise ValueError("SESSION_SECRET must be set and at least 32 characters long")
        return v.strip()

    @property
    def zoneinfo(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    def local_today_str(self) -> str:
        return datetime.now(self.zoneinfo).date().isoformat()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
