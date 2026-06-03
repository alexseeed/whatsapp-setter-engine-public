from __future__ import annotations

import re
import unicodedata
from typing import Any

from ..models import Lead, ResourceAsset, ThreadState
from ..schemas import MessageContext
from .account_limits import account_bot_name, account_display_name
from .libraries import chat_framework
from .normalization import normalize_phone, parse_datetime


FORBIDDEN_PATTERNS = [
    re.compile(r"\bsmart view\b", re.I),
    re.compile(r"\bclose\b", re.I),
    re.compile(r"\bpipeline\b", re.I),
    re.compile(r"\bopportunit(?:y|ies)\b", re.I),
    re.compile(r"\bblacklist\b", re.I),
    re.compile(r"\btimelines(?:\s+tests?)?\b", re.I),
    re.compile(r"\bstatus label\b", re.I),
    re.compile(r"\bwhatsapp setter test lead\b", re.I),
]
NAME_NOISE_TOKENS = {"test", "testing", "qa", "zzz", "lead", "setter", "smart", "view", "wa", "whatsapp"}
RESOURCE_SIGNUP_PATTERNS = (
    "lead funnel",
    "funnel vorlage",
    "vorlage eingetragen",
    "training",
    "guide",
    "ressource",
    "video",
)
LOW_CONTEXT_OUTREACH_PATTERNS = (
    "kontakt erstellt",
    "sms",
    "anrufversuch",
    "nicht erreicht",
    "keine antwort",
    "keine rückmeldung",
    "keine rueckmeldung",
    "mailbox",
    "voicemail",
    "durchwahl",
    "angerufen",
    "nicht drangegangen",
    "nicht rangegangen",
    "ohne erfolg",
    "follow up",
    "follow-up",
    "erneut versucht",
)
HIGH_CONTEXT_PATTERNS = (
    "gesprochen",
    "telefoniert",
    "meeting",
    "termin",
    "call vereinbart",
    "angebot",
    "budget",
    "case",
    "antwort",
    "rückmeldung",
    "rueckmeldung",
    "interesse",
    "kein interesse",
    "nicht interessiert",
    "demo",
    "closing call",
    "erreicht",
)
NEGATED_CONTEXT_PATTERNS = (
    "nicht erreicht",
    "keine antwort",
    "keine rueckmeldung",
    "keine rückmeldung",
    "ohne erfolg",
    "mailbox",
    "voicemail",
)


