from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib import request
from urllib.error import URLError
from zoneinfo import ZoneInfo


ROOT = Path(__file__).resolve().parents[1]
MAIN_LABEL = "com.whatsapp-setter.browser-copilot"
MAIN_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{MAIN_LABEL}.plist"
LOG_PATH = ROOT / "output" / "browser_copilot_daemon.launchd.log"
WATCHDOG_LOG_PATH = ROOT / "output" / "browser_copilot_watchdog.log"
ALERT_STATE_PATH = ROOT / "output" / "browser_copilot_watchdog_alert_state.json"
REPAIR_STATE_PATH = ROOT / "output" / "browser_copilot_watchdog_repair_state.json"
MAX_IDLE_SECONDS = int(os.environ.get("BROWSER_COPILOT_WATCHDOG_MAX_IDLE_SECONDS", "600"))
ALERT_COOLDOWN_SECONDS = int(os.environ.get("BROWSER_COPILOT_WATCHDOG_ALERT_COOLDOWN_SECONDS", "1800"))
MAX_ALERTS_PER_DAY = int(os.environ.get("BROWSER_COPILOT_WATCHDOG_MAX_ALERTS_PER_DAY", "1"))
MAX_NO_SEND_SECONDS = int(os.environ.get("BROWSER_COPILOT_WATCHDOG_MAX_NO_SEND_SECONDS", "21600"))
REPAIR_COOLDOWN_SECONDS = int(os.environ.get("BROWSER_COPILOT_WATCHDOG_REPAIR_COOLDOWN_SECONDS", "300"))
MAX_REPAIR_ATTEMPTS_BEFORE_ALERT = int(os.environ.get("BROWSER_COPILOT_WATCHDOG_REPAIR_ATTEMPTS_BEFORE_ALERT", "3"))
PLATFORM_TIMEOUT_SECONDS = max(30, int(os.environ.get("BROWSER_COPILOT_DAEMON_PLATFORM_TIMEOUT_SECONDS", "240")))
MIRROR_TIMEOUT_SECONDS = max(15, int(os.environ.get("BROWSER_COPILOT_MIRROR_TIMEOUT_SECONDS", "90")))
BROWSER_TZ = os.environ.get("BROWSER_COPILOT_BUSINESS_TIMEZONE", "Europe/Berlin")
BUSINESS_HOURS_START = int(os.environ.get("BROWSER_COPILOT_BUSINESS_HOURS_START", "8"))
BUSINESS_HOURS_END = int(os.environ.get("BROWSER_COPILOT_BUSINESS_HOURS_END", "18"))
PLATFORMS = ("linkedin", "skool")
RUN_GRACE_SECONDS = int(
    os.environ.get(
        "BROWSER_COPILOT_WATCHDOG_RUN_GRACE_SECONDS",
        str(max(MAX_IDLE_SECONDS, PLATFORM_TIMEOUT_SECONDS * len(PLATFORMS) + MIRROR_TIMEOUT_SECONDS + 120)),
    )
)
CRITICAL_REASON_TOKENS = (
    "login_required",
    "account_restricted",
    "llm_error",
    "send_error",
    "platform_timeout",
    "daily_limit_parse_error",
)
NON_REPAIRABLE_STATUSES = {"login_required", "restricted", "cooldown"}
NON_REPAIRABLE_REASON_TOKENS = {"login_required", "account_restricted"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _local_now() -> datetime:
    return _now().astimezone(ZoneInfo(BROWSER_TZ))


def _business_window(day: datetime) -> tuple[datetime, datetime]:
    start_hour = max(0, min(23, BUSINESS_HOURS_START))
    end_hour = max(start_hour + 1, min(24, BUSINESS_HOURS_END))
    start = datetime.combine(day.date(), time(hour=start_hour), tzinfo=day.tzinfo)
    end = datetime.combine(day.date(), time(hour=end_hour % 24), tzinfo=day.tzinfo)
    if end_hour == 24:
        end = end.replace(hour=23, minute=59, second=59, microsecond=999999)
    return start, end


def _in_business_hours() -> bool:
    now = _local_now()
    start, end = _business_window(now)
    return start <= now < end


def _business_seconds_since(stamp: datetime) -> float:
    now = _local_now()
    cursor = stamp.astimezone(now.tzinfo)
    if cursor > now:
        return 0.0

    total = 0.0
    current_day = cursor
    while current_day.date() <= now.date():
        start, end = _business_window(current_day)
        segment_start = max(cursor, start)
        segment_end = min(now, end)
        if segment_end > segment_start:
            total += (segment_end - segment_start).total_seconds()
        current_day = datetime.combine(
            current_day.date(),
            time.min,
            tzinfo=current_day.tzinfo,
        ) + timedelta(days=1)
    return total


def _log(message: str, **payload: object) -> None:
    WATCHDOG_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    stamp = _now().isoformat()
    extra = " ".join(f"{key}={value!r}" for key, value in payload.items())
    line = f"{stamp} {message} {extra}".rstrip()
    print(line, flush=True)
    with WATCHDOG_LOG_PATH.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def _run(command: list[str], *, timeout: int = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout)


def _launchctl_target() -> str:
    uid = os.getuid()
    return f"gui/{uid}/{MAIN_LABEL}"


def _launchctl_domain() -> str:
    uid = os.getuid()
    return f"gui/{uid}"


def _launchctl_print() -> tuple[bool, str]:
    result = _run(["launchctl", "print", _launchctl_target()])
    return result.returncode == 0, (result.stdout or result.stderr or "")


def _is_running(print_output: str) -> bool:
    return bool(re.search(r"\bstate = running\b", print_output)) and bool(
        re.search(r"\bpid = \d+\b", print_output)
    )


def _running_pid(print_output: str) -> int | None:
    match = re.search(r"\bpid = (?P<pid>\d+)\b", print_output)
    if not match:
        return None
    return int(match.group("pid"))


def _process_runtime_seconds(pid: int | None) -> float | None:
    if pid is None:
        return None
    result = _run(["ps", "-o", "etimes=", "-p", str(pid)], timeout=5)
    if result.returncode == 0:
        raw = (result.stdout or "").strip()
        try:
            return float(raw)
        except ValueError:
            pass

    # macOS does not support the GNU/BSD `etimes` column. Fall back to the
    # process start timestamp and calculate the age in the business timezone.
    result = _run(["ps", "-o", "lstart=", "-p", str(pid)], timeout=5)
    if result.returncode != 0:
        return None
    raw = " ".join((result.stdout or "").split())
    try:
        started = datetime.strptime(raw, "%a %b %d %H:%M:%S %Y").replace(tzinfo=ZoneInfo(BROWSER_TZ))
    except ValueError:
        return None
    return max(0.0, (_local_now() - started).total_seconds())


def _run_in_progress(runtime_seconds: float | None) -> bool:
    return runtime_seconds is not None and runtime_seconds < RUN_GRACE_SECONDS


def _suppress_repair_while_running(key: str, runtime_seconds: float | None, **payload: object) -> bool:
    if not _run_in_progress(runtime_seconds):
        return False
    _log(
        "watchdog_repair_suppressed_running",
        key=key,
        runtime_seconds=round(runtime_seconds or 0, 1),
        grace_seconds=RUN_GRACE_SECONDS,
        **payload,
    )
    return True


def _bootstrap_if_needed(print_output: str) -> None:
    if "Could not find service" not in print_output and "no such process" not in print_output.lower():
        return
    if not MAIN_PLIST.exists():
        _log("watchdog_missing_main_plist", plist=str(MAIN_PLIST))
        return
    _log("watchdog_bootstrap_main")
    _run(["launchctl", "bootstrap", _launchctl_domain(), str(MAIN_PLIST)])


def _kickstart(reason: str) -> bool:
    _log("watchdog_kickstart_main", reason=reason)
    result = _run(["launchctl", "kickstart", "-k", _launchctl_target()])
    if result.returncode != 0:
        _log("watchdog_kickstart_failed", reason=reason, output=(result.stderr or result.stdout or "")[:240])
        return False
    return True


def _load_alert_state() -> dict[str, float]:
    if not ALERT_STATE_PATH.exists():
        return {}
    try:
        data = json.loads(ALERT_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): float(value) for key, value in data.items() if isinstance(value, (int, float))}


