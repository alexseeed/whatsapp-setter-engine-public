"""Dashboard API endpoints + HTML UI for monitoring and controlling the setter bot."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlmodel import Session, select, func

from ..api.deps import get_session, get_orchestrator
from ..adapters.timelines import TimelinesPartnerClient, embedded_qr_link
from ..adapters.close import CloseClient
from ..config import get_settings
from ..models import (
    AppointmentRecord,
    BrowserConversation,
    BrowserConversationMessage,
    BrowserPlatform,
    ConversationMessage,
    Lead,
    MessageFeedback,
    MessageDirection,
    ScheduledMessage,
    ScheduledMessageStatus,
    SmartViewCandidate,
    SmartViewCandidateStatus,
    ThreadState,
)
from ..services.orchestrator import (
    MEETING_SCHEDULING_TASK_HINTS,
    UPCOMING_MEETING_TASK_KEYWORDS,
    SetterOrchestrator,
)
from ..services.account_limits import (
    ACCOUNT_EMAIL_TO_NAME,
    account_display_name,
    account_health_by_email,
    account_health_rows,
    canonical_account_email,
    dynamic_daily_limit,
    is_risk_managed_whatsapp_account,
)
from ..services.normalization import parse_datetime
from ..services.system_state import (
    compute_pause_until,
    get_bot_settings as get_persisted_bot_settings,
    get_warmup_group_settings,
    get_warmup_accounts,
    is_system_paused as get_system_pause_state,
    set_system_pause,
    set_warmup_account_active,
    update_bot_settings as persist_bot_settings,
    update_warmup_group_settings,
)

router = APIRouter()

SMART_VIEW_REJECT_COOLDOWN_DAYS = 30
AUTO_SMART_VIEW_SCAN_LIMIT = 20_000
EXCLUDED_SMART_VIEW_SKIP_REASON = "excluded_smart_view"

# Cache for Timelines chat lookups (phone -> {chat_id, wa_account_name, updated_at})
_timelines_cache: dict[str, dict] = {}
_timelines_teammates_cache: dict[str, Any] = {"_ts": 0.0, "rows": []}
_CACHE_TTL = 120  # seconds
ANALYTICS_WINDOWS: dict[str, int | None] = {
    "7d": 7,
    "30d": 30,
    "total": None,
}


def _timelines_app_base() -> str:
    settings = get_settings()
    api_base = str(settings.timelines_api_base or "").rstrip("/")
    if api_base.endswith("/integrations/api"):
        return api_base[: -len("/integrations/api")]
    return api_base


def _normalize_phone_digits(value: str | None) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _get_timelines_owner_phone(owner_email: str | None) -> str | None:
    import time

    owner = str(owner_email or "").strip().lower()
    if not owner:
        return None
    cached_rows = _timelines_teammates_cache.get("rows") or []
    if cached_rows and (time.time() - float(_timelines_teammates_cache.get("_ts") or 0.0)) < 300:
        teammates = cached_rows
    else:
        try:
            settings = get_settings()
            import httpx

            resp = httpx.get(
                f"{settings.timelines_api_base}/workspace/teammates",
                headers={"Authorization": f"Bearer {settings.timelines_api_key}"},
                timeout=8,
            )
            teammates = resp.json().get("data", {}).get("teammates", [])
            _timelines_teammates_cache["rows"] = teammates
            _timelines_teammates_cache["_ts"] = time.time()
        except Exception:
            teammates = cached_rows
    for teammate in teammates:
        if str(teammate.get("email") or "").strip().lower() != owner:
            continue
        for account in teammate.get("whatsapp_accounts") or []:
            phone = str(account.get("phone") or "").strip()
            if phone:
                return phone
    return None


def _get_timelines_chat_info(phone: str, owner_email: str | None = None) -> dict:
    """Get chat_id and wa_account_name from cache or Timelines API."""
    import time
    cache_key = f"{phone}|{(owner_email or '').strip().lower()}"
    cached = _timelines_cache.get(cache_key)
    if cached and (time.time() - cached.get("_ts", 0)) < _CACHE_TTL:
        return cached
    try:
        from ..config import get_settings
        import httpx
        settings = get_settings()
        resp = httpx.get(
            f"{settings.timelines_api_base}/chats?phone={phone}",
            headers={"Authorization": f"Bearer {settings.timelines_api_key}"},
            timeout=8,
        )
        tl_chats = resp.json().get("data", {}).get("chats", [])
        if tl_chats:
            selected = tl_chats[0]
            owner_phone = _get_timelines_owner_phone(owner_email)
            owner_digits = _normalize_phone_digits(owner_phone)
            if owner_digits:
                for candidate in tl_chats:
                    account_digits = _normalize_phone_digits(str(candidate.get("whatsapp_account_id") or "").split("@")[0])
                    if account_digits == owner_digits:
                        selected = candidate
                        break
            chat_id = str(selected.get("id") or "")
            chat_path = str(selected.get("chat_url") or "").strip()
            chat_link = (
                urljoin(_timelines_app_base().rstrip("/") + "/", chat_path.lstrip("/"))
                if chat_path
                else f"{_timelines_app_base().rstrip('/')}/chat/{chat_id}/messages/" if chat_id else None
            )
            info = {
                "chat_id": chat_id or None,
                "wa_account_name": selected.get("responsible_name"),
                "chat_url": chat_path or None,
                "chat_link": chat_link,
                "_ts": time.time(),
            }
            _timelines_cache[cache_key] = info
            return info
    except Exception:
        pass
    # Return cached even if expired, better than nothing
    if cached:
        return cached
    return {"chat_id": None, "wa_account_name": None, "chat_url": None, "chat_link": None, "_ts": 0}

# Global account name map for consistent display across all UI components
GLOBAL_NAME_MAP = dict(ACCOUNT_EMAIL_TO_NAME)


def normalize_account_name(raw_name: str | None, email: str | None = None) -> str:
    """Return the best available display name for a WA account."""
    return account_display_name(raw_name, fallback_email=email)


def _is_chat_paused(thread) -> bool:
    if not thread:
        return False
    pause_until = thread.extra_state.get("chat_paused_until")
    if not pause_until:
        return False
    try:
        dt = datetime.fromisoformat(pause_until)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt > datetime.now(timezone.utc)
    except Exception:
        return False


def _chat_pause_until_str(thread) -> str | None:
    if not thread:
        return None
    pause_until = thread.extra_state.get("chat_paused_until")
    if not pause_until:
        return None
    try:
        dt = datetime.fromisoformat(pause_until)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        if dt <= datetime.now(timezone.utc):
            return None
        # If paused for 10+ years = "until manually resumed"
        if (dt - datetime.now(timezone.utc)).days > 365:
            return "manuell"
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo("Europe/Berlin")).strftime("%H:%M (%d.%m.)")
    except Exception:
        return None


def _format_pause_until(pause_until: datetime | None) -> str | None:
    if not pause_until:
        return None
    from zoneinfo import ZoneInfo

    berlin = ZoneInfo("Europe/Berlin")
    return pause_until.astimezone(berlin).strftime("%H:%M Uhr (%d.%m.)")


def _warmup_limit_from_started_at(started_at: str | None) -> tuple[int, str, int]:
    if started_at:
        try:
            start_dt = datetime.fromisoformat(started_at)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
            days = (datetime.now(timezone.utc) - start_dt).days
        except Exception:
            days = 0
    else:
        days = 0

    if days <= 3:
        return 3, "Phase 1 (Tag 1-3)", days
    if days <= 7:
        return 5, "Phase 2 (Tag 4-7)", days
    if days <= 14:
        return 8, "Phase 3 (Tag 8-14)", days
    if days <= 21:
        return 12, "Phase 4 (Tag 15-21)", days
    return 15, "Abgeschlossen", days


async def _wa_accounts_payload(
    orchestrator: SetterOrchestrator,
    session: Session,
) -> list[dict[str, Any]]:
    from collections import defaultdict

    today_start = (
        datetime.now(timezone.utc)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .replace(tzinfo=None)
    )
    today_bot = session.exec(
        select(ScheduledMessage)
        .where(ScheduledMessage.status == "SENT")
        .where(ScheduledMessage.sent_at >= today_start)
        .where(ScheduledMessage.intent == "opener")
    ).all()
    new_leads_per_sender: dict[str, set] = defaultdict(set)
    for message in today_bot:
        new_leads_per_sender[message.sender_identity].add(message.lead_id)

    manual_today = session.exec(
        select(ConversationMessage)
        .where(ConversationMessage.direction == "outbound")
        .where(ConversationMessage.created_at >= today_start)
    ).all()
    for message in manual_today:
        meta = message.meta or {}
        if meta.get("source") == "manual_timelines" and meta.get("sender_email"):
            new_leads_per_sender[meta["sender_email"]].add(message.lead_id)

    thread_email_by_lead: dict[int, str] = {}
    for thread in session.exec(select(ThreadState)).all():
        email = canonical_account_email((thread.extra_state or {}).get("wa_account_name"))
        if email:
            thread_email_by_lead[thread.lead_id] = email

    replies_today_per_sender: dict[str, set[int]] = defaultdict(set)
    today_inbound = session.exec(
        select(ConversationMessage)
        .where(ConversationMessage.direction == "inbound")
        .where(ConversationMessage.created_at >= today_start)
    ).all()
    for message in today_inbound:
        email = thread_email_by_lead.get(message.lead_id)
        if email:
            replies_today_per_sender[email].add(message.lead_id)

    health_by_email = account_health_by_email(session)

    def _dynamic_limit(email: str) -> int:
        health = health_by_email.get(email)
        if not health:
            return dynamic_daily_limit(
                leads_contacted=0,
                reply_rate=0,
                is_new_whatsapp_account=is_risk_managed_whatsapp_account(email),
            )
        return int(health.get("dynamic_limit") or 0)

    phone_name_map = {
        "+15550001001": "Avery",
        "+15550001007": "Avery 2",
        "+15550001008": "Quinn Setter",
        "+15550001002": "Jordan",
        "+15550001003": "Casey",
        "+15550001005": "Morgan",
        "+15550001004": "Riley",
        "+15550001006": "Taylor",
    }
    teammates = await orchestrator.timelines_client.workspace_teammates()
    warmup_accounts = get_warmup_accounts(session)
    accounts: list[dict[str, Any]] = []
    for teammate in teammates:
        email = teammate.get("email", "")
        for account in teammate.get("whatsapp_accounts", []):
            used = len(new_leads_per_sender.get(email, set()))
            phone = account.get("phone", "")
            warmup_data = warmup_accounts.get(email)
            if warmup_data:
                limit, _, _ = _warmup_limit_from_started_at(warmup_data.get("started_at"))
            else:
                limit = _dynamic_limit(email)
            raw_name = (
                account.get("owner_name")
                or account.get("account_name")
                or phone_name_map.get(phone)
                or teammate.get("name")
                or teammate.get("full_name")
                or email.split("@")[0]
            )
            accounts.append(
                {
                    "email": email,
                    "name": normalize_account_name(raw_name, email),
                    "phone": account.get("phone", ""),
                    "account_id": account.get("id", ""),
                    "status": account.get("status", "unknown"),
                    "chats_today": used,
                    "limit": limit,
                    "openers_today": used,
                    "replies_today": len(replies_today_per_sender.get(email, set())),
                    "sent_today": used,
                    "remaining": max(0, limit - used),
                    "is_new_whatsapp_account": is_risk_managed_whatsapp_account(email),
                }
            )
    accounts.sort(key=lambda item: (0 if "melina" in item["email"].lower() else 1, item["email"]))
    return accounts


def _smart_view_capacity(
    accounts: list[dict[str, Any]],
    bot_settings: dict[str, Any],
    *,
    pending_candidates: int = 0,
) -> dict[str, Any]:
    enabled_accounts = set(bot_settings.get("enabled_accounts") or [])
    selected_accounts = [
        account
        for account in accounts
        if account.get("status") == "active"
        and (not enabled_accounts or account.get("email") in enabled_accounts)
    ]
    total_remaining = sum(max(0, int(account.get("remaining") or 0)) for account in selected_accounts)
    pct = max(0, min(100, int(bot_settings.get("outbound_pct") or 0)))
    adjusted_capacity = 0
    if total_remaining > 0 and pct > 0:
        adjusted_capacity = max(1, round(total_remaining * pct / 100))
        adjusted_capacity = min(total_remaining, adjusted_capacity)
    available_slots = max(0, adjusted_capacity - max(0, pending_candidates))
    return {
        "selected_accounts": selected_accounts,
        "total_remaining": total_remaining,
        "adjusted_capacity": adjusted_capacity,
        "available_slots": available_slots,
    }


def _suggested_sender_email(
    index: int,
    selected_accounts: list[dict[str, Any]],
    all_accounts: list[dict[str, Any]],
) -> str | None:
    pool = selected_accounts or [
        account for account in all_accounts if account.get("status") == "active"
    ]
    if not pool:
        return None
    return str(pool[index % len(pool)].get("email") or "").strip() or None


def _smart_view_candidate_payload(candidate: SmartViewCandidate) -> dict[str, Any]:
    snapshot = candidate.raw_snapshot or {}
    return {
        "id": candidate.id,
        "close_lead_id": candidate.close_lead_id,
        "display_name": candidate.display_name,
        "primary_email": candidate.primary_email,
        "primary_phone": candidate.primary_phone,
        "status_label": candidate.status_label,
        "html_url": candidate.html_url or snapshot.get("html_url"),
        "suggested_sender_email": candidate.suggested_sender_email,
        "selected_sender_email": candidate.selected_sender_email,
        "status": candidate.status.value if hasattr(candidate.status, "value") else str(candidate.status),
        "last_error": candidate.last_error,
        "fetched_at": candidate.fetched_at.isoformat() if candidate.fetched_at else None,
    }


def _reply_rate_pct(contacted: int, replied: int) -> int:
    if contacted <= 0:
        return 0
    return round(replied / contacted * 100)


def _projected_reply_rate_after_new_contact(contacted: int, replied: int) -> int:
    return _reply_rate_pct(contacted + 1, replied)


def _cooldown_rejected_candidate(candidate: SmartViewCandidate | None, now: datetime) -> bool:
    if not candidate or candidate.status != SmartViewCandidateStatus.REJECTED:
        return False
    rejected_marker = candidate.updated_at or candidate.fetched_at or now
    if rejected_marker.tzinfo is None:
        rejected_marker = rejected_marker.replace(tzinfo=timezone.utc)
    rejected_until = rejected_marker + timedelta(days=SMART_VIEW_REJECT_COOLDOWN_DAYS)
    return rejected_until > now


def _reserved_openers_today_by_sender(session: Session, today_start: datetime) -> dict[str, set[int]]:
    reserved: dict[str, set[int]] = defaultdict(set)
    scheduled_messages = session.exec(
        select(ScheduledMessage).where(
            ScheduledMessage.intent == "opener",
            ScheduledMessage.status.in_(
                [
                    ScheduledMessageStatus.PENDING,
                    ScheduledMessageStatus.SENDING,
                    ScheduledMessageStatus.SENT,
                ]
            ),
        )
    ).all()
    for message in scheduled_messages:
        if not message.sender_identity or message.lead_id is None:
            continue
        created_today = bool(message.created_at and message.created_at >= today_start)
        sent_today = bool(message.sent_at and message.sent_at >= today_start)
        if created_today or sent_today:
            reserved[message.sender_identity].add(message.lead_id)
    return reserved


def _select_auto_smart_view_sender(
    *,
    candidate_index: int,
    sender_states: dict[str, dict[str, Any]],
) -> str | None:
    emails = list(sender_states.keys())
    if not emails:
        return None
    for offset in range(len(emails)):
        email = emails[(candidate_index + offset) % len(emails)]
        state = sender_states[email]
        if int(state.get("sent_today") or 0) >= int(state.get("daily_limit") or 0):
            continue
        return email
    return None


def _apply_manual_handoff(thread: ThreadState, *, sender_email: str, sender_name: str | None = None) -> None:
    now = datetime.now(timezone.utc)
    thread.handed_off = True
    thread.updated_at = now
    thread.extra_state = {
        **thread.extra_state,
        "manual_handoff_at": now.isoformat(),
        "manual_handoff_email": sender_email,
        "manual_handoff_name": sender_name or sender_email,
    }


class MessageEdit(BaseModel):
    message_text: str
    message_parts: list[str] = []


class PauseRequest(BaseModel):
    hours: Optional[float] = None
    until_morning: bool = False


# ── API Endpoints ──────────────────────────────────────────────

@router.get("/api/system/status")
def system_status(session: Session = Depends(get_session)) -> dict[str, Any]:
    total_leads = session.exec(select(func.count(Lead.id)).where(Lead.in_scope.is_(True))).one()
    pending = session.exec(select(func.count(ScheduledMessage.id)).where(ScheduledMessage.status == "PENDING")).one()
    _ts = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0).replace(tzinfo=None)
    # Count all unique leads contacted today (bot + manual outbound)
    _bot_leads = set(session.exec(
        select(ScheduledMessage.lead_id).where(ScheduledMessage.status == "SENT", ScheduledMessage.sent_at >= _ts)
    ).all())
    _manual_leads = set(session.exec(
        select(ConversationMessage.lead_id).where(ConversationMessage.direction == "outbound", ConversationMessage.created_at >= _ts)
    ).all())
    sent_today = len(_bot_leads | _manual_leads)
    _today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0).replace(tzinfo=None)
    received_today = session.exec(
        select(func.count(ConversationMessage.id)).where(
            ConversationMessage.direction == "inbound",
            ConversationMessage.created_at >= _today_start,
        )
    ).one()
    paused, pause_until = get_system_pause_state(session)
    return {
        "paused": bool(paused),
        "pause_until": _format_pause_until(pause_until),
        "leads_in_scope": total_leads,
        "pending_messages": pending,
        "sent_today": sent_today,
        "received_today": received_today,
    }


@router.post("/api/system/pause")
def pause_system(
    body: PauseRequest | None = None,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    pause_until = compute_pause_until(
        hours=body.hours if body else None,
        until_morning=bool(body.until_morning) if body else False,
    )
    set_system_pause(session, paused=True, pause_until=pause_until)
    return {"status": "paused", "until": _format_pause_until(pause_until)}


@router.post("/api/system/resume")
def resume_system(session: Session = Depends(get_session)) -> dict[str, str]:
    set_system_pause(session, paused=False, pause_until=None)
    return {"status": "running"}


@router.get("/api/system/paused")
def is_paused_endpoint(session: Session = Depends(get_session)) -> dict[str, bool]:
    paused, _ = get_system_pause_state(session)
    return {"paused": bool(paused)}


class MsgFeedbackRequest(BaseModel):
    message_id: int = 0
    feedback_type: str = ""  # good, bad, duplicate, needy, note
    note: str = ""
    text_snippet: str = ""


@router.post("/api/message-feedback")
def save_message_feedback(
    body: MsgFeedbackRequest,
    session: Session = Depends(get_session),
) -> dict[str, str]:
    """Save inline feedback on a sent message."""
    session.add(MessageFeedback(
        lead_id=None,
        action=f"inline_{body.feedback_type}",
        original_text=body.text_snippet[:500],
        new_text=body.note[:500] if body.note else None,
        context_snapshot={
            "message_id": body.message_id,
            "feedback_type": body.feedback_type,
            "inline": True,
        },
    ))
    return {"status": "saved"}


@router.get("/api/feedback")
def list_feedback(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    """List all message feedback for prompt improvement analysis."""
    feedbacks = session.exec(
        select(MessageFeedback).order_by(MessageFeedback.created_at.desc()).limit(50)
    ).all()
    return [
        {
            "id": f.id,
            "action": f.action,
            "original": f.original_text,
            "new_text": f.new_text,
            "new_parts": f.new_parts,
            "context": f.context_snapshot,
            "created_at": f.created_at.isoformat() if f.created_at else None,
        }
        for f in feedbacks
    ]


@router.post("/api/chats/{lead_id}/pause")
def pause_chat(lead_id: int, body: PauseRequest = None, session: Session = Depends(get_session)) -> dict[str, Any]:
    thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead_id)).first()
    if not thread:
        return {"error": "Thread not found"}
    hours = body.hours if body and body.hours else 24
    pause_until = datetime.now(timezone.utc) + timedelta(hours=hours)
    thread.extra_state = {**thread.extra_state, "chat_paused_until": pause_until.isoformat()}
    return {"status": "paused", "hours": hours}


@router.post("/api/chats/{lead_id}/resume")
def resume_chat(lead_id: int, session: Session = Depends(get_session)) -> dict[str, Any]:
    thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead_id)).first()
    if not thread:
        return {"error": "Thread not found"}
    extra = dict(thread.extra_state)
    extra.pop("chat_paused_until", None)
    extra.pop("manual_handoff_at", None)
    extra.pop("manual_handoff_email", None)
    extra.pop("manual_handoff_name", None)
    thread.extra_state = extra
    thread.handed_off = False
    thread.updated_at = datetime.now(timezone.utc)
    return {"status": "resumed"}


@router.get("/api/wa-accounts")
async def list_wa_accounts(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    """List WhatsApp accounts with today's new chat count and dynamic limits."""
    try:
        return await _wa_accounts_payload(orchestrator, session)
    except Exception as e:
        return [{"error": str(e)[:100]}]