def scrub_internal_terms(text: str) -> str:
    cleaned = text or ""
    for pattern in FORBIDDEN_PATTERNS:
        cleaned = pattern.sub("Thema", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.-")
    return cleaned


def clean_person_name(name: str) -> str:
    raw = re.sub(r"[^A-Za-zÄÖÜäöüß\s-]", " ", name or "").strip()
    tokens = [token for token in raw.split() if token and token.lower() not in NAME_NOISE_TOKENS]
    if not tokens:
        return ""
    return " ".join(tokens[:2]).strip()


def external_display_name(close_snapshot: dict[str, Any], fallback: str) -> str:
    contacts = close_snapshot.get("contacts", [])
    for contact in contacts:
        for candidate in (
            str(contact.get("display_name") or ""),
            str(contact.get("name") or ""),
        ):
            cleaned = clean_person_name(candidate)
            if cleaned:
                return cleaned
    cleaned_fallback = clean_person_name(scrub_internal_terms(fallback))
    return cleaned_fallback or "da"


def build_external_context_blurb(close_snapshot: dict[str, Any]) -> str:
    parts: list[str] = []
    description = scrub_internal_terms(str(close_snapshot.get("description") or ""))
    if description:
        parts.append(description[:220])

    for opp in close_snapshot.get("opportunities", [])[:2]:
        product = scrub_internal_terms(str((opp.get("custom") or {}).get("cf_REPLACE_ME_PRODUCT") or ""))
        if product:
            parts.append(f"Angebot/Schwerpunkt wirkt nach {product}.")

    contacts = close_snapshot.get("contacts", [])
    for contact in contacts[:1]:
        for link in contact.get("integration_links") or []:
            name = scrub_internal_terms(str(link.get("name") or ""))
            if "lead funnel" in name.lower():
                parts.append("Die Person hat sich kürzlich etwas zum Lead Funnel angeschaut.")
                break

    return " ".join(dict.fromkeys(part for part in parts if part))


def _activity_time(activity: dict[str, Any]):
    return parse_datetime(
        activity.get("activity_at")
        or activity.get("date_created")
        or activity.get("date_updated")
    )


def recent_whatsapp_messages(activities: list[dict[str, Any]]) -> list[dict[str, str]]:
    rows: list[tuple[Any, dict[str, str]]] = []
    for activity in activities:
        if activity.get("_type") != "WhatsAppMessage":
            continue
        text = str(activity.get("text") or activity.get("message_markdown") or "").strip()
        if not text:
            continue
        direction = str(activity.get("direction") or "").lower()
        rows.append(
            (
                _activity_time(activity),
                {
                    "direction": "outbound" if direction == "outgoing" else "inbound",
                    "text": text,
                },
            )
        )
    rows.sort(key=lambda item: item[0] or parse_datetime("1970-01-01T00:00:00+00:00"))
    # Add date prefix to each message so the LLM knows when it was sent
    result = []
    for ts, row in rows:
        if ts:
            date_str = ts.strftime("%d.%m.%Y")
            row["text"] = f"[{date_str}] {row['text']}"
        result.append(row)
    return result


def _age_label(activity: dict[str, Any]) -> str:
    """Return a human-readable age label for an activity."""
    from datetime import datetime, timezone
    ts = parse_datetime(activity.get("date_created") or activity.get("date_updated"))
    if not ts:
        return ""
    now = datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    days = (now - ts).days
    if days < 1:
        return "heute"
    if days < 2:
        return "gestern"
    if days < 7:
        return f"vor {days} Tagen"
    if days < 30:
        return f"vor {days // 7} Wochen"
    if days < 365:
        return f"vor {days // 30} Monaten"
    return "vor über einem Jahr"


def _normalize_legacy_email_text(text: str) -> str:
    ascii_text = (
        unicodedata.normalize("NFKD", text or "")
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return re.sub(r"\s+", " ", ascii_text).strip().lower()


def _normalized_activity_text(activity: dict[str, Any]) -> str:
    text = " ".join(
        str(activity.get(field) or "")
        for field in (
            "text",
            "note",
            "message_markdown",
            "body_text",
            "subject",
            "summary",
            "title",
        )
    )
    return _normalize_legacy_email_text(text)


def _looks_like_resource_signup(text: str) -> bool:
    return any(pattern in text for pattern in RESOURCE_SIGNUP_PATTERNS)


def _looks_like_low_context_outreach(text: str) -> bool:
    return any(pattern in text for pattern in LOW_CONTEXT_OUTREACH_PATTERNS)


def _looks_like_meaningful_context(text: str) -> bool:
    if any(pattern in text for pattern in NEGATED_CONTEXT_PATTERNS):
        return False
    return any(pattern in text for pattern in HIGH_CONTEXT_PATTERNS)


def _is_ignored_legacy_mass_email(activity: dict[str, Any], text: str) -> bool:
    if (activity.get("_type") or "") != "Email":
        return False
    body = _normalize_legacy_email_text(text)
    subject = _normalize_legacy_email_text(str(activity.get("subject") or ""))

    is_agency_day_blast = (
        "agency day workshop in frankfurt" in body
        and "soll ich dir den link dazu kurz schicken" in body
    )
    has_team_meeting_case_signature = (
        subject == "termin"
        and re.search(r"im (letzten )?team[- ]meeting .*kurz", body) is not None
        and "deinen case" in body
    )
    has_team_meeting_pitch_copy = any(
        marker in body
        for marker in (
            "kostenfreien coaching-call anbieten",
            "klaren action-plan",
            "umsetzbaren quick-wins",
            "mini-reel-ads",
            "inbound selling system",
            "passt dir",
        )
    )
    is_team_meeting_pitch = has_team_meeting_case_signature and has_team_meeting_pitch_copy
    return is_agency_day_blast or is_team_meeting_pitch


def close_story_context(activities: list[dict[str, Any]]) -> str | None:
    recent_call = None
    recent_call_age = ""
    recent_email = None
    recent_custom = None
    funnel_note = None
    last_inbound = None
    for activity in activities:
        kind = activity.get("_type") or ""
        text = str(activity.get("text") or activity.get("note") or activity.get("message_markdown") or activity.get("body_text") or "").strip()
        lower = text.lower()
        if kind == "Call" and text and not recent_call:
            recent_call = scrub_internal_terms(text)
            recent_call_age = _age_label(activity)
        elif kind == "Email" and text and not recent_email:
            if _is_ignored_legacy_mass_email(activity, text):
                continue
            subject = str(activity.get("subject") or "").strip()
            direction = str(activity.get("direction") or "").lower()
            recent_email = {"subject": subject, "direction": direction, "body": scrub_internal_terms(text[:200]), "age": _age_label(activity)}
        elif kind.startswith("CustomActivity") and text and not recent_custom:
            custom_type = str(activity.get("custom_activity_type_id") or activity.get("activity_type") or "Custom")
            recent_custom = {"type": custom_type, "text": scrub_internal_terms(text[:200]), "age": _age_label(activity)}
        elif kind == "Note" and "lead funnel" in lower:
            funnel_note = text
        elif kind == "WhatsAppMessage" and str(activity.get("direction") or "").lower() == "incoming" and text:
            if not last_inbound:
                last_inbound = text

    parts: list[str] = []
    if recent_call:
        age = recent_call_age or "kürzlich"
        parts.append(f"Es gab {age} einen Call. Notiz: {recent_call[:200]}. WICHTIG: Wenn das länger als 2 Wochen her ist, frage ob das Thema noch aktuell ist statt so zu tun als wäre es gerade erst passiert.")
    if recent_email:
        dir_text = "an den Lead" if recent_email["direction"] == "outgoing" else "vom Lead"
        age = recent_email.get("age", "kürzlich")
        parts.append(f"Es gab {age} eine E-Mail {dir_text}. Betreff: {recent_email['subject']}. Inhalt: {recent_email['body'][:150]}")
    if recent_custom:
        parts.append(f"Letzte Custom Activity: {recent_custom['text'][:150]}")
    if funnel_note:
        parts.append("Es gab Interesse am Lead Funnel.")
    if last_inbound:
        parts.append(f"Die letzte WhatsApp-Rückmeldung war: {scrub_internal_terms(last_inbound)}.")
    return " ".join(parts) or None


def detect_resource_nudge(close_snapshot: dict[str, Any]) -> str | None:
    haystack = " ".join(
        filter(
            None,
            [
                str(close_snapshot.get("description") or ""),
                str(close_snapshot.get("status_label") or ""),
                jsonish(close_snapshot.get("contacts", [])),
                jsonish(close_snapshot.get("tasks", [])),
                jsonish(close_snapshot.get("opportunities", [])),
            ],
        )
    ).lower()
    if "lead funnel" in haystack or "funnel" in haystack:
        return "Lead Funnel / Funnel war kürzlich Thema."
    if any(term in haystack for term in ("training", "youtube", "skool", "guide", "ressource", "video")):
        return "Es gab frisches Interesse an Training oder Ressource."
    return None


def detect_resource_nudge_from_activities(activities: list[dict[str, Any]]) -> str | None:
    haystack = " ".join(
        str(activity.get("text") or activity.get("note") or activity.get("message_markdown") or "")
        for activity in activities
    ).lower()
    if "lead funnel" in haystack or "funnel" in haystack:
        return "Lead Funnel / Funnel war kürzlich Thema."
    if any(term in haystack for term in ("training", "youtube", "skool", "guide", "video", "ressource")):
        return "Es gab frisches Interesse an Training oder Ressource."
    return None


def detect_cold_resource_signup_opener(
    activities: list[dict[str, Any]],
    *,
    resource_nudge: str | None,
) -> tuple[bool, str | None]:
    """Detect low-context resource signups that should use the special opener.

    This covers leads that only entered via a resource/training funnel and have
    maybe seen SMS/call attempts, but no real conversation context yet.
    """

    if not resource_nudge:
        return False, None

    saw_resource_signup = False
    for activity in activities:
        kind = str(activity.get("_type") or "")
        direction = str(activity.get("direction") or "").lower()
        text = _normalized_activity_text(activity)

        if kind == "WhatsAppMessage":
            if direction == "incoming" and text:
                return False, None
            continue
        if kind == "Meeting":
            return False, None
        if kind == "Email":
            if _is_ignored_legacy_mass_email(activity, text):
                continue
            return False, None
        if kind == "Call":
            if _looks_like_meaningful_context(text):
                return False, None
            continue
        if kind.startswith("CustomActivity"):
            if _looks_like_meaningful_context(text):
                return False, None
            if not (_looks_like_low_context_outreach(text) or _looks_like_resource_signup(text) or not text):
                return False, None
            saw_resource_signup = saw_resource_signup or _looks_like_resource_signup(text)
            continue
        if kind == "Note":
            if text.startswith("[py_setter_"):
                continue
            if _looks_like_meaningful_context(text):
                return False, None
            if _looks_like_resource_signup(text):
                saw_resource_signup = True
                continue
            if _looks_like_low_context_outreach(text):
                continue
            return False, None

    if not saw_resource_signup:
        return False, None

    if "lead funnel" in (resource_nudge or "").lower():
        return True, "Lead Funnel Vorlage"
    return True, "Training"


def jsonish(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(jsonish(item) for item in value)
    if isinstance(value, dict):
        return " ".join(jsonish(v) for v in value.values())
    return str(value or "")


def build_message_context(
    *,
    lead: Lead,
    thread_state: ThreadState | None,
    close_snapshot: dict[str, Any],
    close_activities: list[dict[str, Any]],
    recent_messages: list[str],
    sender_email: str,
    has_upcoming_meeting: bool = False,
) -> MessageContext:
    framework = chat_framework()
    external_context = build_external_context_blurb(close_snapshot)
    resource_nudge = detect_resource_nudge_from_activities(close_activities) or detect_resource_nudge(close_snapshot)
    story_context = close_story_context(close_activities)
    cold_resource_signup_opener, cold_resource_signup_label = detect_cold_resource_signup_opener(
        close_activities,
        resource_nudge=resource_nudge,
    )
    external_history = recent_whatsapp_messages(close_activities)
    external_recent_messages = [item["text"] for item in external_history[-8:]]
    # Warn LLM if conversation is stale
    from datetime import datetime, timezone, timedelta
    if external_history:
        _last_ts = None
        for act in reversed(close_activities):
            if act.get("_type") == "WhatsAppMessage":
                _last_ts = parse_datetime(act.get("date_created"))
                break
        if _last_ts and (datetime.now(timezone.utc) - (_last_ts if _last_ts.tzinfo else _last_ts.replace(tzinfo=timezone.utc))) > timedelta(days=14):
            _days_ago = (datetime.now(timezone.utc) - (_last_ts if _last_ts.tzinfo else _last_ts.replace(tzinfo=timezone.utc))).days
            external_recent_messages.append(f"[SYSTEM-HINWEIS: Die letzte Nachricht ist {_days_ago} Tage alt. Beziehe dich NICHT auf alte Termine, Calls oder Abmachungen als waeren sie aktuell. Frage stattdessen wie es aktuell steht.]")
    external_recent_outbounds = [item["text"] for item in external_history if item["direction"] == "outbound"][-5:]
    merged_recent_messages = [*external_recent_messages, *recent_messages][-8:]
    merged_recent_outbounds = [
        *external_recent_outbounds,
        *((thread_state.recent_outbound_texts if thread_state else [])[-5:]),
    ][-5:]
    touchpoints_count = max(
        thread_state.touchpoints_count if thread_state else 0,
        len(external_recent_outbounds),
    )
    close_hints = []
    if resource_nudge:
        close_hints.append("fresh_resource_interest")
    if has_upcoming_meeting:
        close_hints.append("upcoming_meeting")
    sender_raw_name = (thread_state.extra_state or {}).get("wa_account_name") if thread_state else None
    sender_display_name = account_display_name(sender_raw_name, fallback_email=sender_email)
    sender_bot_name = account_bot_name(sender_raw_name, fallback_email=sender_email)
    return MessageContext(
        lead_id=lead.id or 0,
        close_lead_id=lead.close_lead_id,
        lead_name=external_display_name(close_snapshot, lead.display_name),
        channel="whatsapp",
        primary_phone=lead.primary_phone,
        primary_email=lead.primary_email,
        sender_email=sender_email,
        external_context_blurb=external_context,
        close_story_context=story_context,
        resource_nudge_context=resource_nudge,
        recent_messages=merged_recent_messages,
        recent_outbound_texts=merged_recent_outbounds,
        touchpoints_count=touchpoints_count,
        booked=thread_state.booked if thread_state else False,
        stopped=thread_state.stopped if thread_state else False,
        handoff=thread_state.handed_off if thread_state else False,
        has_upcoming_meeting=has_upcoming_meeting,
        close_hints=close_hints or framework.get("principles", [])[:0],
        metadata={
            "status_label": close_snapshot.get("status_label"),
            "external_touchpoints_count": len(external_recent_outbounds),
            "last_external_inbound": external_recent_messages[-1] if external_recent_messages else None,
            "sender_display_name": sender_display_name,
            "sender_bot_name": sender_bot_name,
            "cold_resource_signup_opener": cold_resource_signup_opener,
            "cold_resource_signup_label": cold_resource_signup_label,
        },
    )


def find_relevant_resources(
    context_blurb: str,
    resource_nudge: str | None,
    story_context: str | None,
    recent_messages: list[str],
    resources: list[ResourceAsset],
    *,
    max_results: int = 3,
) -> list[dict[str, str]]:
    """Find resources relevant to the current conversation context.

    Matches resource tags against keywords from context, story, and conversation.
    Returns resources sorted by relevance (most tag matches first).
    Only returns resources with real URLs (not REPLACE_* placeholders).
    """
    haystack = " ".join([
        context_blurb or "",
        resource_nudge or "",
        story_context or "",
        " ".join(recent_messages[-5:]),
    ]).lower()

    scored: list[tuple[int, ResourceAsset]] = []
    for res in resources:
        if not res.active:
            continue
        if res.url.startswith("REPLACE"):
            continue
        score = sum(1 for tag in (res.tags or []) if tag.lower() in haystack)
        # Boost YouTube/VSL resources when training/video interest is detected
        if res.kind in ("youtube", "vsl") and any(
            term in haystack for term in ("training", "video", "youtube", "lernen", "zeigen", "anschauen")
        ):
            score += 2
        # Boost funnel resources when funnel is mentioned
        if any(tag in ("lead funnel", "funnel") for tag in (res.tags or [])) and "funnel" in haystack:
            score += 3
        if score > 0:
            scored.append((score, res))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [
        {"key": res.key, "title": res.title, "url": res.url, "summary": res.summary, "kind": res.kind}
        for _, res in scored[:max_results]
    ]


def primary_phone_from_close_snapshot(close_snapshot: dict[str, Any]) -> str | None:
    contacts = close_snapshot.get("contacts", [])
    for contact in contacts:
        for phone in contact.get("phones") or []:
            normalized = normalize_phone(phone.get("phone"))
            if normalized:
                return normalized
    return None


def primary_email_from_close_snapshot(close_snapshot: dict[str, Any]) -> str | None:
    contacts = close_snapshot.get("contacts", [])
    for contact in contacts:
        for email in contact.get("emails") or []:
            address = str(email.get("email") or "").strip().lower()
            if address:
                return address
    return None
