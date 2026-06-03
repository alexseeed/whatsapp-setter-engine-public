from __future__ import annotations

import json
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_SETTER_MAP = {
    "user_REPLACE_ME_SETTER_1": {"name": "Casey Setter", "calendar_id": "setter-1@example.com"},
    "user_REPLACE_ME_SETTER_2": {"name": "Jordan Setter", "calendar_id": "setter-2@example.com"},
}

DEFAULT_OWNER_MAP = {
    "setter-1@example.com": {
        "display_name": "Casey Setter",
        "close_sender_name": "Casey Setter",
        "close_sender_email": "setter-1@example.com",
        "close_sender_account_id": "emailacct_REPLACE_ME_1",
    },
    "setter-2@example.com": {
        "display_name": "Jordan Setter",
        "close_sender_name": "Jordan Setter",
        "close_sender_email": "setter-2@example.com",
        "close_sender_account_id": "emailacct_REPLACE_ME_2",
    },
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    timezone: str = "Europe/Berlin"
    database_url: str = "sqlite:///./close_noshow.db"

    close_api_base: str = "https://api.close.com/api/v1"
    close_api_key: str = Field(default="")

    gcal_client_id: str = Field(default="")
    gcal_client_secret: str = Field(default="")
    gcal_refresh_token: str = Field(default="")

    close_no_show_outcome_id: str = "outcome_REPLACE_ME"
    close_no_show_sequence_id: str = "seq_REPLACE_ME"
    close_no_show_lead_owner_cf_id: str = "cf_REPLACE_ME_LEAD_OWNER"
    close_no_show_release_task_text: str = "NoShow"
    close_no_show_recent_email_window_hours: int = 24
    close_no_show_calendar_window_minutes: int = 90
    close_no_show_fetch_page_size: int = 100
    close_no_show_fetch_max_pages: int = 5
    close_no_show_fallback_owner_email: str = "admin@example.com"
    close_no_show_setter_map_json: str = Field(default_factory=lambda: json.dumps(DEFAULT_SETTER_MAP))
    close_no_show_owner_map_json: str = Field(default_factory=lambda: json.dumps(DEFAULT_OWNER_MAP))

    @property
    def setter_map(self) -> dict[str, dict[str, str]]:
        try:
            parsed = json.loads(self.close_no_show_setter_map_json or "{}")
        except json.JSONDecodeError:
            parsed = {}
        return {str(key).strip(): value for key, value in parsed.items()}

    @property
    def owner_map(self) -> dict[str, dict[str, str]]:
        try:
            parsed = json.loads(self.close_no_show_owner_map_json or "{}")
        except json.JSONDecodeError:
            parsed = {}
        return {str(key).strip().lower(): value for key, value in parsed.items()}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
