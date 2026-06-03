from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlmodel import Session, select

from ..models import ConversationMessage, ThreadState


ACCOUNT_EMAIL_TO_NAME = {
    "primary@example.com": "Avery Setter",
    "admin@example.com": "Taylor Admin",
    "setter-2@example.com": "Jordan Setter",
    "setter-1@example.com": "Casey Setter",
    "setter-3@example.com": "Riley Setter",
    "setter-4@example.com": "Morgan Setter",
    "warmup-1@example.com": "Avery Setter 2",
    "warmup-2@example.com": "Quinn Setter",
    "warmup-3@example.com": "Avery Setter 3",
    "warmup-4@example.com": "Casey Setter 4",
    "warmup-5@example.com": "Avery Setter 4",
    "warmup-6@example.com": "Avery Setter 5",
    "warmup-7@example.com": "Casey Setter 2",
    "warmup-8@example.com": "Casey Setter 3",
    "warmup-9@example.com": "Casey Setter 5",
    "warmup-10@example.com": "Casey Setter 6",
    "warmup-11@example.com": "Casey Setter 11",
    "warmup-12@example.com": "Casey Setter 12",
    "warmup-13@example.com": "Casey Setter 13",
    "warmup-14@example.com": "Casey Setter 14",
    "warmup-15@example.com": "Avery Setter 15",
    "warmup-16@example.com": "Avery Setter 16",
    "warmup-17@example.com": "Casey Setter 17",
    "warmup-18@example.com": "Avery Setter 18",
    "support@example.com": "Parker Support",
}
ACCOUNT_NAME_TO_EMAIL = {name: email for email, name in ACCOUNT_EMAIL_TO_NAME.items()}
ACCOUNT_EMAIL_TO_BOT_NAME = {
    "primary@example.com": "Avery Setter",
    "admin@example.com": "Taylor Admin",
    "setter-2@example.com": "Jordan Setter",
    "setter-1@example.com": "Casey Setter",
    "setter-3@example.com": "Riley Setter",
    "setter-4@example.com": "Morgan Setter",
    "warmup-1@example.com": "Avery Setter",
    "warmup-2@example.com": "Quinn Setter",
    "warmup-3@example.com": "Avery Setter",
    "warmup-4@example.com": "Casey Setter",
    "warmup-5@example.com": "Avery Setter",
    "warmup-6@example.com": "Avery Setter",
    "warmup-7@example.com": "Casey Setter",
    "warmup-8@example.com": "Casey Setter",
    "warmup-9@example.com": "Casey Setter",
    "warmup-10@example.com": "Casey Setter",
    "warmup-11@example.com": "Casey Setter",
    "warmup-12@example.com": "Casey Setter",
    "warmup-13@example.com": "Casey Setter",
    "warmup-14@example.com": "Casey Setter",
    "warmup-15@example.com": "Avery Setter",
    "warmup-16@example.com": "Avery Setter",
    "warmup-17@example.com": "Casey Setter",
    "warmup-18@example.com": "Avery Setter",
    "support@example.com": "Parker Support",
}
ACCOUNT_ALIAS_TO_EMAIL = {
    "avery": "primary@example.com",
    "avery setter": "primary@example.com",
    "taylor": "admin@example.com",
    "taylor admin": "admin@example.com",
    "casey": "setter-1@example.com",
    "casey setter": "setter-1@example.com",
    "jordan": "setter-2@example.com",
    "jordan setter": "setter-2@example.com",
    "riley": "setter-3@example.com",
    "riley setter": "setter-3@example.com",
    "morgan": "setter-4@example.com",
    "morgan setter": "setter-4@example.com",
    "warmup 1": "warmup-1@example.com",
    "warmup 2": "warmup-2@example.com",
    "quinn": "warmup-2@example.com",
    "quinn setter": "warmup-2@example.com",
    "support": "support@example.com",
    "parker support": "support@example.com",
}
NEW_WA_ACCOUNT_EMAILS = {
    *(f"warmup-{idx}@example.com" for idx in range(1, 51)),
}


