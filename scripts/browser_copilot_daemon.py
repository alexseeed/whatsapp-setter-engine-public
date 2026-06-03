from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "output" / "browser_copilot.db"
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("DATABASE_URL", f"sqlite:////{DEFAULT_DB_PATH}")
os.environ.setdefault("BROWSER_COPILOT_LINKEDIN_HEADLESS", "true")
os.environ.setdefault("BROWSER_COPILOT_SKOOL_HEADLESS", "true")
os.environ.setdefault("BROWSER_COPILOT_REPLY_COOLDOWN_MINUTES", "0")

from sqlmodel import Session  # noqa: E402

from whatsapp_setter_engine.api.deps import build_browser_copilot  # noqa: E402
from whatsapp_setter_engine.config import get_settings  # noqa: E402
from whatsapp_setter_engine.db import engine, init_db  # noqa: E402
from whatsapp_setter_engine.services.system_state import get_browser_copilot_settings  # noqa: E402


PLATFORMS = ("linkedin", "skool")


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _log(message: str, **payload: Any) -> None:
    stamp = datetime.now(timezone.utc).isoformat()
    extra = " ".join(f"{key}={value!r}" for key, value in payload.items())
    print(f"{stamp} {message} {extra}".rstrip(), flush=True)


def _platform_limits(platform: str) -> tuple[int, int]:
    if platform == "linkedin":
        return (
            _int_env("BROWSER_COPILOT_DAEMON_LINKEDIN_SYNC_LIMIT", 120),
            _int_env("BROWSER_COPILOT_DAEMON_LINKEDIN_RESPOND_LIMIT", 20),
        )
    return (
        _int_env("BROWSER_COPILOT_DAEMON_SKOOL_SYNC_LIMIT", 15),
        _int_env("BROWSER_COPILOT_DAEMON_SKOOL_RESPOND_LIMIT", 10),
    )


def _platform_attention_cooldown(platform_result: dict[str, Any]) -> int:
    status = str(platform_result.get("status") or "")
    reasons = {str(reason) for reason in platform_result.get("reasons") or []}
    if status == "restricted" or "account_restricted" in reasons:
        return _int_env("BROWSER_COPILOT_DAEMON_RESTRICTED_COOLDOWN_SECONDS", 3600)
    if status == "login_required" or "login_required" in reasons:
        return _int_env("BROWSER_COPILOT_DAEMON_LOGIN_COOLDOWN_SECONDS", 900)
    return 0