def _save_alert_state(state: dict[str, float]) -> None:
    ALERT_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    ALERT_STATE_PATH.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")


def _daily_alert_key() -> str:
    return f"__daily_alert_count__:{_local_now().date().isoformat()}"


def _consume_daily_alert_slot(state: dict[str, float]) -> bool:
    if MAX_ALERTS_PER_DAY <= 0:
        return False

    today_key = _daily_alert_key()
    today = _local_now().date()
    for key in list(state):
        if key.startswith("__daily_alert_count__:") and key != today_key:
            state.pop(key, None)

    existing_alerts_today = 0
    for key, value in state.items():
        if key.startswith("__daily_alert_count__:") or value <= 0:
            continue
        sent_at = datetime.fromtimestamp(value, tz=timezone.utc).astimezone(ZoneInfo(BROWSER_TZ))
        if sent_at.date() == today:
            existing_alerts_today += 1

    count_today = max(int(state.get(today_key) or 0), existing_alerts_today)
    if count_today >= MAX_ALERTS_PER_DAY:
        state[today_key] = float(count_today)
        return False
    state[today_key] = float(count_today + 1)
    return True


def _load_repair_state() -> dict[str, dict[str, object]]:
    if not REPAIR_STATE_PATH.exists():
        return {}
    try:
        data = json.loads(REPAIR_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(key): dict(value)
        for key, value in data.items()
        if isinstance(value, dict)
    }