def is_risk_managed_whatsapp_account(email: str | None) -> bool:
    """Scaled WA seats are capped conservatively, even when they have little history."""
    local_part = str(email or "").strip().lower().split("@", 1)[0]
    return bool(re.fullmatch(r"(?:whatsapp\d*|warmup-\d+)", local_part))


def dynamic_daily_limit(
    *,
    leads_contacted: int,
    reply_rate: int,
    is_new_whatsapp_account: bool,
) -> int:
    if is_new_whatsapp_account:
        if leads_contacted >= 20 and reply_rate >= 60:
            return 5
        if leads_contacted >= 10 and reply_rate >= 40:
            return 4
        if leads_contacted >= 5 and reply_rate >= 25:
            return 3
        return 2
    if leads_contacted < 3:
        return 10
    if reply_rate >= 60:
        return 20
    if reply_rate >= 25:
        return 15
    if reply_rate >= 15:
        return 10
    if reply_rate >= 5:
        return 5
    return 3


def _clean_account_label(raw_name: str | None) -> str:
    return " ".join(str(raw_name or "").strip().split())


def account_display_name(raw_name: str | None, *, fallback_email: str | None = None) -> str:
    cleaned = _clean_account_label(raw_name)
    if cleaned and not cleaned.lower().startswith(("whatsapp", "warmup")):
        return cleaned
    if fallback_email and fallback_email in ACCOUNT_EMAIL_TO_NAME:
        return ACCOUNT_EMAIL_TO_NAME[fallback_email]
    if cleaned:
        return cleaned
    if fallback_email:
        return str(fallback_email).split("@")[0]
    return "Unbekannt"


def account_bot_name(raw_name: str | None = None, *, fallback_email: str | None = None) -> str:
    cleaned = _clean_account_label(raw_name)
    if cleaned and not cleaned.lower().startswith(("whatsapp", "warmup")):
        lowered = cleaned.lower()
        alias_email = ACCOUNT_ALIAS_TO_EMAIL.get(lowered)
        if alias_email and alias_email in ACCOUNT_EMAIL_TO_NAME:
            return ACCOUNT_EMAIL_TO_NAME[alias_email]
        return cleaned
    if fallback_email and fallback_email in ACCOUNT_EMAIL_TO_BOT_NAME:
        return ACCOUNT_EMAIL_TO_BOT_NAME[fallback_email]
    if fallback_email and fallback_email in ACCOUNT_EMAIL_TO_NAME:
        return ACCOUNT_EMAIL_TO_NAME[fallback_email]
    return "Avery Setter"


def canonical_account_email(raw_name: str | None, *, fallback_email: str | None = None) -> str | None:
    normalized_fallback = str(fallback_email or "").strip().lower() or None
    if normalized_fallback and normalized_fallback in ACCOUNT_EMAIL_TO_NAME:
        return normalized_fallback
    cleaned = _clean_account_label(raw_name)
    if cleaned in ACCOUNT_NAME_TO_EMAIL:
        return ACCOUNT_NAME_TO_EMAIL[cleaned]
    lowered = cleaned.lower()
    if lowered in ACCOUNT_ALIAS_TO_EMAIL:
        return ACCOUNT_ALIAS_TO_EMAIL[lowered]
    return normalized_fallback


def canonical_account_name(raw_name: str | None, *, fallback_email: str | None = None) -> str:
    email = canonical_account_email(raw_name, fallback_email=fallback_email)
    if email and email in ACCOUNT_EMAIL_TO_NAME:
        return ACCOUNT_EMAIL_TO_NAME[email]
    return ACCOUNT_EMAIL_TO_NAME.get("primary@example.com", "Avery Setter")