async def _run_platform(platform: str, cooldowns: dict[str, datetime]) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    cooldown_until = cooldowns.get(platform)
    if cooldown_until and now < cooldown_until:
        return {
            "platform": platform,
            "status": "cooldown",
            "sent": 0,
            "synced": 0,
            "skipped": 0,
            "reasons": [f"cooldown_until:{cooldown_until.isoformat()}"],
        }

    settings = get_settings()
    sync_limit, respond_limit = _platform_limits(platform)

    with Session(engine, autoflush=False) as session:
        service = build_browser_copilot(session=session, settings=settings)
        stored_settings = get_browser_copilot_settings(session, settings)
        platform_settings = service._platform_settings(platform, stored_settings)
        platform_settings["business_hours_only"] = _bool_env(
            "BROWSER_COPILOT_DAEMON_BUSINESS_HOURS_ONLY",
            bool(platform_settings.get("business_hours_only", True)),
        )
        if os.environ.get(f"BROWSER_COPILOT_DAEMON_{platform.upper()}_DAILY_LIMIT"):
            platform_settings["daily_limit"] = _int_env(
                f"BROWSER_COPILOT_DAEMON_{platform.upper()}_DAILY_LIMIT",
                int(platform_settings.get("daily_limit") or 20),
            )
        if not platform_settings.get("enabled"):
            return {
                "platform": platform,
                "status": "disabled",
                "sent": 0,
                "synced": 0,
                "skipped": 0,
                "reasons": ["platform_disabled"],
            }

        launch_state = await service.browser_client.launch_platform_inbox(platform)
        if launch_state.get("status") == "restricted":
            session.rollback()
            result = {
                "platform": platform,
                "status": "restricted",
                "sent": 0,
                "synced": 0,
                "skipped": 0,
                "reasons": ["account_restricted"],
            }
            cooldowns[platform] = datetime.now(timezone.utc) + timedelta(
                seconds=_platform_attention_cooldown(result)
            )
            return result
        if launch_state.get("needs_login"):
            session.rollback()
            result = {
                "platform": platform,
                "status": "login_required",
                "sent": 0,
                "synced": 0,
                "skipped": 0,
                "reasons": ["login_required"],
            }
            cooldowns[platform] = datetime.now(timezone.utc) + timedelta(
                seconds=_platform_attention_cooldown(result)
            )
            return result
        if not launch_state.get("ready", False):
            session.rollback()
            status = str(launch_state.get("status") or "not_ready")
            return {
                "platform": platform,
                "status": status,
                "sent": 0,
                "synced": 0,
                "skipped": 0,
                "reasons": [status],
            }

        synced, new_messages, sync_reasons = await service.sync_platform_threads(
            platform=platform,
            limit=sync_limit,
            platform_settings=platform_settings,
        )
        sent, skipped, send_reasons = await service.run_autopilot(
            platform=platform,
            platform_settings=platform_settings,
            limit=respond_limit,
        )
        session.commit()
        cooldowns.pop(platform, None)
        return {
            "platform": platform,
            "status": "ok",
            "sent": sent,
            "synced": synced,
            "new_messages": new_messages,
            "skipped": skipped,
            "reasons": [*sync_reasons, *send_reasons],
        }


async def _run_platform_guarded(platform: str, cooldowns: dict[str, datetime]) -> dict[str, Any]:
    timeout_seconds = max(30, _int_env("BROWSER_COPILOT_DAEMON_PLATFORM_TIMEOUT_SECONDS", 240))
    try:
        return await asyncio.wait_for(_run_platform(platform, cooldowns), timeout=timeout_seconds)
    except TimeoutError:
        return {
            "platform": platform,
            "status": "timeout",
            "sent": 0,
            "synced": 0,
            "new_messages": 0,
            "skipped": 0,
            "reasons": [f"platform_timeout:{timeout_seconds}s"],
        }


def _mirror_browser_state() -> None:
    if not os.environ.get("BROWSER_COPILOT_MIRROR_SSH_TARGET", "").strip():
        return
    timeout_seconds = max(15, _int_env("BROWSER_COPILOT_MIRROR_TIMEOUT_SECONDS", 90))
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "mirror_browser_copilot_to_server.py")],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )
    output = " ".join(line.strip() for line in result.stdout.splitlines() if line.strip())
    _log("browser_copilot_mirror_done", output=output[:500])


async def _main() -> None:
    DEFAULT_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    init_db()
    interval_seconds = max(15, _int_env("BROWSER_COPILOT_DAEMON_INTERVAL_SECONDS", 90))
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    _log("browser_copilot_daemon_started", db=os.environ["DATABASE_URL"], interval=interval_seconds)
    platform_cooldowns: dict[str, datetime] = {}
    while not stop_event.is_set():
        completed_platform = False
        for platform in PLATFORMS:
            if stop_event.is_set():
                break
            try:
                result = await _run_platform_guarded(platform, platform_cooldowns)
                _log("browser_copilot_platform_done", **result)
                completed_platform = True
            except Exception as exc:
                _log("browser_copilot_platform_error", platform=platform, error=str(exc)[:240])
        if completed_platform and not stop_event.is_set():
            try:
                _mirror_browser_state()
            except Exception as exc:
                _log("browser_copilot_mirror_error", error=str(exc)[:240])
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue

    _log("browser_copilot_daemon_stopped")


if __name__ == "__main__":
    asyncio.run(_main())
