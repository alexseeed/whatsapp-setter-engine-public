import json
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_env: str = "development"
    database_url: str = "sqlite:////data/whatsapp_setter_engine.db"
    timezone: str = "Europe/Berlin"

    close_api_base: str = "https://api.close.com/api/v1"
    close_api_key: str = Field(default="")
    close_saved_search_id: str = Field(default="")
    close_import_exclude_saved_search_id: str = Field(default="save_REPLACE_ME_EXCLUDE")

    timelines_api_base: str = "https://app.timelines.ai/integrations/api"
    timelines_api_key: str = Field(default="")
    timelines_partner_api_base: str = "https://app.timelines.ai/partner/api/v1"
    timelines_partner_id: str = Field(default="")
    timelines_partner_jwt_secret: str = Field(default="")
    timelines_partner_workspace_id: str = Field(default="")

    calendly_api_base: str = "https://api.calendly.com"
    calendly_api_key: str = Field(default="")

    google_api_key: str = Field(default="")
    gemini_model: str = "gemini-2.5-flash"

    default_sender_email: str = "primary@example.com"

    # Dashboard auth
    session_secret: str = Field(default="dev-only-change-me")
    dashboard_password_hash: str = Field(default="")
    dashboard_user_email: str = Field(default="admin@example.com")
    platform_base_url: str = "https://app.example.com"
    platform_sso_shared_secret: str = Field(default="")
    platform_auth_required: bool = False
    internal_tracking_api_key: str = Field(default="")
    calendly_event_type_map_json: str = "{}"
    calendly_booking_link_map_json: str = "{}"
    calendly_default_booking_link: str = ""

    # Google Calendar integration
    n8n_gcal_booking_webhook_url: str = Field(default="")
    google_chat_sales_webhook_url: str = Field(default="")
    gcal_client_id: str = Field(default="")
    gcal_client_secret: str = Field(default="")
    gcal_refresh_token: str = Field(default="")
    gcal_default_calendar: str = "calendar@example.com"
    gcal_calendar_map_json: str = "{}"
    gcal_event_duration_minutes: int = 30

    max_outbound_per_run: int = 3
    max_delay_minutes: int = 10
    outbound_business_hours_start: int = 8
    outbound_business_hours_end: int = 18

    browser_copilot_poll_seconds: int = 90
    browser_copilot_max_threads_per_cycle: int = 8
    browser_copilot_reply_cooldown_minutes: int = 30
    browser_copilot_followup_after_hours: int = 48
    browser_copilot_sender_name: str = "Demo Sender"
    browser_copilot_linkedin_profile_dir: str = "output/browser_profiles/linkedin"
    browser_copilot_skool_profile_dir: str = "output/browser_profiles/skool"
    browser_copilot_linkedin_inbox_url: str = "https://www.linkedin.com/messaging/"
    browser_copilot_skool_inbox_url: str = "https://www.skool.com/"
    browser_copilot_linkedin_headless: bool = False
    browser_copilot_skool_headless: bool = False
    browser_copilot_browser_channel: str = "chrome"
    browser_copilot_browser_executable_path: str = ""
    browser_copilot_onepassword_extension_dir: str = ""

    dashboard_username: str = ""
    dashboard_password: str = ""

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in {"production", "prod"}

    @property
    def calendly_event_type_map(self) -> dict[str, str]:
        try:
            return json.loads(self.calendly_event_type_map_json or "{}")
        except json.JSONDecodeError:
            return {}

    @property
    def calendly_booking_link_map(self) -> dict[str, str]:
        try:
            return json.loads(self.calendly_booking_link_map_json or "{}")
        except json.JSONDecodeError:
            return {}

    @property
    def gcal_calendar_map(self) -> dict[str, str]:
        try:
            return json.loads(self.gcal_calendar_map_json or "{}")
        except json.JSONDecodeError:
            return {}

    def get_explicit_gcal_calendar(self, sender_email: str = "") -> str:
        sender = (sender_email or "").strip()
        if not sender:
            return ""
        return self.gcal_calendar_map.get(sender, "") or ""

    def get_gcal_calendar(self, sender_email: str = "") -> str:
        return self.get_explicit_gcal_calendar(sender_email) or self.gcal_default_calendar

    def get_booking_link(self, sender_email: str = "") -> str:
        m = self.calendly_booking_link_map
        return m.get(sender_email, "") or self.calendly_default_booking_link or next(iter(m.values()), "")

    def get_browser_profile_dir(self, platform: str) -> str:
        normalized = (platform or "").strip().lower()
        if normalized == "linkedin":
            return self.browser_copilot_linkedin_profile_dir
        if normalized == "skool":
            return self.browser_copilot_skool_profile_dir
        raise KeyError(f"Unsupported browser copilot platform: {platform}")

    def get_browser_inbox_url(self, platform: str) -> str:
        normalized = (platform or "").strip().lower()
        if normalized == "linkedin":
            return self.browser_copilot_linkedin_inbox_url
        if normalized == "skool":
            return self.browser_copilot_skool_inbox_url
        raise KeyError(f"Unsupported browser copilot platform: {platform}")

    def get_browser_headless(self, platform: str) -> bool:
        normalized = (platform or "").strip().lower()
        if normalized == "linkedin":
            return self.browser_copilot_linkedin_headless
        if normalized == "skool":
            return self.browser_copilot_skool_headless
        raise KeyError(f"Unsupported browser copilot platform: {platform}")

    def get_browser_channel(self) -> str | None:
        configured = self.browser_copilot_browser_channel.strip().lower()
        return configured or None

    def get_browser_executable_path(self) -> str | None:
        configured = self.browser_copilot_browser_executable_path.strip()
        if configured:
            path = Path(configured).expanduser().resolve()
            return str(path) if path.exists() else None

        common_paths = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications" / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome",
            Path("/usr/bin/google-chrome"),
            Path("/usr/bin/google-chrome-stable"),
            Path("/snap/bin/chromium"),
        ]
        for path in common_paths:
            expanded = path.expanduser().resolve()
            if expanded.exists():
                return str(expanded)
        return None

    def get_onepassword_extension_dir(self) -> str | None:
        configured = self.browser_copilot_onepassword_extension_dir.strip()
        if configured:
            path = Path(configured).expanduser().resolve()
            return str(path) if path.exists() else None

        extension_root = (
            Path.home()
            / "Library"
            / "Application Support"
            / "Google"
            / "Chrome"
            / "Default"
            / "Extensions"
            / "aeblfdkhhhdcdjpifhhbdiojplfjncoa"
        )
        if not extension_root.exists():
            return None
        versions = sorted(path for path in extension_root.iterdir() if path.is_dir())
        if not versions:
            return None
        return str(versions[-1].resolve())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