def _save_repair_state(state: dict[str, dict[str, object]]) -> None:
    REPAIR_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPAIR_STATE_PATH.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")


def _clear_repair_state(*keys: str, prefixes: tuple[str, ...] = ()) -> None:
    state = _load_repair_state()
    if not state:
        return
    changed = False
    for key in list(state):
        if key in keys or any(key.startswith(prefix) for prefix in prefixes):
            state.pop(key, None)
            changed = True
    if changed:
        _save_repair_state(state)


def _repair_kickstart(reason: str) -> bool:
    return _kickstart(reason)


def _repair_mirror_once(reason: str) -> bool:
    _log("watchdog_repair_mirror_start", reason=reason)
    timeout = max(30, int(os.environ.get("BROWSER_COPILOT_MIRROR_TIMEOUT_SECONDS", "90") or "90"))
    try:
        result = _run(
            [sys.executable, str(ROOT / "scripts" / "mirror_browser_copilot_to_server.py")],
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        _log("watchdog_repair_mirror_timeout", timeout=timeout)
        return False
    if result.returncode != 0:
        _log("watchdog_repair_mirror_failed", output=(result.stderr or result.stdout or "")[:300])
        return False
    _log("watchdog_repair_mirror_ok", output=(result.stdout or "")[:300])
    return True


def _repair_or_alert(
    key: str,
    title: str,
    body: str,
    *,
    repair_reason: str,
    repair_action,
) -> None:
    state = _load_repair_state()
    now_ts = _now().timestamp()
    entry = dict(state.get(key) or {})
    last_attempt = float(entry.get("last_attempt") or 0)
    attempts = int(entry.get("attempts") or 0)

    if now_ts - last_attempt >= REPAIR_COOLDOWN_SECONDS:
        attempts += 1
        repaired = bool(repair_action(repair_reason))
        state[key] = {
            "attempts": attempts,
            "last_attempt": now_ts,
            "last_repaired": repaired,
            "reason": repair_reason,
        }
        _save_repair_state(state)
        _log(
            "watchdog_repair_attempt",
            key=key,
            attempts=attempts,
            repaired=repaired,
            alert_after=MAX_REPAIR_ATTEMPTS_BEFORE_ALERT,
        )
        if repaired and attempts < MAX_REPAIR_ATTEMPTS_BEFORE_ALERT:
            return

    if attempts < MAX_REPAIR_ATTEMPTS_BEFORE_ALERT:
        _log(
            "watchdog_alert_delayed_pending_repair",
            key=key,
            attempts=attempts,
            alert_after=MAX_REPAIR_ATTEMPTS_BEFORE_ALERT,
        )
        return

    _alert(
        key,
        title,
        f"{body}\n\nSelf-Heal wurde {attempts}x versucht. Bitte manuell prüfen, wenn das weiterkommt.",
    )


def _post_webhook_alert(text: str) -> bool:
    webhook_url = (
        os.environ.get("BROWSER_COPILOT_ALERT_WEBHOOK_URL")
        or os.environ.get("GOOGLE_CHAT_SALES_WEBHOOK_URL")
        or ""
    ).strip()
    if not webhook_url:
        return False
    payload = json.dumps({"text": text}).encode("utf-8")
    req = request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with request.urlopen(req, timeout=10) as response:
            return 200 <= response.status < 300
    except (OSError, URLError) as exc:
        _log("watchdog_webhook_alert_failed", error=str(exc)[:240])
        return False


def _macos_notify(title: str, body: str) -> bool:
    script = (
        f"display notification {json.dumps(body)} "
        f"with title {json.dumps(title)} sound name \"Basso\""
    )
    result = _run(["osascript", "-e", script])
    if result.returncode != 0:
        _log("watchdog_macos_alert_failed", error=(result.stderr or result.stdout or "")[:240])
        return False
    return True


def _alert(key: str, title: str, body: str) -> None:
    state = _load_alert_state()
    now_ts = _now().timestamp()
    last_sent = float(state.get(key) or 0)
    if now_ts - last_sent < ALERT_COOLDOWN_SECONDS:
        _log("watchdog_alert_suppressed", key=key, cooldown=ALERT_COOLDOWN_SECONDS)
        return
    if not _consume_daily_alert_slot(state):
        _save_alert_state(state)
        _log(
            "watchdog_alert_suppressed_daily_limit",
            key=key,
            max_per_day=MAX_ALERTS_PER_DAY,
            day=_local_now().date().isoformat(),
        )
        return
    text = f"{title}\n{body}"
    webhook_sent = _post_webhook_alert(text)
    mac_sent = _macos_notify(title, body)
    state[key] = now_ts
    _save_alert_state(state)
    _log("watchdog_alert_sent", key=key, webhook_sent=webhook_sent, macos_sent=mac_sent)


def _parse_kv_payload(line: str) -> dict[str, str]:
    payload: dict[str, str] = {}
    for key, value in re.findall(r"(\w+)=('(?:[^'\\]|\\.)*'|\S+)", line):
        if value.startswith("'") and value.endswith("'"):
            value = value[1:-1]
        payload[key] = value
    return payload


def _daemon_log_snapshot() -> dict[str, object]:
    snapshot: dict[str, object] = {
        "last_done_at": None,
        "last_send_at": None,
        "last_mirror_at": None,
        "latest_platform": {},
        "last_mirror_error": None,
    }
    if not LOG_PATH.exists():
        return snapshot
    pattern = re.compile(r"^(?P<stamp>\S+) browser_copilot_platform_done\b")
    mirror_pattern = re.compile(r"^(?P<stamp>\S+) browser_copilot_mirror_done\b")
    mirror_error_pattern = re.compile(r"^(?P<stamp>\S+) browser_copilot_mirror_error\b")
    with LOG_PATH.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            platform_match = pattern.match(line)
            mirror_match = mirror_pattern.match(line)
            mirror_error_match = mirror_error_pattern.match(line)
            match = platform_match or mirror_match or mirror_error_match
            if match is None:
                continue
            raw = match.group("stamp")
            try:
                stamp = datetime.fromisoformat(raw)
            except ValueError:
                continue
            if platform_match:
                payload = _parse_kv_payload(line)
                platform = str(payload.get("platform") or "").lower()
                if platform:
                    latest_platform = snapshot["latest_platform"]
                    assert isinstance(latest_platform, dict)
                    latest_platform[platform] = {"stamp": stamp, "payload": payload, "line": line.strip()}
                snapshot["last_done_at"] = stamp
                try:
                    sent = int(payload.get("sent") or "0")
                except ValueError:
                    sent = 0
                if sent > 0:
                    snapshot["last_send_at"] = stamp
            elif mirror_match:
                snapshot["last_mirror_at"] = stamp
            elif mirror_error_match:
                snapshot["last_mirror_error"] = {"stamp": stamp, "line": line.strip()}
    return snapshot


def _recent_platforms_ok(snapshot: dict[str, object]) -> bool:
    latest_platform = snapshot.get("latest_platform") or {}
    if not isinstance(latest_platform, dict):
        return False
    for platform in PLATFORMS:
        item = latest_platform.get(platform)
        if not isinstance(item, dict):
            return False
        stamp = item.get("stamp")
        payload = item.get("payload") or {}
        if not isinstance(stamp, datetime) or not isinstance(payload, dict):
            return False
        if str(payload.get("status") or "") != "ok":
            return False
        if (_now() - stamp).total_seconds() > MAX_IDLE_SECONDS:
            return False
    return True


def _alert_on_log_issues(snapshot: dict[str, object], runtime_seconds: float | None) -> None:
    latest_platform = snapshot.get("latest_platform") or {}
    if not isinstance(latest_platform, dict):
        latest_platform = {}
    for platform in PLATFORMS:
        item = latest_platform.get(platform)
        if not isinstance(item, dict):
            if _suppress_repair_while_running(f"missing_platform_{platform}", runtime_seconds):
                continue
            _repair_or_alert(
                f"missing_platform_{platform}",
                "Browser-Copilot Alert",
                f"{platform}: noch kein erfolgreicher Plattform-Cycle im Log gefunden.",
                repair_reason=f"missing_platform_{platform}",
                repair_action=_repair_kickstart,
            )
            continue
        stamp = item.get("stamp")
        payload = item.get("payload") or {}
        line = str(item.get("line") or "")
        if isinstance(stamp, datetime):
            age_seconds = (_now() - stamp).total_seconds()
            if age_seconds > MAX_IDLE_SECONDS:
                if _suppress_repair_while_running(
                    f"stale_platform_{platform}",
                    runtime_seconds,
                    age_seconds=round(age_seconds, 1),
                ):
                    continue
                _repair_or_alert(
                    f"stale_platform_{platform}",
                    "Browser-Copilot hängt",
                    f"{platform}: letzter Cycle ist {round(age_seconds / 60, 1)} Minuten alt.",
                    repair_reason=f"stale_platform_{platform}",
                    repair_action=_repair_kickstart,
                )
        if not isinstance(payload, dict):
            continue
        status = str(payload.get("status") or "")
        reasons = str(payload.get("reasons") or "")
        if status == "ok":
            _clear_repair_state(
                prefixes=(
                    f"missing_platform_{platform}",
                    f"stale_platform_{platform}",
                    f"platform_status_{platform}_",
                    f"platform_reason_{platform}",
                )
            )
        elif status:
            if status in NON_REPAIRABLE_STATUSES:
                _clear_repair_state(f"platform_status_{platform}_{status}")
                _alert(
                    f"platform_status_{platform}_{status}",
                    "Browser-Copilot braucht Login/Account-Freigabe",
                    f"{platform}: status={status}. Letzte Zeile: {line[:500]}",
                )
                continue
            if _suppress_repair_while_running(
                f"platform_status_{platform}_{status}",
                runtime_seconds,
                status=status,
            ):
                continue
            _repair_or_alert(
                f"platform_status_{platform}_{status}",
                "Browser-Copilot Fehler",
                f"{platform}: status={status}. Letzte Zeile: {line[:500]}",
                repair_reason=f"platform_status_{platform}_{status}",
                repair_action=_repair_kickstart,
            )
        if any(token in reasons for token in CRITICAL_REASON_TOKENS):
            if any(token in reasons for token in NON_REPAIRABLE_REASON_TOKENS):
                _clear_repair_state(f"platform_reason_{platform}")
                _alert(
                    f"platform_reason_{platform}",
                    "Browser-Copilot braucht Login/Account-Freigabe",
                    f"{platform}: nicht automatisch reparierbarer Grund im letzten Cycle: {reasons[:500]}",
                )
                continue
            if _suppress_repair_while_running(f"platform_reason_{platform}", runtime_seconds):
                continue
            _repair_or_alert(
                f"platform_reason_{platform}",
                "Browser-Copilot braucht Aufmerksamkeit",
                f"{platform}: kritischer Grund im letzten Cycle: {reasons[:500]}",
                repair_reason=f"platform_reason_{platform}",
                repair_action=_repair_kickstart,
            )

    if os.environ.get("BROWSER_COPILOT_MIRROR_SSH_TARGET", "").strip():
        last_mirror_at = snapshot.get("last_mirror_at")
        if isinstance(last_mirror_at, datetime):
            _clear_repair_state("missing_mirror", "mirror_error")
            mirror_age = (_now() - last_mirror_at).total_seconds()
            if mirror_age > MAX_IDLE_SECONDS:
                if not _suppress_repair_while_running(
                    "stale_mirror",
                    runtime_seconds,
                    age_seconds=round(mirror_age, 1),
                ):
                    _repair_or_alert(
                        "stale_mirror",
                        "Browser-Copilot Mirror hängt",
                        f"Letzter Dashboard-Mirror ist {round(mirror_age / 60, 1)} Minuten alt.",
                        repair_reason="stale_mirror",
                        repair_action=_repair_mirror_once,
                    )
            else:
                _clear_repair_state("stale_mirror")
        else:
            if _suppress_repair_while_running("missing_mirror", runtime_seconds):
                return
            _repair_or_alert(
                "missing_mirror",
                "Browser-Copilot Mirror fehlt",
                "Mirror ist konfiguriert, aber es gibt noch keinen browser_copilot_mirror_done Logeintrag.",
                repair_reason="missing_mirror",
                repair_action=_repair_mirror_once,
            )
        mirror_error = snapshot.get("last_mirror_error")
        if isinstance(mirror_error, dict):
            error_stamp = mirror_error.get("stamp")
            if not isinstance(last_mirror_at, datetime) or (
                isinstance(error_stamp, datetime) and error_stamp > last_mirror_at
            ):
                _repair_or_alert(
                    "mirror_error",
                    "Browser-Copilot Mirror Fehler",
                    str(mirror_error.get("line") or "")[:500],
                    repair_reason="mirror_error",
                    repair_action=_repair_mirror_once,
                )
            else:
                _clear_repair_state("mirror_error")

    last_send_at = snapshot.get("last_send_at")
    if not _in_business_hours():
        _log("watchdog_no_send_check_suppressed_outside_business_hours")
        return

    if isinstance(last_send_at, datetime):
        send_age = _business_seconds_since(last_send_at)
        if send_age > MAX_NO_SEND_SECONDS:
            if _recent_platforms_ok(snapshot):
                _clear_repair_state("no_verified_send")
                _log(
                    "watchdog_no_send_suppressed_platforms_ok",
                    business_send_age_seconds=round(send_age, 1),
                )
                return
            if _suppress_repair_while_running(
                "no_verified_send",
                runtime_seconds,
                business_send_age_seconds=round(send_age, 1),
            ):
                return
            _repair_or_alert(
                "no_verified_send",
                "Browser-Copilot ohne Sends",
                f"Seit {round(send_age / 3600, 1)} aktiven Geschäfts-Stunden gab es keinen verifizierten Browser-Send. Das kann ok sein, wenn keine warmen Antworten da sind, sollte aber gecheckt werden.",
                repair_reason="no_verified_send",
                repair_action=_repair_kickstart,
            )
        else:
            _clear_repair_state("no_verified_send")
    elif LOG_PATH.exists():
        today_start, _ = _business_window(_local_now())
        active_seconds_today = max(0.0, (_local_now() - today_start).total_seconds())
        if active_seconds_today > MAX_NO_SEND_SECONDS:
            if _recent_platforms_ok(snapshot):
                _clear_repair_state("no_verified_send_ever")
                _log(
                    "watchdog_no_send_ever_suppressed_platforms_ok",
                    active_seconds_today=round(active_seconds_today, 1),
                )
                return
            if _suppress_repair_while_running(
                "no_verified_send_ever",
                runtime_seconds,
                active_seconds_today=round(active_seconds_today, 1),
            ):
                return
            _repair_or_alert(
                "no_verified_send_ever",
                "Browser-Copilot ohne Sends",
                "Im aktuellen Daemon-Log wurde heute noch kein verifizierter Browser-Send gefunden.",
                repair_reason="no_verified_send_ever",
                repair_action=_repair_kickstart,
            )


def main() -> int:
    ok, output = _launchctl_print()
    if not ok:
        _bootstrap_if_needed(output)
        ok, output = _launchctl_print()
    if not ok:
        _log("watchdog_main_unavailable", output=output.strip()[:240])
        return 1

    if not _is_running(output):
        _kickstart("not_running")
        return 0

    snapshot = _daemon_log_snapshot()
    last_done = snapshot.get("last_done_at")
    if last_done is None:
        if LOG_PATH.exists():
            idle_seconds = _now().timestamp() - LOG_PATH.stat().st_mtime
            if idle_seconds > MAX_IDLE_SECONDS:
                _repair_or_alert(
                    "no_platform_done_log",
                    "Browser-Copilot hängt",
                    f"Log existiert, aber kein platform_done seit {round(idle_seconds / 60, 1)} Minuten.",
                    repair_reason="no_platform_done_log",
                    repair_action=_repair_kickstart,
                )
        else:
            _repair_or_alert(
                "missing_main_log",
                "Browser-Copilot Log fehlt",
                str(LOG_PATH),
                repair_reason="missing_main_log",
                repair_action=_repair_kickstart,
            )
        return 0

    assert isinstance(last_done, datetime)
    age_seconds = (_now() - last_done).total_seconds()
    runtime_seconds = _process_runtime_seconds(_running_pid(output))
    if age_seconds > MAX_IDLE_SECONDS:
        if _run_in_progress(runtime_seconds):
            _log(
                "watchdog_stale_done_suppressed_running",
                last_done=last_done.isoformat(),
                age_seconds=round(age_seconds, 1),
                runtime_seconds=round(runtime_seconds, 1),
                grace_seconds=RUN_GRACE_SECONDS,
            )
            return 0
        _repair_or_alert(
            "stale_platform_done",
            "Browser-Copilot hängt",
            f"Letzter platform_done ist {round(age_seconds / 60, 1)} Minuten alt. Watchdog startet neu.",
            repair_reason="stale_platform_done",
            repair_action=_repair_kickstart,
        )
        return 0

    _clear_repair_state("no_platform_done_log", "missing_main_log", "stale_platform_done")
    _alert_on_log_issues(snapshot, runtime_seconds)
    _log("watchdog_ok", last_done=last_done.isoformat(), age_seconds=round(age_seconds, 1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
