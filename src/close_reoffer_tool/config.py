from __future__ import annotations

import json
from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_OWNER_MAP = {
    "setter-1@example.com": {
        "display_name": "Casey Setter",
        "sender_email": "setter-1@example.com",
        "email_account_id": "emailacct_REPLACE_ME_1",
    },
    "setter-2@example.com": {
        "display_name": "Jordan Setter",
        "sender_email": "setter-2@example.com",
        "email_account_id": "emailacct_REPLACE_ME_2",
    },
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    timezone: str = "Europe/Berlin"
    database_url: str = "sqlite:///./close_reoffer.db"

    close_api_base: str = "https://api.close.com/api/v1"
    close_api_key: str = Field(default="")
    close_saved_search_id: str = Field(default="")
    close_reoffer_saved_search_id: str = ""

    timelines_api_base: str = "https://app.timelines.ai/integrations/api"
    timelines_api_key: str = Field(default="")

    google_api_key: str = Field(default="")
    gemini_model: str = "gemini-2.5-flash"

    close_reoffer_search_page_size: int = 100
    close_reoffer_build_limit_per_run: int = 25
    close_reoffer_min_days_since_closing: int = 14
    close_reoffer_active_chat_days: int = 21
    close_reoffer_allow_send: bool = False
    close_reoffer_send_in_seconds: int = 3
    close_reoffer_closing_activity_type_id: str = "actitype_REPLACE_ME"
    close_reoffer_fallback_owner_email: str = "setter-1@example.com"
    close_reoffer_task_owner_email: str = "setter-1@example.com"
    close_reoffer_owner_map_json: str = Field(default_factory=lambda: json.dumps(DEFAULT_OWNER_MAP))
    close_reoffer_lead_owner_cf_id: str = "cf_REPLACE_ME_LEAD_OWNER"
    close_reoffer_wiedervorlage_cf_id: str = "cf_REPLACE_ME_FOLLOW_UP"
    close_reoffer_status_quo_cf_id: str = "cf_REPLACE_ME_STATUS_QUO"
    close_reoffer_challenge_cf_id: str = "cf_REPLACE_ME_CHALLENGE"
    close_reoffer_goal_cf_id: str = "cf_REPLACE_ME_GOAL"
    close_reoffer_note_cf_id: str = "cf_REPLACE_ME_NOTE"
    close_reoffer_true_objection_cf_id: str = "cf_REPLACE_ME_OBJECTION"
    close_reoffer_krisp_url_cf_id: str = "cf_REPLACE_ME_CALL_RECORDING"
    close_reoffer_gespraechsgrundlage_cf_id: str = "cf_REPLACE_ME_CALL_NOTES"
    close_reoffer_resultat_cf_id: str = "cf_REPLACE_ME_RESULT"

    @property
    def owner_map(self) -> dict[str, dict[str, str]]:
        try:
            parsed = json.loads(self.close_reoffer_owner_map_json or "{}")
        except json.JSONDecodeError:
            parsed = {}
        return {str(key).strip().lower(): value for key, value in parsed.items()}


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