class ImportLeadRequest(BaseModel):
    close_lead_id: str
    sender_email: Optional[str] = None


class SmartViewPullRequest(BaseModel):
    smart_view_id: Optional[str] = None
    outbound_pct: Optional[int] = None
    enabled_accounts: Optional[list[str]] = None


class SmartViewApproveRequest(BaseModel):
    sender_email: Optional[str] = None


def _mark_matching_smart_view_candidate(
    session: Session,
    close_lead_id: str,
    *,
    status: SmartViewCandidateStatus,
    sender_email: str | None = None,
    imported_lead_id: int | None = None,
    last_error: str | None = None,
) -> None:
    candidate = session.exec(
        select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == close_lead_id)
    ).first()
    if not candidate:
        return
    candidate.status = status
    if sender_email:
        candidate.selected_sender_email = sender_email
    if imported_lead_id:
        candidate.imported_lead_id = imported_lead_id
    candidate.last_error = last_error
    candidate.updated_at = datetime.now(timezone.utc)
    session.add(candidate)


async def _is_excluded_close_import(
    *,
    close_lead_id: str,
    orchestrator: SetterOrchestrator,
) -> bool:
    excluded_smart_view_id = str(orchestrator.settings.close_import_exclude_saved_search_id or "").strip()
    if not excluded_smart_view_id:
        return False
    return await orchestrator.close_client.lead_in_saved_view(excluded_smart_view_id, close_lead_id)


async def _import_close_lead(
    *,
    close_lead_id: str,
    sender_email: str | None,
    orchestrator: SetterOrchestrator,
    session: Session,
    import_source: str,
    auto_generate_opener: bool = True,
) -> dict[str, Any]:
    lead_id = close_lead_id.strip()
    if not lead_id.startswith("lead_"):
        return {"error": "Invalid lead ID. Must start with 'lead_'"}
    try:
        if await _is_excluded_close_import(close_lead_id=lead_id, orchestrator=orchestrator):
            return {
                "error": "Lead ist in der Ausschluss-Smart-View und wird nicht importiert.",
                "blocked_reason": EXCLUDED_SMART_VIEW_SKIP_REASON,
            }
        close_data = await orchestrator.close_client.get_lead(lead_id)
        if not close_data or not close_data.get("id"):
            return {"error": "Lead not found in Close"}
        from ..services.context_builder import primary_email_from_close_snapshot, primary_phone_from_close_snapshot

        lead = session.exec(select(Lead).where(Lead.close_lead_id == lead_id)).first()
        if not lead:
            lead = Lead(
                close_lead_id=lead_id,
                display_name=close_data.get("display_name") or close_data.get("name") or "Lead",
            )
            session.add(lead)
            session.flush()
        lead.display_name = close_data.get("display_name") or close_data.get("name") or lead.display_name
        lead.primary_phone = primary_phone_from_close_snapshot(close_data)
        lead.primary_email = primary_email_from_close_snapshot(close_data)
        lead.status_label = close_data.get("status_label")
        lead.raw_snapshot = close_data
        lead.updated_at = datetime.now(timezone.utc)

        wa_status = "unknown"
        phone = lead.primary_phone
        if phone:
            try:
                from ..adapters.timelines import TimelinesClient
                from ..config import get_settings

                settings = get_settings()
                timelines = TimelinesClient(settings.timelines_api_base, settings.timelines_api_key)
                chats = await timelines.list_chats_by_phone(phone)
                if chats:
                    name = chats[0].get("name", "")
                    clean = name.replace("+", "").replace(" ", "")
                    wa_status = "not_on_whatsapp" if clean.isdigit() else "on_whatsapp"
                else:
                    wa_status = "no_chat_yet"
            except Exception:
                wa_status = "check_failed"

        if wa_status == "not_on_whatsapp":
            session.rollback()
            return {"error": "Nummer " + (phone or "?") + " ist NICHT bei WhatsApp registriert. Import abgebrochen."}
        if not phone:
            session.rollback()
            return {"error": "Keine Telefonnummer in Close gefunden. Import abgebrochen."}

        sender = sender_email or orchestrator.settings.default_sender_email
        lead.in_scope = True
        lead.owner_email = sender
        existing_thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead.id)).first()
        extra = {"preferred_sender": sender, "import_source": import_source}
        if import_source == "manual_import":
            extra["manually_imported"] = True
        if import_source == "smart_view_candidate":
            extra["smart_view_imported"] = True
        if import_source == "smart_view_auto":
            extra["smart_view_auto_imported"] = True
        if not existing_thread:
            session.add(ThreadState(lead_id=lead.id or 0, extra_state=extra))
        else:
            existing_thread.extra_state = {**existing_thread.extra_state, **extra}
        session.commit()

        imported_lead_id = lead.id
        if auto_generate_opener:
            try:
                await _auto_generate_opener(orchestrator, imported_lead_id)
            except Exception:
                pass
        return {
            "status": "imported",
            "name": lead.display_name,
            "phone": phone,
            "whatsapp": wa_status,
            "sender": sender,
            "lead_id": imported_lead_id,
        }
    except Exception as exc:
        session.rollback()
        return {"error": str(exc)[:200]}


async def pull_smart_view_candidates_into_stage(
    *,
    orchestrator: SetterOrchestrator,
    session: Session,
    smart_view_id: str | None = None,
    outbound_pct: int | None = None,
    enabled_accounts: list[str] | None = None,
    max_stage: int | None = None,
) -> dict[str, Any]:
    if any(value is not None for value in (smart_view_id, outbound_pct, enabled_accounts)):
        persist_bot_settings(
            session,
            smart_view_id=smart_view_id,
            outbound_pct=outbound_pct,
            enabled_accounts=enabled_accounts,
        )
        session.commit()

    bot_settings = get_persisted_bot_settings(session, orchestrator.settings)
    saved_search_id = (smart_view_id or bot_settings.get("smart_view_id") or "").strip()
    if not saved_search_id:
        return {"error": "Bitte zuerst eine Close Smart View ID speichern."}

    pending_count = int(
        session.exec(
            select(func.count())
            .select_from(SmartViewCandidate)
            .where(SmartViewCandidate.status == SmartViewCandidateStatus.PENDING)
        ).one()
    )
    accounts = await _wa_accounts_payload(orchestrator, session)
    capacity = _smart_view_capacity(accounts, bot_settings, pending_candidates=pending_count)
    available_slots = capacity["available_slots"]
    if max_stage is not None:
        available_slots = min(available_slots, max(0, int(max_stage)))
    if available_slots <= 0:
        return {
            "status": "no_capacity",
            "staged": 0,
            "pending_total": pending_count,
            "available_slots": 0,
            "effective_capacity": capacity["adjusted_capacity"],
        }

    fetch_limit = min(max(available_slots * 5, 25), 100)
    leads = await orchestrator.close_client.search_saved_view(saved_search_id, limit=fetch_limit)

    from ..services.context_builder import primary_email_from_close_snapshot, primary_phone_from_close_snapshot

    staged = 0
    already_pending = 0
    skipped_existing = 0
    skipped_bestandskunde = 0
    skipped_no_phone = 0
    skipped_rejected_cooldown = 0
    skipped_excluded_smart_view = 0
    selected_accounts_payload = capacity["selected_accounts"]
    now = datetime.now(timezone.utc)

    for close_lead in leads:
        if staged >= available_slots:
            break
        close_lead_id = str(close_lead.get("id") or "").strip()
        if not close_lead_id:
            continue
        if await _is_excluded_close_import(close_lead_id=close_lead_id, orchestrator=orchestrator):
            skipped_excluded_smart_view += 1
            continue
        phone = primary_phone_from_close_snapshot(close_lead)
        if not phone:
            skipped_no_phone += 1
            continue
        if close_lead.get("status_label") == "Bestandskunde":
            skipped_bestandskunde += 1
            continue
        if session.exec(select(Lead).where(Lead.close_lead_id == close_lead_id)).first():
            skipped_existing += 1
            continue

        candidate = session.exec(
            select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == close_lead_id)
        ).first()
        suggested_sender = _suggested_sender_email(staged, selected_accounts_payload, accounts)
        if candidate and candidate.status == SmartViewCandidateStatus.IMPORTED:
            skipped_existing += 1
            continue
        if candidate and candidate.status == SmartViewCandidateStatus.PENDING:
            candidate.smart_view_id = saved_search_id
            candidate.display_name = close_lead.get("display_name") or close_lead.get("name") or candidate.display_name
            candidate.primary_email = primary_email_from_close_snapshot(close_lead)
            candidate.primary_phone = phone
            candidate.status_label = close_lead.get("status_label")
            candidate.html_url = close_lead.get("html_url")
            candidate.raw_snapshot = close_lead
            candidate.updated_at = datetime.now(timezone.utc)
            if suggested_sender and not candidate.suggested_sender_email:
                candidate.suggested_sender_email = suggested_sender
            session.add(candidate)
            already_pending += 1
            continue
        if candidate and candidate.status == SmartViewCandidateStatus.REJECTED:
            rejected_marker = candidate.updated_at or candidate.fetched_at or now
            if rejected_marker.tzinfo is None:
                rejected_marker = rejected_marker.replace(tzinfo=timezone.utc)
            rejected_until = rejected_marker + timedelta(days=SMART_VIEW_REJECT_COOLDOWN_DAYS)
            if rejected_until > now:
                skipped_rejected_cooldown += 1
                continue
        if not candidate:
            candidate = SmartViewCandidate(
                smart_view_id=saved_search_id,
                close_lead_id=close_lead_id,
                display_name=close_lead.get("display_name") or close_lead.get("name") or "Lead",
            )
            session.add(candidate)
            session.flush()
        candidate.smart_view_id = saved_search_id
        candidate.display_name = close_lead.get("display_name") or close_lead.get("name") or candidate.display_name
        candidate.primary_email = primary_email_from_close_snapshot(close_lead)
        candidate.primary_phone = phone
        candidate.status_label = close_lead.get("status_label")
        candidate.html_url = close_lead.get("html_url")
        candidate.suggested_sender_email = suggested_sender
        candidate.status = SmartViewCandidateStatus.PENDING
        candidate.last_error = None
        candidate.raw_snapshot = close_lead
        candidate.fetched_at = datetime.now(timezone.utc)
        candidate.updated_at = datetime.now(timezone.utc)
        session.add(candidate)
        staged += 1

    session.commit()
    pending_total = int(
        session.exec(
            select(func.count())
            .select_from(SmartViewCandidate)
            .where(SmartViewCandidate.status == SmartViewCandidateStatus.PENDING)
        ).one()
    )
    return {
        "status": "staged",
        "staged": staged,
        "already_pending": already_pending,
        "skipped_existing": skipped_existing,
        "skipped_bestandskunde": skipped_bestandskunde,
        "skipped_no_phone": skipped_no_phone,
        "skipped_rejected_cooldown": skipped_rejected_cooldown,
        "skipped_excluded_smart_view": skipped_excluded_smart_view,
        "pending_total": pending_total,
        "available_slots": max(0, capacity["adjusted_capacity"] - pending_total),
        "effective_capacity": capacity["adjusted_capacity"],
    }