def account_health_rows(session: Session) -> list[dict[str, Any]]:
    """Compute per-account reply-rate metrics from the conversation history."""
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    cutoff_7d = now_utc - timedelta(days=7)
    cutoff_30d = now_utc - timedelta(days=30)

    lead_account_fallback: dict[int, str] = {}
    threads = session.exec(select(ThreadState)).all()
    for thread in threads:
        raw_name = (thread.extra_state or {}).get("wa_account_name")
        email = canonical_account_email(raw_name)
        if email:
            lead_account_fallback[thread.lead_id] = email

    inbound_leads: set[int] = set()
    inbound_leads_7d: set[int] = set()
    inbound_leads_30d: set[int] = set()
    messages = session.exec(select(ConversationMessage)).all()
    per_email: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "lead_ids": set(),
            "lead_ids_7d": set(),
            "lead_ids_30d": set(),
            "total_msgs": 0,
            "total_msgs_7d": 0,
            "total_msgs_30d": 0,
        }
    )
    for message in messages:
        direction = message.direction.value if hasattr(message.direction, "value") else str(message.direction or "")
        direction = direction.upper()
        if direction == "INBOUND":
            inbound_leads.add(message.lead_id)
            if message.created_at and message.created_at >= cutoff_7d:
                inbound_leads_7d.add(message.lead_id)
            if message.created_at and message.created_at >= cutoff_30d:
                inbound_leads_30d.add(message.lead_id)
            continue
        if direction != "OUTBOUND":
            continue
        email = canonical_account_email(None, fallback_email=message.sender_identity)
        if not email:
            email = lead_account_fallback.get(message.lead_id)
        if not email:
            continue
        per_email[email]["lead_ids"].add(message.lead_id)
        per_email[email]["total_msgs"] += 1
        if message.created_at and message.created_at >= cutoff_7d:
            per_email[email]["lead_ids_7d"].add(message.lead_id)
            per_email[email]["total_msgs_7d"] += 1
        if message.created_at and message.created_at >= cutoff_30d:
            per_email[email]["lead_ids_30d"].add(message.lead_id)
            per_email[email]["total_msgs_30d"] += 1

    rows: list[dict[str, Any]] = []
    for email, data in per_email.items():
        leads_contacted = len(data["lead_ids"])
        if leads_contacted <= 0:
            continue
        leads_replied = sum(1 for lead_id in data["lead_ids"] if lead_id in inbound_leads)
        reply_rate = round(leads_replied / leads_contacted * 100) if leads_contacted > 0 else 0
        leads_contacted_7d = len(data["lead_ids_7d"])
        leads_replied_7d = sum(1 for lead_id in data["lead_ids_7d"] if lead_id in inbound_leads_7d)
        reply_rate_7d = (
            round(leads_replied_7d / leads_contacted_7d * 100)
            if leads_contacted_7d > 0
            else None
        )
        leads_contacted_30d = len(data["lead_ids_30d"])
        leads_replied_30d = sum(1 for lead_id in data["lead_ids_30d"] if lead_id in inbound_leads_30d)
        reply_rate_30d = (
            round(leads_replied_30d / leads_contacted_30d * 100)
            if leads_contacted_30d > 0
            else None
        )
        dynamic_limit = dynamic_daily_limit(
            leads_contacted=leads_contacted,
            reply_rate=reply_rate,
            is_new_whatsapp_account=is_risk_managed_whatsapp_account(email),
        )
        rows.append(
            {
                "sender": ACCOUNT_EMAIL_TO_NAME.get(email, email),
                "sender_email": email,
                "leads_contacted": leads_contacted,
                "leads_replied": leads_replied,
                "reply_rate": reply_rate,
                "leads_contacted_total": leads_contacted,
                "leads_replied_total": leads_replied,
                "reply_rate_total": reply_rate,
                "leads_contacted_7d": leads_contacted_7d,
                "leads_replied_7d": leads_replied_7d,
                "reply_rate_7d": reply_rate_7d,
                "leads_contacted_30d": leads_contacted_30d,
                "leads_replied_30d": leads_replied_30d,
                "reply_rate_30d": reply_rate_30d,
                "total_messages": data["total_msgs"],
                "total_messages_7d": data["total_msgs_7d"],
                "total_messages_30d": data["total_msgs_30d"],
                "dynamic_limit": dynamic_limit,
                "is_new_whatsapp_account": is_risk_managed_whatsapp_account(email),
            }
        )
    rows.sort(key=lambda item: int(item["leads_contacted"]), reverse=True)
    return rows


def account_health_by_email(session: Session) -> dict[str, dict[str, Any]]:
    return {row["sender_email"]: row for row in account_health_rows(session)}
