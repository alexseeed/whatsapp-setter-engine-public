from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlmodel import Session, select

from ..config import Settings
from ..models import SystemState


GLOBAL_SYSTEM_STATE_KEY = "global"
DEFAULT_SYSTEM_STATE = {
    "bot_settings": {
        "smart_view_id": "",
        "outbound_pct": 100,
        "enabled_accounts": [],
        "auto_smart_view_enabled": False,
        "auto_smart_view_id": "",
        "auto_reply_rate_threshold": 30,
        "auto_last_run_at": None,
        "auto_last_result": None,
    },
    "browser_copilot": {
        "poll_seconds": 90,
        "platforms": {
            "linkedin": {
                "enabled": False,
                "autosend": True,
                "followups_enabled": True,
                "reply_only": False,
                "daily_limit": 15,
                "allow_new_connection_openers": False,
            },
            "skool": {
                "enabled": False,
                "autosend": True,
                "followups_enabled": True,
                "reply_only": False,
                "daily_limit": 15,
            },
        },
    },
    "warmup_accounts": {},
    "warmup_group": {
        "enabled": False,
        "jid": "",
        "chat_name": "",
        "max_daily_per_account": 1,
        "last_sent_at_by_email": {},
    },
    "system_pause": {
        "paused": False,
        "pause_until": None,
    },
}


def _merge_defaults(current: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(defaults)
    for key, value in (current or {}).items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_defaults(value, merged[key])
        else:
            merged[key] = value
    return merged


def get_system_state(session: Session) -> SystemState:
    state = session.exec(
        select(SystemState).where(SystemState.key == GLOBAL_SYSTEM_STATE_KEY)
    ).first()
    if not state:
        state = SystemState(key=GLOBAL_SYSTEM_STATE_KEY, state=deepcopy(DEFAULT_SYSTEM_STATE))
        session.add(state)
        session.flush()
    else:
        merged = _merge_defaults(state.state, DEFAULT_SYSTEM_STATE)
        if merged != state.state:
            state.state = merged
            state.updated_at = datetime.now(timezone.utc)
            session.add(state)
            session.flush()
    return state


def get_bot_settings(session: Session, settings: Settings) -> dict[str, Any]:
    state = get_system_state(session)
    stored = state.state.get("bot_settings", {})
    stored_threshold = stored.get("auto_reply_rate_threshold")
    return {
        "smart_view_id": stored.get("smart_view_id") or settings.close_saved_search_id,
        "outbound_pct": stored.get("outbound_pct", 100),
        "enabled_accounts": stored.get("enabled_accounts", []),
        "auto_smart_view_enabled": bool(stored.get("auto_smart_view_enabled", False)),
        "auto_smart_view_id": str(stored.get("auto_smart_view_id") or "").strip(),
        "auto_reply_rate_threshold": max(0, min(100, int(30 if stored_threshold is None else stored_threshold))),
        "auto_last_run_at": stored.get("auto_last_run_at"),
        "auto_last_result": stored.get("auto_last_result"),
    }


def update_bot_settings(
    session: Session,
    *,
    smart_view_id: str | None = None,
    outbound_pct: int | None = None,
    enabled_accounts: list[str] | None = None,
    auto_smart_view_enabled: bool | None = None,
    auto_smart_view_id: str | None = None,
    auto_reply_rate_threshold: int | None = None,
    auto_last_run_at: str | None = None,
    auto_last_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    state = get_system_state(session)
    bot_settings = dict(state.state.get("bot_settings", {}))
    if smart_view_id is not None:
        bot_settings["smart_view_id"] = smart_view_id
    if outbound_pct is not None:
        bot_settings["outbound_pct"] = max(0, min(100, outbound_pct))
    if enabled_accounts is not None:
        bot_settings["enabled_accounts"] = enabled_accounts
    if auto_smart_view_enabled is not None:
        bot_settings["auto_smart_view_enabled"] = bool(auto_smart_view_enabled)
    if auto_smart_view_id is not None:
        bot_settings["auto_smart_view_id"] = str(auto_smart_view_id).strip()
    if auto_reply_rate_threshold is not None:
        bot_settings["auto_reply_rate_threshold"] = max(0, min(100, int(auto_reply_rate_threshold)))
    if auto_last_run_at is not None:
        bot_settings["auto_last_run_at"] = auto_last_run_at
    if auto_last_result is not None:
        bot_settings["auto_last_result"] = auto_last_result
    state.state = {**state.state, "bot_settings": bot_settings}
    state.updated_at = datetime.now(timezone.utc)
    session.add(state)
    session.flush()
    return bot_settings


def get_browser_copilot_settings(session: Session, settings: Settings) -> dict[str, Any]:
    state = get_system_state(session)
    stored = deepcopy(state.state.get("browser_copilot", {}))
    merged = _merge_defaults(stored, DEFAULT_SYSTEM_STATE["browser_copilot"])
    merged["poll_seconds"] = int(merged.get("poll_seconds") or settings.browser_copilot_poll_seconds)
    return merged


def update_browser_copilot_settings(
    session: Session,
    *,
    poll_seconds: int | None = None,
    platform_updates: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    state = get_system_state(session)
    current = _merge_defaults(
        deepcopy(state.state.get("browser_copilot", {})),
        DEFAULT_SYSTEM_STATE["browser_copilot"],
    )
    if poll_seconds is not None:
        current["poll_seconds"] = max(15, min(3600, int(poll_seconds)))
    if platform_updates:
        platforms = deepcopy(current.get("platforms", {}))
        for platform, payload in platform_updates.items():
            normalized = (platform or "").strip().lower()
            if not normalized:
                continue
            existing = deepcopy(platforms.get(normalized, {}))
            for key, value in (payload or {}).items():
                if value is None:
                    continue
                existing[key] = value
            platforms[normalized] = _merge_defaults(
                existing,
                DEFAULT_SYSTEM_STATE["browser_copilot"]["platforms"].get(normalized, {}),
            )
        current["platforms"] = platforms
    state.state = {**state.state, "browser_copilot": current}
    state.updated_at = datetime.now(timezone.utc)
    session.add(state)
    session.flush()
    return current


def get_warmup_accounts(session: Session) -> dict[str, Any]:
    state = get_system_state(session)
    return dict(state.state.get("warmup_accounts", {}))


def set_warmup_account_active(session: Session, email: str, *, active: bool) -> dict[str, Any]:
    state = get_system_state(session)
    warmup_accounts = dict(state.state.get("warmup_accounts", {}))
    if active:
        warmup_accounts[email] = {
            "started_at": datetime.now(timezone.utc).isoformat(),
            "day": 0,
        }
    else:
        warmup_accounts.pop(email, None)
    state.state = {**state.state, "warmup_accounts": warmup_accounts}
    state.updated_at = datetime.now(timezone.utc)
    session.add(state)
    session.flush()
    return warmup_accounts


def get_warmup_group_settings(session: Session) -> dict[str, Any]:
    state = get_system_state(session)
    return _merge_defaults(
        dict(state.state.get("warmup_group", {})),
        DEFAULT_SYSTEM_STATE["warmup_group"],
    )


def update_warmup_group_settings(
    session: Session,
    *,
    enabled: bool | None = None,
    jid: str | None = None,
    chat_name: str | None = None,
    max_daily_per_account: int | None = None,
    last_sent_at_by_email: dict[str, str] | None = None,
) -> dict[str, Any]:
    state = get_system_state(session)
    current = get_warmup_group_settings(session)
    if enabled is not None:
        current["enabled"] = bool(enabled)
    if jid is not None:
        current["jid"] = str(jid or "").strip()
    if chat_name is not None:
        current["chat_name"] = str(chat_name or "").strip()
    if max_daily_per_account is not None:
        current["max_daily_per_account"] = max(0, min(5, int(max_daily_per_account)))
    if last_sent_at_by_email is not None:
        current["last_sent_at_by_email"] = dict(last_sent_at_by_email)
    state.state = {**state.state, "warmup_group": current}
    state.updated_at = datetime.now(timezone.utc)
    session.add(state)
    session.flush()
    return current


def is_system_paused(session: Session) -> tuple[bool, datetime | None]:
    state = get_system_state(session)
    pause_state = dict(state.state.get("system_pause", {}))
    paused = bool(pause_state.get("paused", False))
    pause_until_raw = pause_state.get("pause_until")
    pause_until = None
    if pause_until_raw:
        try:
            pause_until = datetime.fromisoformat(str(pause_until_raw))
            if pause_until.tzinfo is None:
                pause_until = pause_until.replace(tzinfo=timezone.utc)
        except ValueError:
            pause_until = None
    if pause_until and datetime.now(timezone.utc) >= pause_until:
        set_system_pause(session, paused=False, pause_until=None)
        return False, None
    return paused, pause_until


def set_system_pause(
    session: Session,
    *,
    paused: bool,
    pause_until: datetime | None,
) -> None:
    state = get_system_state(session)
    state.state = {
        **state.state,
        "system_pause": {
            "paused": paused,
            "pause_until": pause_until.astimezone(timezone.utc).isoformat() if pause_until else None,
        },
    }
    state.updated_at = datetime.now(timezone.utc)
    session.add(state)
    session.flush()


def compute_pause_until(
    *,
    hours: float | None = None,
    until_morning: bool = False,
) -> datetime | None:
    if until_morning:
        from zoneinfo import ZoneInfo

        berlin = ZoneInfo("Europe/Berlin")
        now_berlin = datetime.now(berlin)
        tomorrow_7am = now_berlin.replace(hour=7, minute=0, second=0, microsecond=0)
        if now_berlin.hour >= 7:
            tomorrow_7am += timedelta(days=1)
        return tomorrow_7am.astimezone(timezone.utc)
    if hours:
        return datetime.now(timezone.utc) + timedelta(hours=hours)
    return None