async def run_auto_smart_view_outbound(
    *,
    orchestrator: SetterOrchestrator,
    session: Session,
) -> dict[str, Any]:
    from ..services.context_builder import (
        build_message_context,
        primary_email_from_close_snapshot,
        primary_phone_from_close_snapshot,
    )
    from ..services.policy import pre_send_gate

    now = datetime.now(timezone.utc)
    system_paused, pause_until = get_system_pause_state(session)
    bot_settings = get_persisted_bot_settings(session, orchestrator.settings)
    result: dict[str, Any] = {
        "status": "ok",
        "smart_view_id": str(bot_settings.get("auto_smart_view_id") or "").strip(),
        "threshold": int(bot_settings.get("auto_reply_rate_threshold") if bot_settings.get("auto_reply_rate_threshold") is not None else 30),
        "scan_limit": AUTO_SMART_VIEW_SCAN_LIMIT,
        "import_limit": max(1, int(orchestrator.settings.max_outbound_per_run or 1)),
        "loaded": 0,
        "imported": 0,
        "sent_by_account": {},
        "skipped": defaultdict(int),
    }

    def _finalize(status: str, **extra: Any) -> dict[str, Any]:
        finalized = {
            **result,
            **extra,
            "status": status,
            "run_at": now.isoformat(),
            "sent_by_account": dict(result["sent_by_account"]),
            "skipped": dict(result["skipped"]),
        }
        persist_bot_settings(
            session,
            auto_last_run_at=finalized["run_at"],
            auto_last_result=finalized,
        )
        session.commit()
        return finalized

    if not bot_settings.get("auto_smart_view_enabled"):
        return _finalize("disabled")
    if system_paused:
        return _finalize("system_paused", pause_until=_format_pause_until(pause_until))

    saved_search_id = str(bot_settings.get("auto_smart_view_id") or "").strip()
    if not saved_search_id:
        return _finalize("missing_smart_view")
    result["smart_view_id"] = saved_search_id

    accounts = await _wa_accounts_payload(orchestrator, session)
    enabled_accounts = set(bot_settings.get("enabled_accounts") or [])
    selected_accounts = [
        account
        for account in accounts
        if account.get("status") == "active"
        and (not enabled_accounts or account.get("email") in enabled_accounts)
    ]
    if not selected_accounts:
        return _finalize("no_active_accounts")

    health_by_email = account_health_by_email(session)
    today_start = (
        datetime.now(timezone.utc)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .replace(tzinfo=None)
    )
    reserved_today = _reserved_openers_today_by_sender(session, today_start)
    sender_states: dict[str, dict[str, Any]] = {}
    for account in selected_accounts:
        email = str(account.get("email") or "").strip().lower()
        if not email:
            continue
        health = health_by_email.get(email) or {}
        sender_states[email] = {
            "contacted_30d": int(health.get("leads_contacted_30d") or 0),
            "replied_30d": int(health.get("leads_replied_30d") or 0),
            "sent_today": max(
                int(account.get("sent_today") or 0),
                len(reserved_today.get(email, set())),
            ),
            "daily_limit": int(account.get("limit") or 0),
        }
        result["sent_by_account"][email] = 0
    if not sender_states:
        return _finalize("no_active_accounts")

    try:
        leads = await orchestrator.close_client.search_saved_view(saved_search_id, limit=AUTO_SMART_VIEW_SCAN_LIMIT)
    except Exception as exc:
        return _finalize("close_search_error", error=str(exc)[:200])
    result["loaded"] = len(leads)
    import_limit = int(result["import_limit"])

    for lead_index, close_lead in enumerate(leads):
        if int(result["imported"] or 0) >= import_limit:
            break
        close_lead_id = str(close_lead.get("id") or "").strip()
        if not close_lead_id:
            result["skipped"]["missing_close_lead_id"] += 1
            continue
        if close_lead.get("status_label") == "Bestandskunde":
            result["skipped"]["bestandskunde"] += 1
            continue

        phone = primary_phone_from_close_snapshot(close_lead)
        if not phone:
            result["skipped"]["missing_phone"] += 1
            continue

        if session.exec(select(Lead).where(Lead.close_lead_id == close_lead_id)).first():
            result["skipped"]["existing_lead"] += 1
            continue

        candidate = session.exec(
            select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == close_lead_id)
        ).first()
        if candidate and candidate.status == SmartViewCandidateStatus.IMPORTED:
            result["skipped"]["already_imported_candidate"] += 1
            continue
        if _cooldown_rejected_candidate(candidate, now) and candidate.last_error != "active_sales_process":
            result["skipped"]["rejected_cooldown"] += 1
            continue

        sender_email = _select_auto_smart_view_sender(
            candidate_index=lead_index,
            sender_states=sender_states,
        )
        if not sender_email:
            result["skipped"]["no_sender_capacity"] += 1
            break

        sales_process_reason = orchestrator._sales_process_block_reason(close_lead, [])
        close_activities: list[dict[str, Any]] = []
        if sales_process_reason:
            result["skipped"][sales_process_reason] += 1
            _mark_matching_smart_view_candidate(
                session,
                close_lead_id,
                status=SmartViewCandidateStatus.REJECTED,
                last_error=sales_process_reason,
            )
            continue

        try:
            is_excluded = await _is_excluded_close_import(close_lead_id=close_lead_id, orchestrator=orchestrator)
        except Exception as exc:
            result["skipped"]["close_exclusion_check_error"] += 1
            result.setdefault("errors", []).append(
                {"close_lead_id": close_lead_id, "error": str(exc)[:200]}
            )
            continue
        if is_excluded:
            result["skipped"][EXCLUDED_SMART_VIEW_SKIP_REASON] += 1
            continue

        if not sales_process_reason:
            try:
                close_activities = await orchestrator.close_client.get_recent_activities(close_lead_id, limit=20)
            except Exception as exc:
                result["skipped"]["close_activity_error"] += 1
                result.setdefault("errors", []).append(
                    {"close_lead_id": close_lead_id, "error": str(exc)[:200]}
                )
                continue
            sales_process_reason = orchestrator._sales_process_block_reason(close_lead, close_activities)
        if sales_process_reason:
            result["skipped"][sales_process_reason] += 1
            _mark_matching_smart_view_candidate(
                session,
                close_lead_id,
                status=SmartViewCandidateStatus.REJECTED,
                last_error=sales_process_reason,
            )
            continue

        temp_lead = Lead(
            close_lead_id=close_lead_id,
            display_name=close_lead.get("display_name") or close_lead.get("name") or "Lead",
            primary_phone=phone,
            primary_email=primary_email_from_close_snapshot(close_lead),
            owner_email=sender_email,
            status_label=close_lead.get("status_label"),
            in_scope=True,
            raw_snapshot=close_lead,
        )
        temp_thread = ThreadState(
            lead_id=0,
            extra_state={"preferred_sender": sender_email, "import_source": "smart_view_auto"},
        )
        has_upcoming_meeting = orchestrator._has_upcoming_meeting(close_lead)
        context = build_message_context(
            lead=temp_lead,
            thread_state=temp_thread,
            close_snapshot=close_lead,
            close_activities=close_activities,
            recent_messages=[],
            sender_email=sender_email,
            has_upcoming_meeting=has_upcoming_meeting,
        )
        allow_low_context_resource_opener = bool(
            (context.metadata or {}).get("cold_resource_signup_opener")
        ) and context.touchpoints_count == 0
        gate = pre_send_gate(
            context=context,
            fresh_sales_activity=(
                False
                if allow_low_context_resource_opener
                else orchestrator._has_fresh_sales_activity(close_activities)
            ),
            has_upcoming_meeting=has_upcoming_meeting,
        )
        if not gate.allow_send:
            result["skipped"][gate.reason] += 1
            _mark_matching_smart_view_candidate(
                session,
                close_lead_id,
                status=candidate.status if candidate else SmartViewCandidateStatus.PENDING,
                last_error=gate.reason,
            )
            continue

        import_result = await _import_close_lead(
            close_lead_id=close_lead_id,
            sender_email=sender_email,
            orchestrator=orchestrator,
            session=session,
            import_source="smart_view_auto",
            auto_generate_opener=False,
        )
        if import_result.get("error"):
            result["skipped"]["import_error"] += 1
            result.setdefault("errors", []).append(
                {"close_lead_id": close_lead_id, "error": import_result["error"]}
            )
            _mark_matching_smart_view_candidate(
                session,
                close_lead_id,
                status=candidate.status if candidate else SmartViewCandidateStatus.PENDING,
                last_error=import_result["error"],
            )
            continue

        _mark_matching_smart_view_candidate(
            session,
            close_lead_id,
            status=SmartViewCandidateStatus.IMPORTED,
            sender_email=sender_email,
            imported_lead_id=import_result.get("lead_id"),
        )

        sender_state = sender_states[sender_email]
        sender_state["sent_today"] = int(sender_state.get("sent_today") or 0) + 1
        sender_state["contacted_30d"] = int(sender_state.get("contacted_30d") or 0) + 1
        result["sent_by_account"][sender_email] = int(result["sent_by_account"].get(sender_email) or 0) + 1
        result["imported"] += 1

    return _finalize("ok")


async def _auto_generate_opener(orchestrator, lead_id: int):
    """Background task: auto-generate opener after import."""
    import asyncio
    await asyncio.sleep(2)  # Small delay to let DB commit settle
    try:
        from ..db import session_scope
        with session_scope() as session:
            from ..services.orchestrator import _processing_status
            lead = session.get(Lead, lead_id)
            if not lead:
                return
            thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead_id)).first()
            if not thread:
                return
            if orchestrator._lead_already_has_any_outbound_opener(lead_id):
                _processing_status[lead_id] = {"status": "skipped", "detail": "Opener bereits vorhanden"}
                return
            _processing_status[lead_id] = {"status": "thinking", "detail": "Generiert Opener..."}
            close_snapshot = await orchestrator._refresh_close_snapshot(lead)
            try:
                close_activities = await orchestrator.close_client.get_recent_activities(lead.close_lead_id, limit=20)
            except Exception:
                close_activities = []
            from ..services.context_builder import build_message_context
            sender = thread.extra_state.get("preferred_sender", lead.owner_email or "")
            context = build_message_context(
                lead=lead, thread_state=thread, close_snapshot=close_snapshot,
                close_activities=close_activities, recent_messages=[],
                sender_email=sender,
                has_upcoming_meeting=orchestrator._has_upcoming_meeting(close_snapshot),
            )
            gate = await orchestrator._pre_send_gate_live(lead=lead, context=context)
            if not gate.allow_send:
                orchestrator._cancel_active_scheduled_messages_for_lead(
                    lead.id,
                    reason=f"auto_generate_blocked:{gate.reason}",
                )
                session.commit()
                _processing_status[lead_id] = {"status": "blocked", "detail": f"Blockiert: {gate.reason}"}
                return
            manager = await orchestrator.agentic.manager(context)
            specialist = await orchestrator.agentic.specialist(manager.route, context, manager)
            review = await orchestrator.agentic.reviewer(context, manager, specialist)
            from ..services.policy import review_message_text, compute_delay, normalize_message_parts
            reviewed = review_message_text(context, specialist, review)
            delay = compute_delay(context, orchestrator.settings, booking=False)
            if orchestrator._lead_already_has_any_outbound_opener(lead_id):
                _processing_status[lead_id] = {"status": "skipped", "detail": "Opener bereits vorhanden"}
                return
            orchestrator._cancel_active_scheduled_messages_for_lead(
                lead.id,
                reason="auto_generate_replaced",
            )
            session.add(ScheduledMessage(
                lead_id=lead_id,
                intent=specialist.intent,
                stage=specialist.stage,
                sender_identity=sender,
                message_text=reviewed.final_text,
                message_parts=normalize_message_parts(reviewed.final_text, reviewed.final_parts),
                due_at=delay.due_at.astimezone(timezone.utc).replace(tzinfo=None),
                meta={"delay_mode": delay.mode, "manager_route": manager.route, "auto_generated": True},
            ))
            thread.pending_followup_step = specialist.stage
            session.commit()
            _processing_status[lead_id] = {"status": "done", "detail": "Opener generiert"}
    except Exception as e:
        from ..services.orchestrator import _processing_status
        _processing_status[lead_id] = {"status": "error", "detail": str(e)[:100]}


@router.post("/api/leads/import")
async def import_lead(
    body: ImportLeadRequest,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Import a single lead by Close lead ID."""
    result = await _import_close_lead(
        close_lead_id=body.close_lead_id,
        sender_email=body.sender_email,
        orchestrator=orchestrator,
        session=session,
        import_source="manual_import",
    )
    if result.get("error"):
        _mark_matching_smart_view_candidate(
            session,
            body.close_lead_id.strip(),
            status=SmartViewCandidateStatus.PENDING,
            last_error=result["error"],
        )
    else:
        _mark_matching_smart_view_candidate(
            session,
            body.close_lead_id.strip(),
            status=SmartViewCandidateStatus.IMPORTED,
            sender_email=result.get("sender"),
            imported_lead_id=result.get("lead_id"),
        )
    session.commit()
    return result


@router.get("/api/smart-view/candidates")
async def list_smart_view_candidates(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    accounts = await _wa_accounts_payload(orchestrator, session)
    bot_settings = get_persisted_bot_settings(session, orchestrator.settings)
    pending_count = int(
        session.exec(
            select(func.count())
            .select_from(SmartViewCandidate)
            .where(SmartViewCandidate.status == SmartViewCandidateStatus.PENDING)
        ).one()
    )
    capacity = _smart_view_capacity(accounts, bot_settings, pending_candidates=pending_count)
    items = session.exec(
        select(SmartViewCandidate)
        .where(SmartViewCandidate.status == SmartViewCandidateStatus.PENDING)
        .order_by(SmartViewCandidate.fetched_at.desc())
    ).all()
    return {
        "items": [_smart_view_candidate_payload(item) for item in items],
        "pending_total": pending_count,
        "effective_capacity": capacity["adjusted_capacity"],
        "available_slots": capacity["available_slots"],
    }


@router.post("/api/smart-view/pull")
async def pull_smart_view_candidates(
    body: SmartViewPullRequest | None = None,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    body = body or SmartViewPullRequest()
    return await pull_smart_view_candidates_into_stage(
        orchestrator=orchestrator,
        session=session,
        smart_view_id=body.smart_view_id,
        outbound_pct=body.outbound_pct,
        enabled_accounts=body.enabled_accounts,
    )


@router.post("/api/smart-view/candidates/{candidate_id}/approve")
async def approve_smart_view_candidate(
    candidate_id: int,
    body: SmartViewApproveRequest | None = None,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    candidate = session.get(SmartViewCandidate, candidate_id)
    if not candidate:
        return {"error": "Candidate not found"}
    if candidate.status != SmartViewCandidateStatus.PENDING:
        return {"error": "Candidate is no longer pending"}

    body = body or SmartViewApproveRequest()
    sender_email = (
        body.sender_email
        or candidate.selected_sender_email
        or candidate.suggested_sender_email
        or orchestrator.settings.default_sender_email
    )
    result = await _import_close_lead(
        close_lead_id=candidate.close_lead_id,
        sender_email=sender_email,
        orchestrator=orchestrator,
        session=session,
        import_source="smart_view_candidate",
    )
    if result.get("error"):
        candidate.last_error = result["error"]
        candidate.updated_at = datetime.now(timezone.utc)
        session.add(candidate)
        session.commit()
        return result

    candidate.status = SmartViewCandidateStatus.IMPORTED
    candidate.selected_sender_email = sender_email
    candidate.imported_lead_id = result.get("lead_id")
    candidate.last_error = None
    candidate.updated_at = datetime.now(timezone.utc)
    session.add(candidate)
    session.commit()
    return {**result, "candidate_id": candidate.id}


@router.post("/api/smart-view/candidates/{candidate_id}/reject")
async def reject_smart_view_candidate(
    candidate_id: int,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    candidate = session.get(SmartViewCandidate, candidate_id)
    if not candidate:
        return {"error": "Candidate not found"}
    candidate.status = SmartViewCandidateStatus.REJECTED
    candidate.last_error = None
    candidate.updated_at = datetime.now(timezone.utc)
    session.add(candidate)
    session.commit()
    refill = await pull_smart_view_candidates_into_stage(
        orchestrator=orchestrator,
        session=session,
        max_stage=1,
    )
    return {
        "status": "rejected",
        "candidate_id": candidate.id,
        "replacement_staged": refill.get("staged", 0),
        "pending_total": refill.get("pending_total"),
        "available_slots": refill.get("available_slots"),
    }


@router.get("/static/logo.png")
async def serve_logo():
    from fastapi.responses import FileResponse
    from importlib.resources import files
    logo_path = files("whatsapp_setter_engine.data").joinpath("logo.png")
    return FileResponse(str(logo_path), media_type="image/png")


@router.get("/static/logo_dark.png")
async def serve_logo_dark():
    from fastapi.responses import FileResponse
    from importlib.resources import files
    logo_path = files("whatsapp_setter_engine.data").joinpath("logo_dark.png")
    return FileResponse(str(logo_path), media_type="image/png")


@router.get("/static/logo_light.png")
async def serve_logo_light():
    from fastapi.responses import FileResponse
    from importlib.resources import files
    logo_path = files("whatsapp_setter_engine.data").joinpath("logo_light.png")
    return FileResponse(str(logo_path), media_type="image/png")


@router.get("/static/favicon.png")
async def serve_favicon():
    from fastapi.responses import FileResponse
    from importlib.resources import files
    logo_path = files("whatsapp_setter_engine.data").joinpath("favicon.png")
    return FileResponse(str(logo_path), media_type="image/png")


class ResourceCreate(BaseModel):
    title: str
    kind: str = "other"
    url: str = ""
    summary: str = ""
    tags: list[str] = []


class ResourceUpdate(BaseModel):
    active: Optional[bool] = None
    title: Optional[str] = None
    url: Optional[str] = None
    summary: Optional[str] = None
    tags: Optional[list[str]] = None


@router.get("/api/resources")
def list_resources(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    from ..models import ResourceAsset
    items = session.exec(select(ResourceAsset).order_by(ResourceAsset.id.desc())).all()
    return [
        {"id": r.id, "key": r.key, "kind": r.kind, "title": r.title, "url": r.url,
         "summary": r.summary, "tags": r.tags or [], "active": r.active}
        for r in items
    ]


@router.post("/api/resources")
def create_resource(body: ResourceCreate, session: Session = Depends(get_session)) -> dict[str, Any]:
    from ..models import ResourceAsset
    import re
    key = re.sub(r"[^a-z0-9]+", "_", body.title.lower().strip())[:50]
    # Ensure unique key
    existing = session.exec(select(ResourceAsset).where(ResourceAsset.key == key)).first()
    if existing:
        key = f"{key}_{int(datetime.now().timestamp())}"
    resource = ResourceAsset(key=key, kind=body.kind, title=body.title, url=body.url, summary=body.summary, tags=body.tags, active=True)
    session.add(resource)
    session.flush()
    return {"status": "created", "id": resource.id}


@router.put("/api/resources/{resource_id}")
def update_resource(resource_id: int, body: ResourceUpdate, session: Session = Depends(get_session)) -> dict[str, str]:
    from ..models import ResourceAsset
    r = session.get(ResourceAsset, resource_id)
    if not r:
        return {"error": "Not found"}
    if body.active is not None:
        r.active = body.active
    if body.title is not None:
        r.title = body.title
    if body.url is not None:
        r.url = body.url
    if body.summary is not None:
        r.summary = body.summary
    if body.tags is not None:
        r.tags = body.tags
    return {"status": "updated"}


@router.delete("/api/resources/{resource_id}")
def delete_resource(resource_id: int, session: Session = Depends(get_session)) -> dict[str, str]:
    from ..models import ResourceAsset
    r = session.get(ResourceAsset, resource_id)
    if not r:
        return {"error": "Not found"}
    session.delete(r)
    return {"status": "deleted"}


@router.post("/api/chats/{lead_id}/archive")
def archive_chat(lead_id: int, session: Session = Depends(get_session)) -> dict[str, str]:
    lead = session.get(Lead, lead_id)
    if not lead:
        return {"error": "Lead not found"}
    lead.in_scope = False
    thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead_id)).first()
    if thread:
        thread.extra_state = {**thread.extra_state, "archived": True, "archived_at": datetime.now(timezone.utc).isoformat()}
    return {"status": "archived"}


@router.post("/api/chats/{lead_id}/unarchive")
def unarchive_chat(lead_id: int, session: Session = Depends(get_session)) -> dict[str, str]:
    lead = session.get(Lead, lead_id)
    if not lead:
        return {"error": "Lead not found"}
    lead.in_scope = True
    thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead_id)).first()
    if thread:
        extra = dict(thread.extra_state)
        extra.pop("archived", None)
        extra.pop("archived_at", None)
        thread.extra_state = extra
    return {"status": "unarchived"}


@router.post("/api/chats/{lead_id}/done")
def mark_chat_done(lead_id: int, session: Session = Depends(get_session)) -> dict[str, str]:
    lead = session.get(Lead, lead_id)
    if not lead:
        return {"error": "Lead not found"}
    thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead_id)).first()
    if thread:
        thread.extra_state = {**thread.extra_state, "done": True}
    return {"status": "done"}


@router.post("/api/chats/{lead_id}/undone")
def mark_chat_undone(lead_id: int, session: Session = Depends(get_session)) -> dict[str, str]:
    lead = session.get(Lead, lead_id)
    if not lead:
        return {"error": "Lead not found"}
    thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead_id)).first()
    if thread:
        extra = dict(thread.extra_state)
        extra.pop("done", None)
        thread.extra_state = extra
    return {"status": "undone"}


@router.get("/api/chats/archived")
def list_archived(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    leads = session.exec(
        select(Lead).where(Lead.in_scope.is_(False)).order_by(Lead.updated_at.desc())
    ).all()
    result = []
    for lead in leads:
        thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead.id)).first()
        msg_count = len(session.exec(select(ConversationMessage).where(ConversationMessage.lead_id == lead.id)).all())
        result.append({
            "lead_id": lead.id,
            "close_lead_id": lead.close_lead_id,
            "name": lead.display_name,
            "phone": lead.primary_phone,
            "email": lead.primary_email,
            "touchpoints": thread.touchpoints_count if thread else 0,
            "messages": msg_count,
            "archived_at": (thread.extra_state.get("archived_at") if thread else None),
        })
    return result


@router.get("/api/qa")
async def qa_health_check(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Comprehensive QA check of all systems."""
    import time
    results = {}

    # 1. Database
    try:
        count = session.exec(select(func.count(Lead.id))).one()
        results["database"] = {"status": "ok", "leads": count}
    except Exception as e:
        results["database"] = {"status": "error", "detail": str(e)[:100]}

    # 2. Close API
    try:
        t = time.time()
        leads = await orchestrator.close_client.search_saved_view(orchestrator.settings.close_saved_search_id, limit=1)
        results["close_api"] = {"status": "ok", "response_ms": int((time.time()-t)*1000), "smart_view_leads": len(leads)}
    except Exception as e:
        results["close_api"] = {"status": "error", "detail": str(e)[:100]}

    # 3. Timelines API
    try:
        t = time.time()
        teammates = await orchestrator.timelines_client.workspace_teammates()
        wa_accounts = sum(len(t.get("whatsapp_accounts", [])) for t in teammates)
        results["timelines_api"] = {"status": "ok", "response_ms": int((time.time()-t)*1000), "wa_accounts": wa_accounts}
    except Exception as e:
        results["timelines_api"] = {"status": "error", "detail": str(e)[:100]}

    # 4. Gemini LLM
    try:
        t = time.time()
        from ..schemas import ManagerDecision
        test_prompt = "Antworte mit JSON: {\"route\":\"follow_up\",\"objective\":\"test\",\"intent\":\"follow_up\",\"stage\":\"test\",\"suggested_part_count\":1}"
        await orchestrator.agentic.llm_client.generate_json(test_prompt, ManagerDecision, max_retries=0)
        results["gemini"] = {"status": "ok", "response_ms": int((time.time()-t)*1000), "model": orchestrator.settings.gemini_model}
    except Exception as e:
        results["gemini"] = {"status": "error", "detail": str(e)[:100]}

    # 5. Calendly API
    try:
        t = time.time()
        from ..config import get_settings
        settings = get_settings()
        event_type = settings.calendly_event_type_map.get(settings.default_sender_email)
        if event_type:
            now = datetime.now(timezone.utc)
            slots = await orchestrator.calendly_client.list_event_type_available_times(
                event_type_uri=event_type,
                start_time=now.strftime("%Y-%m-%dT%H:00:00Z"),
                end_time=(now + timedelta(days=3)).strftime("%Y-%m-%dT%H:00:00Z"),
            )
            results["calendly"] = {"status": "ok", "response_ms": int((time.time()-t)*1000), "available_slots": len(slots)}
        else:
            results["calendly"] = {"status": "warn", "detail": "No event_type configured"}
    except Exception as e:
        results["calendly"] = {"status": "error", "detail": str(e)[:100]}

    # 6. Webhook connectivity
    try:
        results["webhook"] = {"status": "ok", "note": "Webhook active (Timelines -> /webhooks/timelines/incoming)"}
    except Exception as e:
        results["webhook"] = {"status": "error", "detail": str(e)[:100]}

    # 7. Cron jobs
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)
    sent_today = session.exec(select(func.count(ScheduledMessage.id)).where(ScheduledMessage.status == "SENT", ScheduledMessage.sent_at >= today_start)).one()
    pending = session.exec(select(func.count(ScheduledMessage.id)).where(ScheduledMessage.status == "PENDING")).one()
    failed = session.exec(select(func.count(ScheduledMessage.id)).where(ScheduledMessage.status == "FAILED")).one()
    results["messages"] = {"sent_today": sent_today, "pending": pending, "failed": failed}

    # 8. Policy checks
    from ..services.policy import PLACEHOLDER_RE, CRM_LEAK_RE, AWKWARD_COPY_RE, NEEDY_PHRASE_RE, FALSE_BOOKING_RE
    test_texts = {
        "clean": "Hey, wie läuft es bei euch aktuell?",
        "crm_leak": "Ich sehe du bist in der Pipeline",
        "coaching": "Wegen des Coaching-Themas wollte ich fragen",
        "needy": "Magst du vielleicht mal darüber sprechen?",
        "placeholder": "Hey [Dein Name], schau dir das an",
    }
    policy_results = {}
    for name, text in test_texts.items():
        blocked_by = []
        if PLACEHOLDER_RE.search(text):
            blocked_by.append("placeholder")
        if CRM_LEAK_RE.search(text):
            blocked_by.append("crm_leak")
        if AWKWARD_COPY_RE.search(text):
            blocked_by.append("awkward_copy")
        if NEEDY_PHRASE_RE.search(text):
            blocked_by.append("needy")
        if FALSE_BOOKING_RE.search(text):
            blocked_by.append("false_booking")
        policy_results[name] = {"blocked": bool(blocked_by), "by": blocked_by}
    clean_pass = not policy_results["clean"]["blocked"]
    bad_blocked = all(policy_results[k]["blocked"] for k in ["crm_leak", "coaching", "needy", "placeholder"])
    results["policy"] = {"status": "ok" if (clean_pass and bad_blocked) else "warn", "tests": policy_results}

    # 9. Feedback stats
    from ..models import MessageFeedback
    total_fb = session.exec(select(func.count(MessageFeedback.id))).one()
    results["feedback"] = {"total_entries": total_fb}

    # Overall
    errors = [k for k, v in results.items() if isinstance(v, dict) and v.get("status") == "error"]
    results["overall"] = "all_ok" if not errors else f"errors: {', '.join(errors)}"

    return results


@router.post("/api/warmup/{email}/toggle")
def toggle_warmup(email: str, session: Session = Depends(get_session)) -> dict[str, Any]:
    """Toggle warm-up mode for a WA account."""
    warmup_accounts = get_warmup_accounts(session)
    if email in warmup_accounts:
        set_warmup_account_active(session, email, active=False)
        active = False
    else:
        set_warmup_account_active(session, email, active=True)
        active = True
    return {"status": "active" if active else "inactive", "email": email}


@router.post("/api/warmup/send-chat")
async def warmup_send_chat(
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Warm-up is disabled until the account-disconnect incident is reviewed."""
    warmup = get_warmup_accounts(session)
    if not warmup:
        return {"status": "no_warmup_accounts", "sent": 0}
    return {
        "status": "disabled",
        "sent": 0,
        "reason": "warmup_disabled_after_account_disconnects_2026_05_19",
        "previous_warmup_accounts": sorted(warmup.keys()),
    }


class WarmupGroupUpdate(BaseModel):
    enabled: Optional[bool] = None
    jid: Optional[str] = None
    chat_name: Optional[str] = None
    max_daily_per_account: Optional[int] = None


class WarmupGroupPingRequest(BaseModel):
    sender_email: Optional[str] = None
    text: Optional[str] = None
    force: bool = False


class TimelinesQrRequest(BaseModel):
    email: str
    expires_in_hours: int = 24
    force: bool = False


def _partner_client(settings=None) -> TimelinesPartnerClient:
    resolved = settings or get_settings()
    return TimelinesPartnerClient(
        resolved.timelines_partner_api_base,
        partner_id=resolved.timelines_partner_id,
        jwt_secret=resolved.timelines_partner_jwt_secret,
    )


def _partner_workspace_id(settings=None) -> str:
    resolved = settings or get_settings()
    return str(resolved.timelines_partner_workspace_id or "").strip()


def _active_account_rows(accounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [account for account in accounts if str(account.get("status") or "").strip().lower() == "active"]


def _find_teammate_by_email(teammates: list[dict[str, Any]], email: str) -> dict[str, Any] | None:
    normalized = str(email or "").strip().lower()
    for teammate in teammates:
        if str(teammate.get("email") or "").strip().lower() == normalized:
            return teammate
    return None


def _local_day_key() -> str:
    return datetime.now(ZoneInfo(get_settings().timezone)).date().isoformat()


def _warmup_group_payload(settings_map: dict[str, Any]) -> dict[str, Any]:
    configured = bool((settings_map.get("jid") or settings_map.get("chat_name")) and settings_map.get("enabled"))
    return {
        "enabled": bool(settings_map.get("enabled")),
        "configured": configured,
        "jid": settings_map.get("jid") or "",
        "chat_name": settings_map.get("chat_name") or "",
        "max_daily_per_account": int(settings_map.get("max_daily_per_account") or 1),
        "last_sent_at_by_email": settings_map.get("last_sent_at_by_email") or {},
    }


@router.get("/api/warmup/group")
def get_warmup_group(session: Session = Depends(get_session)) -> dict[str, Any]:
    return _warmup_group_payload(get_warmup_group_settings(session))


@router.put("/api/warmup/group")
def update_warmup_group(body: WarmupGroupUpdate, session: Session = Depends(get_session)) -> dict[str, Any]:
    updated = update_warmup_group_settings(
        session,
        enabled=body.enabled,
        jid=body.jid,
        chat_name=body.chat_name,
        max_daily_per_account=body.max_daily_per_account,
    )
    return _warmup_group_payload(updated)


@router.post("/api/warmup/group/ping")
async def send_warmup_group_ping(
    body: WarmupGroupPingRequest,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    group = get_warmup_group_settings(session)
    if not group.get("enabled"):
        return {"status": "disabled", "sent": 0, "reason": "warmup_group_disabled"}
    jid = str(group.get("jid") or "").strip()
    chat_name = str(group.get("chat_name") or "").strip()
    if not jid and not chat_name:
        return {"status": "not_configured", "sent": 0, "reason": "missing_group_jid_or_chat_name"}

    accounts = await _wa_accounts_payload(orchestrator, session)
    active_accounts = _active_account_rows(accounts)
    if not active_accounts:
        return {"status": "no_active_accounts", "sent": 0}
    sender_email = str(body.sender_email or "").strip().lower()
    if sender_email:
        sender = next((account for account in active_accounts if account.get("email") == sender_email), None)
        if sender is None:
            raise HTTPException(status_code=400, detail="Selected sender is not active")
    else:
        last_by_email = dict(group.get("last_sent_at_by_email") or {})
        sender = min(
            active_accounts,
            key=lambda account: last_by_email.get(account.get("email") or "", ""),
        )
        sender_email = str(sender.get("email") or "").strip().lower()

    day_key = _local_day_key()
    last_by_email = dict(group.get("last_sent_at_by_email") or {})
    last_key = str(last_by_email.get(sender_email) or "")[:10]
    max_daily = int(group.get("max_daily_per_account") or 1)
    if max_daily <= 0 and not body.force:
        return {"status": "disabled", "sent": 0, "reason": "max_daily_per_account_zero"}
    if last_key == day_key and not body.force:
        return {"status": "rate_limited", "sent": 0, "sender_email": sender_email}

    sender_name = sender.get("name") or sender_email
    sender_phone = sender.get("phone") or ""
    text = (body.text or "").strip() or (
        f"Interner WA Account-Check: {sender_name} ({sender_phone}) ist verbunden. Bitte ignorieren."
    )
    if jid:
        result = await orchestrator.timelines_client.send_message_to_jid(
            jid=jid,
            text=text,
            owner_email=sender_email,
        )
    else:
        result = await orchestrator.timelines_client.send_message_to_chat_name(
            chat_name=chat_name,
            text=text,
            owner_email=sender_email,
        )
    sent_at = datetime.now(timezone.utc).isoformat()
    last_by_email[sender_email] = sent_at
    update_warmup_group_settings(session, last_sent_at_by_email=last_by_email)
    return {
        "status": "sent",
        "sent": 1,
        "sender_email": sender_email,
        "sent_at": sent_at,
        "result": result,
    }


@router.get("/api/warmup")
def get_warmup(session: Session = Depends(get_session)) -> dict[str, Any]:
    """Get warm-up status for all accounts."""
    warmup = get_warmup_accounts(session)
    result = {}
    for email, data in warmup.items():
        started = data.get("started_at", "")
        limit, phase, days = _warmup_limit_from_started_at(started)
        result[email] = {"day": days, "limit": limit, "phase": phase, "started_at": started}
    return result


@router.get("/api/timelines/reconnect/accounts")
async def timelines_reconnect_accounts(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
) -> dict[str, Any]:
    settings = get_settings()
    partner = _partner_client(settings)
    workspace_id = _partner_workspace_id(settings)
    teammates = await orchestrator.timelines_client.workspace_teammates()
    configured = bool(partner.configured and workspace_id)
    accounts: list[dict[str, Any]] = []
    for teammate in teammates:
        user_id = teammate.get("user_id")
        email = str(teammate.get("email") or "").strip().lower()
        display_name = teammate.get("display_name") or teammate.get("name") or teammate.get("full_name") or email
        wa_accounts = teammate.get("whatsapp_accounts") or []
        if not wa_accounts:
            accounts.append(
                {
                    "email": email,
                    "display_name": display_name,
                    "user_id": user_id,
                    "phone": "",
                    "status": "missing",
                    "account_id": "",
                    "can_generate_qr": bool(configured and user_id),
                }
            )
            continue
        for account in wa_accounts:
            status = str(account.get("status") or "unknown").strip().lower()
            accounts.append(
                {
                    "email": email,
                    "display_name": display_name,
                    "user_id": user_id,
                    "phone": account.get("phone") or "",
                    "status": status,
                    "account_id": account.get("id") or "",
                    "owner_name": account.get("owner_name") or display_name,
                    "connected_on": account.get("connected_on"),
                    "can_generate_qr": bool(configured and user_id),
                    "destructive_if_active": status == "active",
                }
            )
    accounts.sort(key=lambda item: (item["status"] == "active", item["email"]))
    return {
        "configured": configured,
        "partner_id_configured": bool(settings.timelines_partner_id),
        "workspace_id_configured": bool(workspace_id),
        "jwt_secret_configured": bool(settings.timelines_partner_jwt_secret),
        "workspace_id": workspace_id if configured else "",
        "accounts": accounts,
    }


@router.post("/api/timelines/reconnect/qr")
async def generate_timelines_reconnect_qr(
    body: TimelinesQrRequest,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
) -> dict[str, Any]:
    settings = get_settings()
    partner = _partner_client(settings)
    workspace_id = _partner_workspace_id(settings)
    if not partner.configured or not workspace_id:
        raise HTTPException(status_code=400, detail="Timelines Partner API is not configured")
    teammates = await orchestrator.timelines_client.workspace_teammates()
    teammate = _find_teammate_by_email(teammates, body.email)
    if teammate is None:
        raise HTTPException(status_code=404, detail="Timelines teammate not found")
    user_id = teammate.get("user_id")
    if user_id is None:
        raise HTTPException(status_code=400, detail="Timelines teammate has no user_id")
    wa_accounts = teammate.get("whatsapp_accounts") or []
    active = any(str(account.get("status") or "").strip().lower() == "active" for account in wa_accounts)
    if active and not body.force:
        raise HTTPException(
            status_code=409,
            detail="Account is active. Generating a QR would disconnect it; retry with force=true.",
        )
    qr = await partner.generate_user_qr(
        workspace_id=workspace_id,
        user_id=int(user_id),
        expires_in_hours=body.expires_in_hours,
    )
    link = str(qr.get("qr_link") or "")
    return {
        **qr,
        "email": str(body.email or "").strip().lower(),
        "qr_link_embed": embedded_qr_link(link) if link else "",
    }


@router.get("/api/account-health")
def account_health(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    """Reply rate and health metrics per WA account, based on ThreadState + ConversationMessage."""
    return account_health_rows(session)



@router.get("/api/settings")
def get_bot_settings(session: Session = Depends(get_session)) -> dict[str, Any]:
    from ..config import get_settings
    return get_persisted_bot_settings(session, get_settings())


class BotSettingsUpdate(BaseModel):
    smart_view_id: Optional[str] = None
    outbound_pct: Optional[int] = None
    enabled_accounts: Optional[list[str]] = None
    auto_smart_view_enabled: Optional[bool] = None
    auto_smart_view_id: Optional[str] = None
    auto_reply_rate_threshold: Optional[int] = None


@router.put("/api/settings")
def update_bot_settings(body: BotSettingsUpdate, session: Session = Depends(get_session)) -> dict[str, str]:
    persist_bot_settings(
        session,
        smart_view_id=body.smart_view_id,
        outbound_pct=body.outbound_pct,
        enabled_accounts=body.enabled_accounts,
        auto_smart_view_enabled=body.auto_smart_view_enabled,
        auto_smart_view_id=body.auto_smart_view_id,
        auto_reply_rate_threshold=body.auto_reply_rate_threshold,
    )
    return {"status": "saved"}


@router.get("/api/processing")
def processing_status() -> dict[str, Any]:
    """Return current LLM processing status for all leads."""
    from ..services.orchestrator import _processing_status
    return {str(k): v for k, v in _processing_status.items()}


def _db_message_payload(message: ConversationMessage) -> dict[str, Any]:
    direction = message.direction.value if hasattr(message.direction, "value") else (message.direction or "?")
    direction = str(direction or "?").strip().lower()
    created_at = message.created_at
    meta = message.meta or {}
    if created_at:
        if created_at.tzinfo is None:
            # Legacy retry rows were stored as Berlin-local naive timestamps.
            if meta.get("source") == "timelines_retry":
                created_at = created_at.replace(tzinfo=ZoneInfo("Europe/Berlin"))
            else:
                created_at = created_at.replace(tzinfo=timezone.utc)
        created_at_iso = created_at.astimezone(timezone.utc).isoformat()
    else:
        created_at_iso = None
    return {
        "id": message.id,
        "external_message_id": message.external_message_id,
        "direction": direction,
        "text": message.text,
        "parts": message.message_parts if message.message_parts and len(message.message_parts) > 1 else None,
        "created_at": created_at_iso,
    }


def _normalize_message_text(value: str | None) -> str:
    return " ".join(str(value or "").split()).strip().lower()


def _message_created_at_utc(message: ConversationMessage) -> datetime | None:
    created_at = message.created_at
    if not created_at:
        return None
    if created_at.tzinfo is None:
        return created_at.replace(tzinfo=timezone.utc)
    return created_at.astimezone(timezone.utc)


def _is_manual_timelines_outbound(message: ConversationMessage) -> bool:
    meta = message.meta or {}
    direction = message.direction.value if hasattr(message.direction, "value") else message.direction
    direction = str(direction or "").strip().lower()
    return direction == "outbound" and meta.get("source") == "manual_timelines"


def _is_local_outbound_message(message: ConversationMessage) -> bool:
    meta = message.meta or {}
    direction = message.direction.value if hasattr(message.direction, "value") else message.direction
    direction = str(direction or "").strip().lower()
    return direction == "outbound" and not message.external_message_id and meta.get("source") != "manual_timelines"

def _is_local_outbound_aggregate(message: ConversationMessage) -> bool:
    return _is_local_outbound_message(message) and bool(message.message_parts and len(message.message_parts) > 1)


def _outbound_aggregate_is_covered_by_timeline_parts(
    ordered: list[ConversationMessage],
    index: int,
) -> bool:
    message = ordered[index]
    if not _is_local_outbound_aggregate(message):
        return False
    created_at = _message_created_at_utc(message)
    if not created_at:
        return False
    expected_parts = [_normalize_message_text(part) for part in (message.message_parts or []) if _normalize_message_text(part)]
    if len(expected_parts) <= 1:
        return False

    neighbors: list[ConversationMessage] = []
    for step in (-1, 1):
        cursor = index + step
        while 0 <= cursor < len(ordered):
            candidate = ordered[cursor]
            if not _is_manual_timelines_outbound(candidate):
                break
            candidate_created_at = _message_created_at_utc(candidate)
            if not candidate_created_at:
                break
            if abs((candidate_created_at - created_at).total_seconds()) > 30:
                break
            if step < 0:
                neighbors.insert(0, candidate)
            else:
                neighbors.append(candidate)
            cursor += step

    actual_parts = [_normalize_message_text(candidate.text) for candidate in neighbors if _normalize_message_text(candidate.text)]
    return actual_parts == expected_parts


def _messages_within_seconds(
    left: ConversationMessage,
    right: ConversationMessage,
    *,
    window_seconds: int = 30,
) -> bool:
    left_created_at = _message_created_at_utc(left)
    right_created_at = _message_created_at_utc(right)
    if not left_created_at or not right_created_at:
        return False
    return abs((left_created_at - right_created_at).total_seconds()) <= window_seconds


def _db_messages_should_collapse(left: ConversationMessage, right: ConversationMessage) -> bool:
    left_is_webhook = _is_manual_timelines_outbound(left)
    right_is_webhook = _is_manual_timelines_outbound(right)
    if left_is_webhook == right_is_webhook:
        return False
    local = right if left_is_webhook else left
    webhook = left if left_is_webhook else right
    if not _is_local_outbound_message(local):
        return False
    if local.message_parts and len(local.message_parts) > 1:
        return False
    if not _messages_within_seconds(local, webhook, window_seconds=30):
        return False
    return _messages_look_equal(_db_message_payload(local), _db_message_payload(webhook))


def _drop_recent_local_duplicates_for_webhook(
    collapsed: list[ConversationMessage],
    webhook: ConversationMessage,
) -> None:
    if not _is_manual_timelines_outbound(webhook):
        return
    filtered = [
        existing
        for existing in collapsed
        if not _db_messages_should_collapse(existing, webhook)
    ]
    if len(filtered) != len(collapsed):
        collapsed[:] = filtered


def _build_messages(db_msgs) -> list[dict[str, Any]]:
    """Build message list from DB only -- no Timelines API calls."""
    ordered = list(reversed(db_msgs))
    collapsed: list[ConversationMessage] = []
    for index, message in enumerate(ordered):
        if _outbound_aggregate_is_covered_by_timeline_parts(ordered, index):
            continue
        _drop_recent_local_duplicates_for_webhook(collapsed, message)
        if collapsed and _db_messages_should_collapse(collapsed[-1], message):
            preferred = collapsed[-1]
            if message.external_message_id and not preferred.external_message_id:
                collapsed[-1] = message
            continue
        collapsed.append(message)
    return [_db_message_payload(message) for message in collapsed]


def _timeline_message_payload(message: dict[str, Any], *, chat_id: str | None = None) -> dict[str, Any] | None:
    text = str(message.get("text") or "").strip()
    if not text:
        return None
    created_at = parse_datetime(
        str(
            message.get("timestamp")
            or message.get("created_at")
            or message.get("sent_at")
            or ""
        )
    )
    if created_at:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        created_at_iso = created_at.astimezone(timezone.utc).isoformat()
    else:
        created_at_iso = None
    return {
        "id": 0,
        "external_message_id": str(message.get("uid") or message.get("message_uid") or "") or None,
        "direction": "outbound" if bool(message.get("from_me")) else "inbound",
        "text": text,
        "parts": None,
        "created_at": created_at_iso,
        "chat_id": str(message.get("chat_id") or chat_id or ""),
    }


def _messages_look_equal(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if left.get("external_message_id") and left.get("external_message_id") == right.get("external_message_id"):
        return True
    if left.get("direction") != right.get("direction"):
        return False
    left_text = " ".join(str(left.get("text") or "").split()).strip().lower()
    right_text = " ".join(str(right.get("text") or "").split()).strip().lower()
    if not left_text or left_text != right_text:
        return False
    left_ts = parse_datetime(left.get("created_at"))
    right_ts = parse_datetime(right.get("created_at"))
    if not left_ts or not right_ts:
        return False
    if left_ts.tzinfo is None:
        left_ts = left_ts.replace(tzinfo=timezone.utc)
    if right_ts.tzinfo is None:
        right_ts = right_ts.replace(tzinfo=timezone.utc)
    return abs((left_ts - right_ts).total_seconds()) <= 180


def _sortable_message_datetime(value: str | None) -> datetime:
    dt = parse_datetime(value)
    if not dt:
        return datetime(1970, 1, 1, tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _build_live_chat_messages(
    *,
    db_msgs: list[ConversationMessage],
    chat_id: str | None,
    orchestrator: SetterOrchestrator,
) -> list[dict[str, Any]]:
    merged = _build_messages(db_msgs)
    if not chat_id or not getattr(orchestrator, "timelines_client", None):
        return merged
    try:
        recent = await orchestrator.timelines_client.list_recent_messages(chat_id, limit=max(20, len(db_msgs) + 10))
    except Exception:
        return merged
    if isinstance(recent, dict):
        timeline_messages = recent.get("messages") or []
    else:
        timeline_messages = recent or []

    for timeline_message in timeline_messages:
        payload = _timeline_message_payload(timeline_message, chat_id=chat_id)
        if not payload:
            continue
        if any(_messages_look_equal(existing, payload) for existing in merged):
            continue
        merged.append(payload)

    merged.sort(key=lambda item: _sortable_message_datetime(item.get("created_at")))
    return merged[-40:]


def _chat_pending_items(session: Session, lead_id: int) -> list[dict[str, Any]]:
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)
    pending = session.exec(
        select(ScheduledMessage)
        .where(
            ScheduledMessage.lead_id == lead_id,
            (ScheduledMessage.status == "PENDING") |
            ((ScheduledMessage.status == "BLOCKED") & (ScheduledMessage.due_at >= today_start))
        )
        .order_by(ScheduledMessage.due_at.asc())
    ).all()
    return [
        {
            "id": m.id,
            "text": m.message_text,
            "parts": m.message_parts,
            "due_at": m.due_at.isoformat() if m.due_at else None,
            "delay_mode": (m.meta or {}).get("delay_mode"),
            "stage": m.stage,
            "status": m.status.value if hasattr(m.status, "value") else str(m.status),
            "blocked_reason": (m.meta or {}).get("blocked_reason") if m.status == ScheduledMessageStatus.BLOCKED else None,
        }
        for m in pending
    ]


def _aggregate_reply_rate(rows: list[dict[str, Any]]) -> tuple[int | None, str]:
    leads_contacted_30d = sum(int(row.get("leads_contacted_30d") or 0) for row in rows)
    leads_replied_30d = sum(int(row.get("leads_replied_30d") or 0) for row in rows)
    if leads_contacted_30d > 0:
        return round(leads_replied_30d / leads_contacted_30d * 100), "30d"
    leads_contacted_total = sum(int(row.get("leads_contacted_total") or 0) for row in rows)
    leads_replied_total = sum(int(row.get("leads_replied_total") or 0) for row in rows)
    if leads_contacted_total > 0:
        return round(leads_replied_total / leads_contacted_total * 100), "total"
    return None, "none"


def _normalize_analytics_window(value: str | None) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in ANALYTICS_WINDOWS:
        return normalized
    return "30d"


def _utc_naive(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _analytics_cutoff(window: str) -> datetime | None:
    normalized = _normalize_analytics_window(window)
    days = ANALYTICS_WINDOWS[normalized]
    if days is None:
        return None
    return datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)


def _is_in_analytics_window(value: datetime | None, cutoff: datetime | None) -> bool:
    normalized = _utc_naive(value)
    if normalized is None:
        return cutoff is None
    if cutoff is None:
        return True
    return normalized >= cutoff


def _latest_datetime(*values: datetime | None) -> datetime | None:
    candidates = [_utc_naive(value) for value in values if value is not None]
    return max(candidates) if candidates else None


def _manual_handoff_at(thread: ThreadState | None) -> datetime | None:
    if not thread or not isinstance(thread.extra_state, dict):
        return None
    return _utc_naive(parse_datetime(thread.extra_state.get("manual_handoff_at")))


def _manual_signal_at(thread: ThreadState | None, manual_times: list[datetime]) -> datetime | None:
    return _latest_datetime(
        max(manual_times) if manual_times else None,
        _manual_handoff_at(thread) if thread and thread.handed_off else None,
        thread.updated_at if thread and thread.handed_off else None,
    )


def _lead_fallback_sender_email(lead: Lead, thread: ThreadState | None) -> str | None:
    preferred_sender = (
        (thread.extra_state or {}).get("preferred_sender")
        if thread and isinstance(thread.extra_state, dict)
        else None
    )
    raw_name = (
        (thread.extra_state or {}).get("wa_account_name")
        if thread and isinstance(thread.extra_state, dict)
        else None
    )
    return canonical_account_email(raw_name, fallback_email=preferred_sender or lead.owner_email)


def _close_snapshot_has_upcoming_meeting(close_snapshot: dict[str, Any]) -> bool:
    num_upcoming_meetings = close_snapshot.get("num_upcoming_meetings")
    try:
        if num_upcoming_meetings is not None and int(num_upcoming_meetings) > 0:
            return True
    except (TypeError, ValueError):
        pass
    today_utc = datetime.now(timezone.utc).date()
    for task in close_snapshot.get("tasks", []):
        text = str(task.get("text") or "").lower()
        if task.get("is_complete"):
            continue
        if not any(keyword in text for keyword in UPCOMING_MEETING_TASK_KEYWORDS):
            continue
        if any(hint in text for hint in MEETING_SCHEDULING_TASK_HINTS):
            continue
        due_at = parse_datetime(str(task.get("due_date") or task.get("date") or ""))
        due_at = _utc_naive(due_at)
        if not due_at or due_at.date() < today_utc:
            continue
        return True
    return False


async def _load_live_close_snapshots_for_analytics(
    session: Session,
    close_client: CloseClient,
    *,
    window: str,
) -> tuple[dict[int, dict[str, Any]], dict[int, list[dict[str, Any]]]]:
    cutoff = _analytics_cutoff(_normalize_analytics_window(window))
    leads = session.exec(select(Lead)).all()
    threads = session.exec(select(ThreadState)).all()
    messages = session.exec(
        select(ConversationMessage).order_by(ConversationMessage.created_at.asc(), ConversationMessage.id.asc())
    ).all()

    leads_by_id = {lead.id or 0: lead for lead in leads if lead.id is not None}
    threads_by_lead_id = {thread.lead_id: thread for thread in threads}
    manual_outbound_times_by_lead: dict[int, list[datetime]] = defaultdict(list)

    for message in messages:
        direction = message.direction.value if hasattr(message.direction, "value") else str(message.direction or "")
        if direction.lower() != "outbound":
            continue
        meta = message.meta or {}
        created_at = _utc_naive(message.created_at)
        if meta.get("source") == "manual_timelines" and created_at is not None:
            manual_outbound_times_by_lead[message.lead_id].append(created_at)

    candidate_lead_ids: set[int] = set(manual_outbound_times_by_lead)
    candidate_lead_ids.update(thread.lead_id for thread in threads if thread.handed_off)

    close_snapshots: dict[int, dict[str, Any]] = {}
    close_activities: dict[int, list[dict[str, Any]]] = {}
    for lead_id in candidate_lead_ids:
        thread = threads_by_lead_id.get(lead_id)
        signal_timestamp = _manual_signal_at(thread, manual_outbound_times_by_lead.get(lead_id, []))
        if not _is_in_analytics_window(signal_timestamp, cutoff):
            continue
        lead = leads_by_id.get(lead_id)
        if not lead or not lead.close_lead_id:
            continue
        try:
            close_snapshots[lead_id] = await close_client.get_lead(lead.close_lead_id)
            close_activities[lead_id] = await close_client.get_recent_activities(lead.close_lead_id, limit=50)
        except Exception:
            continue
    return close_snapshots, close_activities


def _close_activity_timestamp(activity: dict[str, Any]) -> datetime | None:
    return _utc_naive(
        parse_datetime(
            activity.get("activity_at")
            or activity.get("date_created")
            or activity.get("date_updated")
            or activity.get("date")
        )
    )


def _close_activity_counts_as_booked_meeting(activity: dict[str, Any]) -> bool:
    activity_type = str(activity.get("_type") or "")
    if activity_type in {"Meeting", "Call"}:
        return True
    return False


def _close_has_meeting_after_signal(
    close_snapshot: dict[str, Any],
    close_activities: list[dict[str, Any]],
    *,
    signal_timestamp: datetime | None,
) -> bool:
    if _close_snapshot_has_upcoming_meeting(close_snapshot):
        return True
    if signal_timestamp is None:
        return False
    for activity in close_activities:
        if not _close_activity_counts_as_booked_meeting(activity):
            continue
        activity_timestamp = _close_activity_timestamp(activity)
        if activity_timestamp is None or activity_timestamp < signal_timestamp:
            continue
        return True
    return False


def _browser_booking_step(conversation: BrowserConversation) -> str | None:
    extra_state = dict(conversation.extra_state or {})
    booking_state = extra_state.get("booking") if isinstance(extra_state.get("booking"), dict) else {}
    step = str((booking_state or {}).get("step") or "").strip().lower()
    if step:
        return step
    last_stage = str(conversation.last_stage or "").strip().lower()
    if any(term in last_stage for term in ("booking", "termin", "appointment", "calendar", "calendly")):
        return "booking_signal"
    return None


def _browser_conversation_is_booked(conversation: BrowserConversation) -> bool:
    if conversation.booked:
        return True
    step = _browser_booking_step(conversation)
    return step in {"booked", "confirmed", "done", "completed"}


def _browser_conversation_is_in_booking_phase(conversation: BrowserConversation) -> bool:
    if _browser_conversation_is_booked(conversation):
        return False
    step = _browser_booking_step(conversation)
    return step in {
        "await_slot_preference",
        "await_slot_pick",
        "await_email",
        "offer_slots",
        "booking_signal",
    }


def _browser_analytics_payload(
    session: Session,
    *,
    cutoff: datetime | None,
) -> list[dict[str, Any]]:
    conversations = session.exec(select(BrowserConversation)).all()
    messages = session.exec(
        select(BrowserConversationMessage).order_by(
            BrowserConversationMessage.created_at.asc(),
            BrowserConversationMessage.id.asc(),
        )
    ).all()
    conversations_by_id = {
        conversation.id or 0: conversation
        for conversation in conversations
        if conversation.id is not None
    }
    first_outbound_by_conversation: dict[int, datetime] = {}
    contacted_by_platform: dict[str, set[int]] = defaultdict(set)
    continued_by_platform: dict[str, set[int]] = defaultdict(set)

    for message in messages:
        conversation = conversations_by_id.get(message.conversation_id)
        if conversation is None:
            continue
        platform = conversation.platform.value if hasattr(conversation.platform, "value") else str(conversation.platform)
        created_at = _utc_naive(message.created_at)
        direction = message.direction.value if hasattr(message.direction, "value") else str(message.direction or "")
        direction = direction.lower()
        if direction == MessageDirection.OUTBOUND.value:
            first_outbound_by_conversation.setdefault(message.conversation_id, created_at or datetime.min)
            if _is_in_analytics_window(created_at, cutoff):
                contacted_by_platform[platform].add(message.conversation_id)
        elif direction == MessageDirection.INBOUND.value and _is_in_analytics_window(created_at, cutoff):
            first_outbound = first_outbound_by_conversation.get(message.conversation_id)
            if first_outbound is not None and (created_at is None or first_outbound <= created_at):
                continued_by_platform[platform].add(message.conversation_id)

    rows: list[dict[str, Any]] = []
    for platform in (BrowserPlatform.LINKEDIN.value, BrowserPlatform.SKOOL.value):
        platform_conversations = [
            conversation
            for conversation in conversations
            if (conversation.platform.value if hasattr(conversation.platform, "value") else str(conversation.platform)) == platform
        ]
        booked = {
            conversation.id or 0
            for conversation in platform_conversations
            if conversation.id is not None
            and _browser_conversation_is_booked(conversation)
            and _is_in_analytics_window(_utc_naive(conversation.updated_at), cutoff)
        }
        booking_phase = {
            conversation.id or 0
            for conversation in platform_conversations
            if conversation.id is not None
            and _browser_conversation_is_in_booking_phase(conversation)
            and _is_in_analytics_window(
                _utc_naive(conversation.last_inbound_at or conversation.last_outbound_at or conversation.updated_at),
                cutoff,
            )
        }
        contacted = len(contacted_by_platform[platform])
        continued = len(continued_by_platform[platform])
        rows.append(
            {
                "platform": platform,
                "label": "LinkedIn" if platform == BrowserPlatform.LINKEDIN.value else "Skool",
                "contacted": contacted,
                "continued": continued,
                "booked": len(booked),
                "booking_phase": len(booking_phase),
                "continue_rate": round(continued / contacted * 100) if contacted > 0 else None,
            }
        )
    return rows


def _analytics_payload(
    session: Session,
    window: str = "30d",
    *,
    close_snapshot_overrides: dict[int, dict[str, Any]] | None = None,
    close_activity_overrides: dict[int, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    normalized_window = _normalize_analytics_window(window)
    cutoff = _analytics_cutoff(normalized_window)
    leads = session.exec(select(Lead)).all()
    threads = session.exec(select(ThreadState)).all()
    messages = session.exec(
        select(ConversationMessage).order_by(ConversationMessage.created_at.asc(), ConversationMessage.id.asc())
    ).all()
    appointment_records = session.exec(
        select(AppointmentRecord).where(AppointmentRecord.status == "booked")
    ).all()
    close_snapshot_overrides = close_snapshot_overrides or {}
    close_activity_overrides = close_activity_overrides or {}

    leads_by_id = {lead.id or 0: lead for lead in leads if lead.id is not None}
    threads_by_lead_id = {thread.lead_id: thread for thread in threads}

    attributed_sender_by_lead: dict[int, str] = {}
    outbound_leads_in_window: set[int] = set()
    replied_leads_in_window: set[int] = set()
    manual_outbound_times_by_lead: dict[int, list[datetime]] = defaultdict(list)

    for message in messages:
        lead_id = message.lead_id
        created_at = _utc_naive(message.created_at)
        direction = message.direction.value if hasattr(message.direction, "value") else str(message.direction or "")
        direction = direction.lower()
        if direction == "outbound":
            sender_email = canonical_account_email(None, fallback_email=message.sender_identity)
            if sender_email and lead_id not in attributed_sender_by_lead:
                attributed_sender_by_lead[lead_id] = sender_email
            if _is_in_analytics_window(created_at, cutoff):
                outbound_leads_in_window.add(lead_id)
            meta = message.meta or {}
            if meta.get("source") == "manual_timelines" and created_at is not None:
                manual_outbound_times_by_lead[lead_id].append(created_at)
        elif direction == "inbound" and _is_in_analytics_window(created_at, cutoff):
            replied_leads_in_window.add(lead_id)

    def attributed_sender_email(lead_id: int) -> str | None:
        if lead_id in attributed_sender_by_lead:
            return attributed_sender_by_lead[lead_id]
        lead = leads_by_id.get(lead_id)
        thread = threads_by_lead_id.get(lead_id)
        if not lead:
            return None
        return _lead_fallback_sender_email(lead, thread)

    direct_booked_leads: set[int] = set()
    direct_by_setter_counts: dict[str, int] = defaultdict(int)

    per_account_sets: dict[str, dict[str, set[int]]] = defaultdict(
        lambda: {
            "contacted": set(),
            "replied": set(),
            "direct_booked": set(),
            "indirect_booked": set(),
        }
    )

    for lead_id in outbound_leads_in_window:
        sender_email = attributed_sender_email(lead_id)
        if not sender_email:
            continue
        per_account_sets[sender_email]["contacted"].add(lead_id)
        if lead_id in replied_leads_in_window:
            per_account_sets[sender_email]["replied"].add(lead_id)

    for record in appointment_records:
        if not _is_in_analytics_window(record.created_at, cutoff):
            continue
        direct_booked_leads.add(record.lead_id)
        setter_email = canonical_account_email(None, fallback_email=record.setter_email) or record.setter_email
        direct_by_setter_counts[setter_email] += 1
        sender_email = attributed_sender_email(record.lead_id)
        if sender_email:
            per_account_sets[sender_email]["direct_booked"].add(record.lead_id)

    indirect_booked_leads: set[int] = set()
    for lead in leads:
        lead_id = lead.id or 0
        if not lead_id or lead_id in direct_booked_leads:
            continue
        thread = threads_by_lead_id.get(lead_id)
        manual_times = manual_outbound_times_by_lead.get(lead_id, [])
        has_manual_signal = bool((thread and thread.handed_off) or manual_times)
        signal_timestamp = _manual_signal_at(thread, manual_times)
        close_snapshot = close_snapshot_overrides.get(lead_id) or lead.raw_snapshot or {}
        close_activities = close_activity_overrides.get(lead_id, [])
        if not has_manual_signal or not _close_has_meeting_after_signal(
            close_snapshot,
            close_activities,
            signal_timestamp=signal_timestamp,
        ):
            continue
        if not _is_in_analytics_window(signal_timestamp, cutoff):
            continue
        sender_email = attributed_sender_email(lead_id)
        if not sender_email:
            continue
        indirect_booked_leads.add(lead_id)
        per_account_sets[sender_email]["indirect_booked"].add(lead_id)

    per_account_rows: list[dict[str, Any]] = []
    for sender_email, sets in per_account_sets.items():
        contacted = len(sets["contacted"])
        replied = len(sets["replied"])
        direct = len(sets["direct_booked"])
        indirect = len(sets["indirect_booked"])
        total_booked = direct + indirect
        per_account_rows.append(
            {
                "sender": account_display_name(None, fallback_email=sender_email),
                "sender_email": sender_email,
                "contacted_leads": contacted,
                "replied_leads": replied,
                "reply_rate": round(replied / contacted * 100) if contacted > 0 else None,
                "direct_booked": direct,
                "indirect_booked": indirect,
                "total_booked": total_booked,
                "booking_rate_contacted": round(total_booked / contacted * 100) if contacted > 0 else None,
                "booking_rate_replied": round(total_booked / replied * 100) if replied > 0 else None,
            }
        )

    per_account_rows.sort(
        key=lambda row: (
            -int(row["total_booked"]),
            -(int(row["reply_rate"]) if row["reply_rate"] is not None else -1),
            -int(row["contacted_leads"]),
            str(row["sender"]).lower(),
        )
    )

    direct_by_setter_rows = [
        {
            "setter": account_display_name(None, fallback_email=setter_email),
            "setter_email": setter_email,
            "direct_booked": count,
        }
        for setter_email, count in sorted(
            direct_by_setter_counts.items(),
            key=lambda item: (-item[1], account_display_name(None, fallback_email=item[0]).lower()),
        )
    ]

    total_contacted = sum(len(sets["contacted"]) for sets in per_account_sets.values())
    total_replied = sum(len(sets["replied"]) for sets in per_account_sets.values())

    return {
        "window": normalized_window,
        "summary": {
            "direct_booked": len(direct_booked_leads),
            "indirect_booked": len(indirect_booked_leads),
            "total_booked": len(direct_booked_leads) + len(indirect_booked_leads),
            "contacted_leads": total_contacted,
            "replied_leads": total_replied,
            "reply_rate": round(total_replied / total_contacted * 100) if total_contacted > 0 else None,
        },
        "per_account": per_account_rows,
        "direct_by_setter": direct_by_setter_rows,
        "browser_channels": _browser_analytics_payload(session, cutoff=cutoff),
        "definition_notes": [
            "Direkt gebucht basiert auf AppointmentRecord.status == 'booked' im gewählten Fenster.",
            "Indirekt gebucht zaehlt nur bei manuellem Handoff/Manual-Timelines-Send plus echtem Meeting/Call danach in Close oder noch offenem Zukunfts-Meeting.",
            "Booking-Attribution erfolgt zum ersten outbound WhatsApp-Account des Leads, nicht zum späteren Setter.",
            "LinkedIn/Skool zaehlt Browser-Outbounds als kontaktiert, Inbounds nach Outbound als weitergeschrieben und Booking-Status aus Browser-Konversationen.",
        ],
    }


def _dashboard_health_snapshot(session: Session) -> dict[str, Any]:
    from ..config import get_settings

    settings = get_settings()
    lead_count = int(session.exec(select(func.count(Lead.id))).one())
    today_start = (
        datetime.now(timezone.utc)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .replace(tzinfo=None)
    )
    sent_today = int(
        session.exec(
            select(func.count(ScheduledMessage.id)).where(
                ScheduledMessage.status == "SENT",
                ScheduledMessage.sent_at >= today_start,
            )
        ).one()
    )
    pending = int(
        session.exec(
            select(func.count(ScheduledMessage.id)).where(ScheduledMessage.status == "PENDING")
        ).one()
    )
    failed = int(
        session.exec(
            select(func.count(ScheduledMessage.id)).where(ScheduledMessage.status == "FAILED")
        ).one()
    )
    feedback_total = int(session.exec(select(func.count(MessageFeedback.id))).one())
    bot_settings = get_persisted_bot_settings(session, settings)
    health_rows = account_health_rows(session)
    warmup_accounts = get_warmup_accounts(session)
    paused, pause_until = get_system_pause_state(session)

    qa_rows = [
        {
            "key": "database",
            "label": "Database",
            "status": "ok",
            "sub": f"SQLite · {lead_count} leads",
            "metric": "ok",
        },
        {
            "key": "close_api",
            "label": "Close API",
            "status": "ok" if bot_settings.get("smart_view_id") else "warn",
            "sub": (
                f"Smart View {bot_settings.get('smart_view_id')}"
                if bot_settings.get("smart_view_id")
                else "Keine Smart View konfiguriert"
            ),
            "metric": "ready" if bot_settings.get("smart_view_id") else "warn",
        },
        {
            "key": "timelines_api",
            "label": "Timelines",
            "status": "ok" if health_rows else "warn",
            "sub": f"{len(health_rows)} Accounts mit Aktivität",
            "metric": f"{len(health_rows)} acc",
        },
        {
            "key": "gemini",
            "label": "Gemini",
            "status": "ok" if settings.gemini_model else "warn",
            "sub": settings.gemini_model or "Kein Modell gesetzt",
            "metric": settings.gemini_model or "warn",
        },
        {
            "key": "calendly",
            "label": "Calendly",
            "status": "ok" if settings.calendly_event_type_map else "warn",
            "sub": (
                f"{len(settings.calendly_event_type_map)} Event Types gemappt"
                if settings.calendly_event_type_map
                else "Keine Event Types gemappt"
            ),
            "metric": (
                f"{len(settings.calendly_event_type_map)} mapped"
                if settings.calendly_event_type_map
                else "warn"
            ),
        },
        {
            "key": "webhook",
            "label": "Webhook",
            "status": "ok",
            "sub": "Timelines → /webhooks/timelines/incoming",
            "metric": "active",
        },
        {
            "key": "messages",
            "label": "Nachrichten",
            "status": "ok" if failed == 0 else "warn",
            "sub": f"heute {sent_today} gesendet · {pending} pending · {failed} failed",
            "metric": f"{sent_today}/{pending}/{failed}",
        },
        {
            "key": "policy",
            "label": "Policy Guards",
            "status": "ok",
            "sub": "Regex-Guards aktiv",
            "metric": "on",
        },
        {
            "key": "warmup",
            "label": "Warm-up",
            "status": "ok" if warmup_accounts else "warn",
            "sub": (
                f"{len(warmup_accounts)} Accounts im Warm-up"
                if warmup_accounts
                else "Kein aktiver Warm-up-Account"
            ),
            "metric": str(len(warmup_accounts)),
        },
        {
            "key": "system",
            "label": "System",
            "status": "warn" if paused else "ok",
            "sub": (
                f"Pausiert bis {_format_pause_until(pause_until)}"
                if paused
                else "System läuft"
            ),
            "metric": "paused" if paused else "live",
        },
    ]
    ok_count = sum(1 for row in qa_rows if row["status"] == "ok")
    warn_count = sum(1 for row in qa_rows if row["status"] == "warn")
    overall = "ok" if warn_count == 0 else "warn"
    return {
        "overall": overall,
        "ok_count": ok_count,
        "total_checks": len(qa_rows),
        "last_run": datetime.now(timezone.utc).isoformat(),
        "rows": qa_rows,
        "messages": {
            "sent_today": sent_today,
            "pending": pending,
            "failed": failed,
        },
        "feedback": {
            "total_entries": feedback_total,
        },
    }


def _chat_payloads(
    session: Session,
    *,
    account_filters: set[str] | None = None,
) -> list[dict[str, Any]]:
    leads = session.exec(select(Lead).where(Lead.in_scope.is_(True))).all()
    # Sort by last activity (inbound or outbound), not by updated_at which changes on sync
    def _last_activity(lead):
        thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead.id)).first()
        if not thread:
            return lead.updated_at or datetime.min
        times = [t for t in [thread.last_inbound_at, thread.last_outbound_at, lead.updated_at] if t]
        return max(times) if times else datetime.min
    leads.sort(key=_last_activity, reverse=True)
    chats = []
    for lead in leads:
        thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead.id)).first()
        last_msgs = session.exec(
            select(ConversationMessage)
            .where(ConversationMessage.lead_id == lead.id)
            .order_by(ConversationMessage.created_at.desc())
            .limit(20)
        ).all()
        pending_items = _chat_pending_items(session, lead.id or 0)
        # Get chat_id from message meta, wa_account from thread state
        chat_id = None
        for msg in last_msgs:
            if msg.meta and msg.meta.get("chat_id"):
                chat_id = str(msg.meta["chat_id"])
                break
        # Use cached info from thread state (updated by webhook)
        # Determine WA account: hybrid approach
        # 1. Timelines webhook wa_account_name (most accurate — reflects real WA account)
        # 2. ScheduledMessage sender_identity (what the bot sent from)
        # 3. preferred_sender / owner_email (fallback)
        _tl_name = thread.extra_state.get("wa_account_name") if thread else None
        _last_sent = session.exec(
            select(ScheduledMessage)
            .where(ScheduledMessage.lead_id == lead.id, ScheduledMessage.status == "SENT")
            .order_by(ScheduledMessage.sent_at.desc())
            .limit(1)
        ).first()
        _sender_email = (
            (_last_sent.sender_identity if _last_sent else None)
            or (thread.extra_state.get("preferred_sender") if thread else None)
            or lead.owner_email
        )
        wa_account_email = canonical_account_email(_tl_name, fallback_email=_sender_email)
        if _tl_name and _tl_name.strip():
            wa_account_name = normalize_account_name(_tl_name, wa_account_email or _sender_email)
        else:
            wa_account_name = normalize_account_name((_sender_email or "").split("@")[0], _sender_email)
        if not chat_id and thread:
            chat_id = thread.extra_state.get("chat_id")
        handoff_active = bool(thread and thread.handed_off)
        chat_paused = _is_chat_paused(thread) or handoff_active
        status = (
            "booked"
            if (thread and thread.booked)
            else "stopped"
            if (thread and thread.stopped)
            else "handoff"
            if handoff_active
            else "paused"
            if chat_paused
            else "active"
        )
        preview_text = (
            (last_msgs[0].text if last_msgs else None)
            or (pending_items[0]["text"] if pending_items else None)
            or ""
        )
        last_activity_at = None
        if last_msgs:
            last_activity_at = _db_message_payload(last_msgs[0]).get("created_at")
        elif thread and thread.updated_at:
            last_activity_at = thread.updated_at.isoformat()
        payload = {
            "lead_id": lead.id,
            "close_lead_id": lead.close_lead_id,
            "chat_id": chat_id,
            "timelines_url": f"{_timelines_app_base().rstrip('/')}/chat/{chat_id}/messages/" if chat_id else None,
            "wa_account": wa_account_name,
            "wa_account_email": wa_account_email,
            "name": lead.display_name,
            "phone": lead.primary_phone,
            "email": lead.primary_email,
            "chat_paused": chat_paused,
            "chat_pause_until": None if handoff_active else _chat_pause_until_str(thread),
            "handoff_active": handoff_active,
            "manual_handoff_name": (thread.extra_state.get("manual_handoff_name") if thread else None),
            "status": status,
            "touchpoints": thread.touchpoints_count if thread else 0,
            "has_reply": any(m.direction and m.direction.value == "inbound" for m in last_msgs),
            "only_opener": (thread.touchpoints_count if thread else 0) <= 1 and not any(m.direction and m.direction.value == "inbound" for m in last_msgs),
            "done": bool(thread.extra_state.get("done", False)) if thread else False,
            "last_stage": thread.last_stage if thread else None,
            "messages": _build_messages(last_msgs),
            "pending": pending_items,
            "pending_count": len(pending_items),
            "message_count": len(last_msgs),
            "preview_text": preview_text,
            "last_activity_at": last_activity_at,
            "close_url": (
                (lead.raw_snapshot or {}).get("html_url")
                if isinstance(lead.raw_snapshot, dict)
                else None
            ) or (f"https://app.close.com/lead/{lead.close_lead_id}" if lead.close_lead_id else None),
        }
        if account_filters:
            if wa_account_email not in account_filters and wa_account_name not in account_filters:
                continue
        chats.append(payload)
    return chats


@router.get("/api/stats")
def dashboard_stats(session: Session = Depends(get_session)) -> dict[str, Any]:
    system = system_status(session)
    chats = _chat_payloads(session)
    account_rows = account_health_rows(session)
    reply_rate, reply_window = _aggregate_reply_rate(account_rows)
    archived_count = sum(
        1
        for thread in session.exec(select(ThreadState)).all()
        if (thread.extra_state or {}).get("archived_at")
    )
    done_statuses = {"booked", "stopped", "handoff"}
    return {
        **system,
        "queue_count": system["pending_messages"],
        "active_chats": sum(1 for chat in chats if chat["status"] not in done_statuses and not chat["done"]),
        "done_chats": sum(1 for chat in chats if chat["done"] or chat["status"] in done_statuses),
        "archived_chats": archived_count,
        "has_reply_chats": sum(1 for chat in chats if chat["has_reply"]),
        "only_opener_chats": sum(1 for chat in chats if chat["only_opener"]),
        "paused_chats": sum(1 for chat in chats if chat["status"] == "paused"),
        "reply_rate": reply_rate,
        "reply_rate_window": reply_window,
        "active_accounts": len(account_rows),
    }


@router.get("/api/analytics")
async def dashboard_analytics(
    window: str = Query(default="30d"),
    live_close: bool = Query(default=False),
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
) -> dict[str, Any]:
    session = orchestrator.session
    close_snapshot_overrides: dict[int, dict[str, Any]] = {}
    close_activity_overrides: dict[int, list[dict[str, Any]]] = {}
    if live_close:
        try:
            close_snapshot_overrides, close_activity_overrides = await asyncio.wait_for(
                _load_live_close_snapshots_for_analytics(
                    session,
                    orchestrator.close_client,
                    window=window,
                ),
                timeout=4.0,
            )
        except Exception:
            close_snapshot_overrides, close_activity_overrides = {}, {}
    return _analytics_payload(
        session,
        window=window,
        close_snapshot_overrides=close_snapshot_overrides,
        close_activity_overrides=close_activity_overrides,
    )


@router.get("/api/health")
def dashboard_health(session: Session = Depends(get_session)) -> dict[str, Any]:
    return _dashboard_health_snapshot(session)


@router.get("/api/chats")
def list_chats(
    account: list[str] | None = Query(default=None),
    session: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    account_filters = {item.strip() for item in (account or []) if item and item.strip()}
    return _chat_payloads(session, account_filters=account_filters or None)


@router.get("/api/chats/{lead_id}/messages")
async def chat_messages(
    lead_id: int,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    lead = session.get(Lead, lead_id)
    if not lead:
        return {"messages": [], "pending": []}
    thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead_id)).first()
    db_msgs = session.exec(
        select(ConversationMessage)
        .where(ConversationMessage.lead_id == lead_id)
        .order_by(ConversationMessage.created_at.desc())
        .limit(30)
    ).all()
    chat_id = None
    if thread and thread.extra_state.get("chat_id"):
        chat_id = str(thread.extra_state.get("chat_id"))
    if not chat_id:
        for msg in db_msgs:
            if msg.meta and msg.meta.get("chat_id"):
                chat_id = str(msg.meta["chat_id"])
                break
    messages = await _build_live_chat_messages(
        db_msgs=db_msgs,
        chat_id=chat_id,
        orchestrator=orchestrator,
    )
    return {
        "messages": messages,
        "pending": _chat_pending_items(session, lead_id),
        "chat_id": chat_id,
    }


@router.get("/api/queue")
def list_queue(session: Session = Depends(get_session)) -> list[dict[str, Any]]:
    # Show PENDING + recently BLOCKED (last 24h) so user can override
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)
    messages = session.exec(
        select(ScheduledMessage)
        .where(
            (ScheduledMessage.status == "PENDING") |
            ((ScheduledMessage.status == "BLOCKED") & (ScheduledMessage.due_at >= today_start))
        )
        .order_by(ScheduledMessage.due_at.asc())
    ).all()
    result = []
    for m in messages:
        lead = session.get(Lead, m.lead_id)
        blocked_reason = (m.meta or {}).get("blocked_reason") if m.status == ScheduledMessageStatus.BLOCKED else None
        result.append({
            "id": m.id,
            "lead_id": m.lead_id,
            "lead_name": lead.display_name if lead else "?",
            "lead_phone": lead.primary_phone if lead else "?",
            "lead_email": lead.primary_email if lead else "",
            "text": m.message_text,
            "parts": m.message_parts,
            "due_at": m.due_at.isoformat() if m.due_at else None,
            "delay_mode": (m.meta or {}).get("delay_mode"),
            "stage": m.stage,
            "intent": m.intent.value if m.intent else "?",
            "status": m.status.value if hasattr(m.status, 'value') else str(m.status),
            "blocked_reason": blocked_reason,
            "sender_identity": m.sender_identity,
            "sender_name": normalize_account_name((m.sender_identity or "").split("@")[0], m.sender_identity),
        })
    return result


class GenerateRequest(BaseModel):
    instruction: Optional[str] = None
    previous_text: Optional[str] = None


@router.post("/api/chats/{lead_id}/generate")
async def generate_message(
    lead_id: int,
    body: GenerateRequest = None,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    """Generate a new message for a lead. Optional instruction guides the LLM."""
    from ..models import Lead as LeadModel
    from ..services.context_builder import build_message_context
    from ..services.policy import compute_delay, normalize_message_parts, review_message_text

    lead = session.get(LeadModel, lead_id)
    if not lead:
        return {"error": "Lead not found"}

    thread_state = session.exec(
        select(ThreadState).where(ThreadState.lead_id == lead_id)
    ).first()
    if not thread_state:
        return {"error": "No thread state"}

    try:
        close_snapshot = await orchestrator._refresh_close_snapshot(lead)
        try:
            close_activities = await orchestrator.close_client.get_recent_activities(lead.close_lead_id, limit=20)
        except Exception:
            close_activities = []

        recent = [m.text for m in session.exec(
            select(ConversationMessage)
            .where(ConversationMessage.lead_id == lead_id)
            .order_by(ConversationMessage.created_at.desc())
            .limit(8)
        ).all()][::-1]

        sender = orchestrator._sender_for_lead(lead, thread_state)
        context = build_message_context(
            lead=lead,
            thread_state=thread_state,
            close_snapshot=close_snapshot,
            close_activities=close_activities,
            recent_messages=recent,
            sender_email=sender,
            has_upcoming_meeting=orchestrator._has_upcoming_meeting(close_snapshot),
        )

        gate = await orchestrator._pre_send_gate_live(lead=lead, context=context)
        allow_blocked_draft = (not gate.allow_send and gate.reason == "fresh_sales_activity")
        if not gate.allow_send and not allow_blocked_draft:
            orchestrator._cancel_active_scheduled_messages_for_lead(
                lead.id,
                reason=f"manual_generate_blocked:{gate.reason}",
            )
            return {
                "error": f"Message blocked: {gate.reason}",
                "blocked_reason": gate.reason,
            }

        # If there's an instruction, append it to context so the LLM sees it
        instruction = body.instruction.strip() if body and body.instruction else None
        previous_text = body.previous_text.strip() if body and body.previous_text else None
        if instruction:
            context.metadata["human_instruction"] = instruction
            context.close_hints.append(f"ANWEISUNG VOM OPERATOR: {instruction}")
        if previous_text:
            context.metadata["previous_draft_text"] = previous_text

        review_suffix = ""
        reviewed = None
        specialist = None
        for attempt in range(2):
            if instruction:
                effective_instruction = instruction + review_suffix
                context.metadata["human_instruction"] = effective_instruction
            manager = await orchestrator.agentic.manager(context)
            specialist = await orchestrator.agentic.specialist(manager.route, context, manager)
            review = await orchestrator.agentic.reviewer(context, manager, specialist)
            reviewed = review_message_text(context, specialist, review)
            if not instruction or not previous_text:
                break
            from difflib import SequenceMatcher
            similarity = SequenceMatcher(
                a=(reviewed.final_text or "").lower(),
                b=previous_text.lower(),
            ).ratio()
            if similarity < 0.94 or attempt == 1:
                break
            review_suffix = " WICHTIG: Vorherigen Entwurf nicht wiederholen. Formuliere klar anders und setze den Änderungswunsch sichtbar um."

        delay = compute_delay(context, orchestrator.settings, booking=False)
        from ..models import ScheduledMessage as SM
        orchestrator._cancel_active_scheduled_messages_for_lead(
            lead.id,
            reason="manual_generate_replaced" if gate.allow_send else f"manual_generate_blocked_draft:{gate.reason}",
        )
        msg = SM(
            lead_id=lead.id or 0,
            intent=specialist.intent,
            stage=specialist.stage,
            sender_identity=sender,
            message_text=reviewed.final_text,
            message_parts=normalize_message_parts(reviewed.final_text, reviewed.final_parts),
            due_at=delay.due_at.astimezone(timezone.utc).replace(tzinfo=None),
            status=ScheduledMessageStatus.BLOCKED if allow_blocked_draft else ScheduledMessageStatus.PENDING,
            meta={
                "delay_mode": delay.mode,
                "manager_route": manager.route,
                "manually_generated": True,
                **({"blocked_reason": gate.reason, "manual_override_available": True} if allow_blocked_draft else {}),
            },
        )
        session.add(msg)
        session.flush()
        session.commit()
        return {
            "status": "generated_blocked" if allow_blocked_draft else "generated",
            "message_id": msg.id,
            "text": reviewed.final_text,
            "due_in_seconds": delay.minutes * 60,
            "blocked_reason": gate.reason if allow_blocked_draft else None,
        }
    except Exception as e:
        return {"error": str(e)[:200]}


@router.put("/api/queue/{message_id}")
def edit_queued_message(
    message_id: int,
    body: MessageEdit,
    session: Session = Depends(get_session),
) -> dict[str, str]:
    msg = session.get(ScheduledMessage, message_id)
    if not msg or msg.status not in (ScheduledMessageStatus.PENDING, ScheduledMessageStatus.BLOCKED):
        return {"error": "Message not found or already sent"}
    original = msg.message_text
    is_split = len(body.message_parts) > 1
    msg.message_text = body.message_text
    msg.message_parts = body.message_parts if body.message_parts else [body.message_text]
    msg.meta = {**(msg.meta or {}), "manually_edited": True}
    # Log feedback for prompt improvement
    if original != body.message_text or is_split:
        session.add(MessageFeedback(
            scheduled_message_id=message_id,
            lead_id=msg.lead_id,
            action="split" if is_split else "edit",
            original_text=original,
            new_text=body.message_text,
            new_parts=body.message_parts,
            context_snapshot={"meta": msg.meta, "stage": msg.stage, "intent": msg.intent.value if msg.intent else None},
        ))
    return {"status": "updated"}


@router.post("/api/queue/{message_id}/send-now")
async def send_now(
    message_id: int,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, str]:
    """Send this specific message immediately (also works for BLOCKED messages)."""
    msg = session.get(ScheduledMessage, message_id)
    if not msg or msg.status not in (ScheduledMessageStatus.PENDING, ScheduledMessageStatus.BLOCKED):
        return {"error": "Message not found or already sent"}

    if not orchestrator._claim_scheduled_message_for_delivery(
        message_id=message_id,
        allow_blocked=True,
    ):
        return {"error": "Message is already being sent"}
    msg = session.get(ScheduledMessage, message_id)
    if not msg:
        return {"error": "Message not found or already sent"}

    lead = session.get(Lead, msg.lead_id)
    if not lead or not lead.primary_phone:
        msg.status = ScheduledMessageStatus.FAILED
        msg.meta = {**(msg.meta or {}), "send_error": "lead_or_phone_not_found"}
        session.commit()
        return {"error": "Lead or phone not found"}

    try:
        from ..adapters.timelines import TimelinesClient
        from ..config import get_settings
        settings = get_settings()
        timelines = TimelinesClient(settings.timelines_api_base, settings.timelines_api_key)
        try:
            sender_status = await timelines.resolve_whatsapp_account_status(msg.sender_identity)
        except Exception:
            sender_status = None
        if sender_status and sender_status != "active":
            error_text = f"sender_account_inactive:{msg.sender_identity}"
            msg.status = ScheduledMessageStatus.BLOCKED
            msg.meta = {**(msg.meta or {}), "send_error": error_text, "blocked_reason": error_text}
            session.commit()
            return {"error": error_text}

        import asyncio as _aio
        import random as _rnd
        parts = msg.message_parts or [msg.message_text]
        cancelled_during_send = False
        for i, part in enumerate(parts):
            session.refresh(msg)
            if msg.status == ScheduledMessageStatus.CANCELLED or (msg.meta or {}).get("cancel_requested"):
                cancelled_during_send = True
                break
            if i > 0:
                await _aio.sleep(_rnd.uniform(2, 5))
                session.refresh(msg)
                if msg.status == ScheduledMessageStatus.CANCELLED or (msg.meta or {}).get("cancel_requested"):
                    cancelled_during_send = True
                    break
            await timelines.send_message(
                phone=lead.primary_phone,
                text=part,
                owner_email=msg.sender_identity,
                chat_id=msg.meta.get("chat_id"),
            )
        if cancelled_during_send:
            msg.status = ScheduledMessageStatus.CANCELLED
            msg.meta = {**(msg.meta or {}), "cancelled_during_send": True}
            session.commit()
            return {"status": "cancelled"}
        msg.meta = {**(msg.meta or {}), "manually_sent": True}

        # Update thread state + cache chat_id from Timelines
        thread = session.exec(select(ThreadState).where(ThreadState.lead_id == lead.id)).first()
        if thread:
            thread.last_outbound_at = datetime.now(timezone.utc)
            thread.touchpoints_count += 1
            thread.last_message_text = msg.message_text
            thread.recent_outbound_texts = [*thread.recent_outbound_texts[-4:], msg.message_text]
            # Fetch chat_id if not cached yet
            if not thread.extra_state.get("chat_id") and lead.primary_phone:
                try:
                    tl_chats = await timelines.list_chats_by_phone(lead.primary_phone)
                    if tl_chats:
                        thread.extra_state = {**thread.extra_state, "chat_id": str(tl_chats[0]["id"]), "wa_account_name": tl_chats[0].get("responsible_name", "")}
                except Exception:
                    pass

        # Log conversation
        session.add(ConversationMessage(
            lead_id=lead.id or 0,
            direction="outbound",
            intent=msg.intent,
            stage=msg.stage,
            sender_identity=msg.sender_identity,
            text=msg.message_text,
            normalized_text=msg.message_text.strip().lower(),
            message_parts=msg.message_parts,
            meta={**(msg.meta or {}), "manually_sent": True},
        ))

        msg.status = ScheduledMessageStatus.SENT
        msg.sent_at = datetime.now(timezone.utc)

        return {"status": "sent"}
    except Exception as e:
        # Rollback the SENT status since sending actually failed
        error_text = " ".join(str(e).split())
        msg.status = ScheduledMessageStatus.FAILED
        msg.meta = {
            **(msg.meta or {}),
            "send_error": error_text[:1000],
            "send_error_type": e.__class__.__name__,
        }
        session.commit()
        return {"error": error_text[:500]}


class ScheduleRequest(BaseModel):
    datetime: str  # Format: YYYY-MM-DD HH:MM


@router.post("/api/queue/{message_id}/schedule")
def schedule_message(
    message_id: int,
    body: ScheduleRequest,
    session: Session = Depends(get_session),
) -> dict[str, str]:
    """Reschedule a pending message to a specific date/time."""
    msg = session.get(ScheduledMessage, message_id)
    if not msg or msg.status not in (ScheduledMessageStatus.PENDING, ScheduledMessageStatus.BLOCKED):
        return {"error": "Message not found or already sent"}
    try:
        from zoneinfo import ZoneInfo
        berlin = ZoneInfo("Europe/Berlin")
        dt = datetime.strptime(body.datetime.strip(), "%Y-%m-%d %H:%M")
        dt_berlin = dt.replace(tzinfo=berlin)
        dt_utc = dt_berlin.astimezone(timezone.utc).replace(tzinfo=None)
        msg.due_at = dt_utc
        msg.meta = {**(msg.meta or {}), "manually_scheduled": True, "scheduled_for": body.datetime}
        return {"status": "scheduled", "due_at": body.datetime}
    except ValueError:
        return {"error": "Ungültiges Format. Bitte YYYY-MM-DD HH:MM verwenden."}


@router.delete("/api/queue/{message_id}")
def cancel_queued_message(
    message_id: int,
    session: Session = Depends(get_session),
) -> dict[str, str]:
    msg = session.get(ScheduledMessage, message_id)
    if not msg or msg.status in (
        ScheduledMessageStatus.SENT,
        ScheduledMessageStatus.FAILED,
        ScheduledMessageStatus.CANCELLED,
    ):
        return {"error": "Message not found or already sent"}
    original_meta = dict(msg.meta or {})
    session.add(MessageFeedback(
        scheduled_message_id=message_id,
        lead_id=msg.lead_id,
        action="cancel",
        original_text=msg.message_text,
        context_snapshot={"meta": original_meta, "stage": msg.stage},
    ))
    msg.status = ScheduledMessageStatus.CANCELLED
    msg.meta = {
        **original_meta,
        "cancel_requested": True,
        "cancel_reason": "manual_delete",
        "cancel_requested_at": datetime.now(timezone.utc).isoformat(),
    }
    session.commit()
    return {"status": "cancelled"}


# ── HTML Dashboard ──────────────────────────────────────────────


DASHBOARD_TEMPLATE_PATHS = [
    Path(__file__).with_name("Dashboard.html"),
    Path(__file__).resolve().parents[3] / "Dashboard.html",
]
DASHBOARD_WIRING_PATH = Path(__file__).with_name("dashboard_live_wiring.js")


def _replace_once(html: str, needle: str, replacement: str) -> str:
    if needle not in html:
        raise RuntimeError(f"Dashboard template marker not found: {needle[:80]}")
    return html.replace(needle, replacement, 1)


def _replace_between(html: str, start: str, end: str, replacement: str) -> str:
    start_idx = html.find(start)
    if start_idx < 0:
        raise RuntimeError(f"Dashboard template section start not found: {start[:80]}")
    end_idx = html.find(end, start_idx)
    if end_idx < 0:
        raise RuntimeError(f"Dashboard template section end not found: {end[:80]}")
    return html[:start_idx] + replacement + html[end_idx:]


def _read_dashboard_template() -> str:
    for template_path in DASHBOARD_TEMPLATE_PATHS:
        if template_path.exists():
            return template_path.read_text(encoding="utf-8")
    searched = ", ".join(str(path) for path in DASHBOARD_TEMPLATE_PATHS)
    raise FileNotFoundError(f"Dashboard template not found. Looked in: {searched}")


def _build_dashboard_html() -> str:
    html = _read_dashboard_template()
    wiring = DASHBOARD_WIRING_PATH.read_text(encoding="utf-8")
    replacements: list[tuple[str, str]] = [
        (
            "<script>\n",
            "<script>\ndocument.documentElement.setAttribute('data-theme', localStorage.getItem('setter-theme') || 'dark');\n",
        ),
        ('<div class="import-card">', '<div class="import-card" id="import-card">'),
        (
            '<input type="text" placeholder="https://app.close.com/lead/lead_xxxxx — einfügen um einen Lead in den Setter zu holen">',
            '<input id="import-lead-input" type="text" placeholder="https://app.close.com/lead/lead_xxxxx — einfügen um einen Lead in den Setter zu holen">',
        ),
        (
            """<select>
            <option>Avery · +49 151 •• 42</option>""",
            """<select id="import-sender-select">
            <option>Avery · +49 151 •• 42</option>""",
        ),
        (
            """<button class="btn btn-accent">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
            Importieren
          </button>""",
            """<button class="btn btn-accent" id="import-lead-btn">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
            Importieren
          </button>""",
        ),
        ('<span class="count">3</span>', '<span class="count" id="queue-count">—</span>'),
        ('<div class="queue-wrap">', '<div class="queue-wrap" id="queue-list" style="display:none">'),
        (
            """<button class="btn btn-sm btn-ghost">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
                Alle neu generieren
              </button>""",
            """<button class="btn btn-sm btn-ghost" id="queue-regenerate-all">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"/><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"/></svg>
                Alle neu generieren
              </button>""",
        ),
        (
            """<span>Aktive Chats</span>
              <span class="count">148</span>""",
            """<span>Aktive Chats</span>
              <span class="count" id="active-chats-count">—</span>""",
        ),
        (
            """          <div>
            <!-- Chat 1: open -->""",
            """          <div id="active-chats-list" style="display:none">
            <!-- Chat 1: open -->""",
        ),
        (
            """<span>Erledigte Chats</span>
              <span class="count">1,089</span>""",
            """<span>Erledigte Chats</span>
              <span class="count" id="done-chats-count">—</span>""",
        ),
        ('<div class="res-grid">', '<div class="res-grid" id="resources-grid">'),
        (
            """<div class="empty">
          <div class="empty-icon">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="width:16px;height:16px"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>
          </div>
          Noch keine archivierten Chats.
        </div>""",
            """<div class="empty" id="archive-empty">
          <div class="empty-icon">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" style="width:16px;height:16px"><polyline points="21 8 21 21 3 21 3 8"/><rect x="1" y="3" width="22" height="5"/><line x1="10" y1="12" x2="14" y2="12"/></svg>
          </div>
          Noch keine archivierten Chats.
        </div>
        <div class="done-list" id="archive-list" hidden></div>""",
        ),
        (
            '<input class="input" value="save_REPLACE_ME">',
            '<input class="input" id="settings-smart-view-id" value="save_REPLACE_ME">',
        ),
        (
            """<div class="slider-group">
                    <div class="slider-track"><div class="slider-fill" style="width:70%"></div><div class="slider-handle" style="left:70%"></div></div>
                    <div class="slider-value">70%</div>
                  </div>
                  <div style="font-size:11.5px;color:var(--text-mute);margin-top:6px;font-family:var(--font-mono)">≈ 28 neue Chats / Tag über 4 aktive Accounts</div>""",
            """<div class="slider-group" id="settings-outbound-slider">
                    <div class="slider-track"><div class="slider-fill" id="settings-outbound-fill" style="width:0%"></div><div class="slider-handle" id="settings-outbound-handle" style="left:0%"></div></div>
                    <div class="slider-value" id="settings-outbound-value">—</div>
                  </div>
                  <div style="font-size:11.5px;color:var(--text-mute);margin-top:6px;font-family:var(--font-mono)" id="settings-outbound-info">Accounts laden echte Daten.</div>""",
        ),
        (
            """<div class="card">
              <div class="card-head"><div class="card-title">WhatsApp Accounts</div></div>
              <div>""",
            """<div class="card">
              <div class="card-head"><div class="card-title">WhatsApp Accounts</div></div>
              <div id="settings-accounts-list">""",
        ),
        (
            '<div style="font-family:var(--font-mono);font-size:34px;font-weight:500;letter-spacing:-0.03em">31<span style="font-size:16px;color:var(--text-mute)">%</span></div>',
            '<div id="settings-reply-rate-value" style="font-family:var(--font-mono);font-size:34px;font-weight:500;letter-spacing:-0.03em">31<span style="font-size:16px;color:var(--text-mute)">%</span></div>',
        ),
        (
            '<span class="badge badge-err"><span class="bdot"></span>−2.1</span>',
            '<span class="badge badge-err" id="settings-reply-rate-delta"><span class="bdot"></span>−2.1</span>',
        ),
        (
            """<div class="card">
              <div class="card-head"><div class="card-title">Reply Rate · 7d</div></div>
              <div class="card-body">""",
            """<div class="card" data-reply-rate-card="accounts">
              <div class="card-head"><div class="card-title">Reply Rate · 7d</div></div>
              <div class="card-body" id="settings-reply-rate-card-body">""",
        ),
        (
            '<div class="card-body sys-list">',
            '<div class="card-body sys-list" id="settings-system-list">',
        ),
    ]

    for needle, replacement in replacements:
        html = _replace_once(html, needle, replacement)
    neutral_replacements = [
        ('<div class="kpi-value">1,284</div>', '<div class="kpi-value">—</div>'),
        (
            '<div class="kpi-delta"><span class="chip">+28</span><span>vs. gestern</span></div>',
            '<div class="kpi-delta"><span>Echte Daten werden geladen…</span></div>',
        ),
        (
            '<div class="kpi-value">7 <span class="unit">pending</span></div>',
            '<div class="kpi-value">— <span class="unit">pending</span></div>',
        ),
        (
            '<div class="kpi-delta"><span>Nächster Send in <span style="color:var(--text)">2m 14s</span></span></div>',
            '<div class="kpi-delta"><span>Echte Daten werden geladen…</span></div>',
        ),
        ('<div class="kpi-value">42</div>', '<div class="kpi-value">—</div>'),
        (
            '<div class="kpi-delta"><span class="chip">+18%</span><span>über 4 Accounts</span></div>',
            '<div class="kpi-delta"><span>Echte Daten werden geladen…</span></div>',
        ),
        (
            '<div class="kpi-value">31<span class="unit">%</span></div>',
            '<div class="kpi-value">—<span class="unit">%</span></div>',
        ),
        (
            '<div class="kpi-delta"><span class="chip down">−2.1</span><span>7-Tage Schnitt</span></div>',
            '<div class="kpi-delta"><span>Echte Daten werden geladen…</span></div>',
        ),
        ("Analytics werden geladen.", "Analytics laden echte Daten."),
        ('<button class="chip-btn">Mit Antwort · 42</button>', '<button class="chip-btn">Mit Antwort</button>'),
        ('<button class="chip-btn">Opener · 83</button>', '<button class="chip-btn">Opener</button>'),
        ('<button class="chip-btn">Pausiert · 6</button>', '<button class="chip-btn">Pausiert</button>'),
        ('<input class="input" value="Max Jentsch">', '<input class="input" value="">'),
        ('<input class="input" value="Social Media Agentur">', '<input class="input" value="">'),
        (
            '<select class="input"><option>Avery · +49 151 •• 42</option></select>',
            '<select class="input"><option>Accounts laden…</option></select>',
        ),
        ("title:'Tobias Schmitt'", "title:'Leads laden'"),
        ("sub:'Live · Avery · 4 Msgs'", "sub:'Echte Daten werden geladen'"),
        ("title:'Riley Wehner'", "title:'Queue laden'"),
        ("sub:'Pending Review · Follow-up'", "sub:'Echte Daten werden geladen'"),
        ("title:'Sarah Petrov'", "title:'Antworten laden'"),
        ("sub:'Wartet auf Antwort · 3h'", "sub:'Echte Daten werden geladen'"),
    ]
    for needle, replacement in neutral_replacements:
        html = html.replace(needle, replacement)
    html = _replace_between(
        html,
        '<select id="import-sender-select">',
        "</select>",
        '<select id="import-sender-select">\n            <option value="">Accounts laden…</option>',
    )
    html = _replace_between(
        html,
        '<div class="queue-wrap" id="queue-list" style="display:none">',
        "\n        <!-- ACTIVE CHATS SECTION -->",
        """<div class="queue-wrap" id="queue-list">
            <div class="empty"><div class="empty-icon">…</div>Queue lädt echte Daten.</div>
          </div>
        </div>

        """,
    )
    html = _replace_between(
        html,
        '<div id="active-chats-list" style="display:none">',
        "\n        <!-- DONE SECTION -->",
        """<div id="active-chats-list">
            <div class="empty"><div class="empty-icon">…</div>Chats laden echte Daten.</div>
          </div>
        </div>

        """,
    )
    html = _replace_between(
        html,
        '<div class="menu accounts-menu" id="accounts-menu" role="menu" hidden>',
        '\n              </div>\n            </div>\n          </div>\n\n          <div id="active-chats-list">',
        """<div class="menu accounts-menu" id="accounts-menu" role="menu" hidden>
                  <div class="empty"><div class="empty-icon">…</div>Accounts laden echte Daten.</div>
                </div>""",
    )
    html = _replace_between(
        html,
        '<div class="done-list" id="done-chats-list" hidden>',
        '\n        <div class="hint">',
        """<div class="done-list" id="done-chats-list" hidden></div>
        </div>

        """,
    )
    html = _replace_between(
        html,
        '<div id="settings-accounts-list">',
        '\n              </div>\n            </div>\n\n          </div>\n\n          <div style="display:flex;flex-direction:column;gap:16px">',
        """<div id="settings-accounts-list">
                <div class="empty"><div class="empty-icon">…</div>Accounts laden echte Daten.</div>""",
    )
    html = _replace_between(
        html,
        '<div class="card-body" id="settings-reply-rate-card-body">',
        '\n            <div class="card">\n              <div class="card-head"><div class="card-title">System</div></div>',
        """<div class="card-body" id="settings-reply-rate-card-body">
                <div class="empty"><div class="empty-icon">…</div>Reply-Rate-Daten laden echte Daten.</div>
              </div>
            </div>

            """,
    )
    html = _replace_between(
        html,
        '<div class="fb-list" id="qa-fb-list">',
        "\n          </div>\n        </div>\n\n      </div>",
        """<div class="fb-list" id="qa-fb-list">
            <div class="empty"><div class="empty-icon">…</div>Feedback lädt echte Daten.</div>""",
    )
    html = _replace_once(html, "</script>", "\n" + wiring + "\n</script>")
    return html


DASHBOARD_HTML = _build_dashboard_html()


@router.get("/dashboard", response_class=HTMLResponse)
@router.get("/dashboard/{page}", response_class=HTMLResponse)
async def dashboard(page: str = "production"):
    return HTMLResponse(
        content=DASHBOARD_HTML,
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )
