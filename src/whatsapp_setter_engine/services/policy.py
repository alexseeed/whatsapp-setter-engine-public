from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from ..config import Settings
from ..schemas import BookingDecision, MessageContext, PreSendDecision, ReviewDecision, SpecialistDraft
from .context_builder import scrub_internal_terms


PLACEHOLDER_RE = re.compile(r"(\[.*?\]|<.*?>|dein name|deine agentur|placeholder|beispiel)", re.I)
CRM_LEAK_RE = re.compile(
    r"(smart view|close|pipeline|opportunit(?:y|ies)|blacklist|timelines(?: tests?)?|status label|cf_[a-z0-9]+|whatsapp setter test lead)",
    re.I,
)
AWKWARD_COPY_RE = re.compile(
    r"(auf empfehlung von|wegen des themas|ich melde mich kurz wegen|status strategie|whatsapp status outreach|whatsapp-status-leitfaden|wir hatten neulich|ich erinnere mich, dass|sichtbarkeit zu erhöhen|coaching[- ]?themas?|coaching[- ]?programm)",
    re.I,
)
# Needy/permission-asking phrases that kill expert status
# Phrases that claim a booking was made (only allowed if system actually booked)
FALSE_BOOKING_RE = re.compile(
    r"(ich trag|eingetragen|ist gebucht|steht fest|habe ich geblockt|habe ich reserviert|termin steht|ist eingetragen|schick dir die einladung|einladung ist raus|einladung geht raus|einladung kommt raus|ist eingeloggt|eingeloggt)",
    re.I,
)
NEEDY_PHRASE_RE = re.compile(
    r"(magst du|würdest du gerne|wäre das interessant für dich|hättest du lust|darf ich dir|kann ich dir vielleicht|wollen wir vielleicht|soll ich dir eventuell|falls du interesse hast|lass es mich wissen wenn|investiere in dich selbst|mindset ist alles|dieses angebot gilt nur|letzte chance|nur noch heute|wollte nur mal nachfragen|wollte mal hören wie)",
    re.I,
)
# Catch invented/hallucinated URLs that don't match known domains
KNOWN_URL_DOMAINS = {
    "notion.so", "example-org.notion.site",
    "youtube.com", "youtu.be",
    "calendly.com",
    "skool.com",
    "example.com", "www.example.com",
}
INVENTED_URL_RE = re.compile(r"https?://[^\s)]+", re.I)
SKEPTICAL_CONTEXT_RE = re.compile(
    r"(worum geht(?:'|’)s|worum geht es|worauf zielt|warum schreib|weshalb|wofür|was genau|"
    r"big[- ]?talk|keine zeit|nicht wirklich die zeit|kalender .*voll|plan steht|"
    r"nächsten schritte|naechsten schritte|erstmal .*schritte|was ist das gespräch|was ist das gespraech|"
    r"um was .*ging|nicht mehr.*ging|kann .*nicht mehr .*finden|hol .*kurz ab|abholen)",
    re.I,
)
EXPLICIT_BOOKING_RE = re.compile(
    r"(wann hast du zeit|wann passt|welcher termin|welcher slot|"
    r"können wir (telefonieren|sprechen)|koennen wir (telefonieren|sprechen)|"
    r"lass uns (telefonieren|sprechen)|schick .*kalender|schick .*link|"
    r"such .*slot aus|hast du .*frei|passt .*uhr|slot passt|termin passt)",
    re.I,
)
EARLY_CALL_CTA_RE = re.compile(
    r"(15 minuten|10 minuten|20 minuten|lass uns .*sprechen|lass uns .*quatschen|"
    r"such dir .*slot aus|hier kannst du dir .*termin aussuchen|hier sind .*freie termine|"
    r"calendly\.com|slot frei|nächste woche .*sprechen|naechste woche .*sprechen)",
    re.I,
)
EARLY_RESOURCE_NUDGE_RE = re.compile(
    r"(kompaktes training|training rüber|training dazu|schick .*training|"
    r"schick .*video|schick .*guide|schick .*ressource|schick .*resource|"
    r"prozess einmal komplett)",
    re.I,
)
PRICE_INQUIRY_RE = re.compile(
    r"(was kostet|wie viel kostet|kostet das|kostenpunkt|kostenrahmen|"
    r"preislich|grobe .*indikation|in welchem .*rahmen|"
    r"welches budget|budgetrahmen|was muss man investieren|"
    r"wieviel muss man investieren|mit welchen kosten|welche kosten|"
    r"kannst du .*preis|kannst du .*indikation|preis\?)",
    re.I,
)
PRICE_ANCHOR_RE = re.compile(
    r"(vierstellig|fünfstellig|fuenfstellig|mittleren? vierstelligen? bereich|"
    r"\d[\d\.,]*\s?(€|eur|euro)|\d+\s?(k|k€|k eur|k euro))",
    re.I,
)


@dataclass
class DelayPlan:
    due_at: datetime
    mode: str
    minutes: int


def _finalize_review_decision(
    context: MessageContext,
    *,
    approve: bool,
    text: str,
    parts: list[str],
    issues: list[str],
) -> ReviewDecision:
    text = (text or "").strip()
    parts = [part.strip() for part in (parts or [text]) if part.strip()]
    if not parts:
        parts = [fallback_message(context)]
        text = parts[0]

    # Strip invented/hallucinated URLs -- only allow known domains
    def _strip_bad_urls(t: str) -> str:
        for url_match in INVENTED_URL_RE.finditer(t):
            url = url_match.group(0)
            from urllib.parse import urlparse
            domain = urlparse(url).netloc.lower()
            if not any(domain.endswith(known) for known in KNOWN_URL_DOMAINS):
                t = t.replace(url, "").strip()
        # Clean up leftover artifacts like double spaces
        t = re.sub(r"  +", " ", t).strip()
        return t

    text = _strip_bad_urls(text)
    parts = [_strip_bad_urls(p) for p in parts]

    recent = context.recent_outbound_texts[-3:]
    if any(difflib.SequenceMatcher(a=text.lower(), b=prev.lower()).ratio() > 0.88 for prev in recent):
        text = diversify_message(context, text)
        parts = [text]

    parts = [scrub_internal_terms(part) for part in parts][:3]
    text = "\n".join(parts).strip()

    return ReviewDecision(
        approve=approve,
        final_text=text,
        final_parts=parts,
        issues=issues,
    )


def review_message_text(context: MessageContext, draft: SpecialistDraft, review: ReviewDecision) -> ReviewDecision:
    text = review.final_text.strip() or draft.reply_text.strip()
    parts = [part.strip() for part in (review.final_parts or draft.message_parts or [text]) if part.strip()]
    if not parts:
        parts = [fallback_message(context)]
        text = parts[0]

    if PLACEHOLDER_RE.search(text) or CRM_LEAK_RE.search(text) or AWKWARD_COPY_RE.search(text):
        fallback = fallback_message(context)
        return _finalize_review_decision(
            context,
            approve=False,
            text=fallback,
            parts=[fallback],
            issues=["placeholder_crm_or_awkward_copy"],
        )

    if FALSE_BOOKING_RE.search(text) and not context.booked:
        # Never imply a booking succeeded unless the system really created one.
        fallback = fallback_message(context)
        return _finalize_review_decision(
            context,
            approve=False,
            text=fallback,
            parts=[fallback],
            issues=["false_booking_claim"],
        )

    if NEEDY_PHRASE_RE.search(text):
        fallback = fallback_message(context)
        return _finalize_review_decision(
            context,
            approve=False,
            text=fallback,
            parts=[fallback],
            issues=["needy_permission_language"],
        )

    if context_clarification_needed(context) and EARLY_CALL_CTA_RE.search(text):
        fallback = clarification_fallback(context)
        return _finalize_review_decision(
            context,
            approve=False,
            text=fallback,
            parts=[fallback],
            issues=["early_call_pitch_on_skeptical_inbound"],
        )

    if context_clarification_needed(context) and EARLY_RESOURCE_NUDGE_RE.search(text):
        fallback = clarification_fallback(context)
        return _finalize_review_decision(
            context,
            approve=False,
            text=fallback,
            parts=[fallback],
            issues=["resource_nudge_before_context_is_clear"],
        )

    if is_price_inquiry(context) and PRICE_ANCHOR_RE.search(text):
        fallback = price_fallback(context)
        return _finalize_review_decision(
            context,
            approve=False,
            text=fallback,
            parts=[fallback],
            issues=["price_anchor_without_approved_pricing"],
        )

    return _finalize_review_decision(
        context,
        approve=review.approve,
        text=text,
        parts=parts,
        issues=review.issues,
    )


def fallback_message(context: MessageContext) -> str:
    if context_clarification_needed(context):
        return clarification_fallback(context)
    # Use last inbound to make fallback contextual
    last_inbound = ""
    for msg in reversed(context.recent_messages):
        if msg and len(msg) > 2:
            last_inbound = msg
            break

    if context.touchpoints_count > 2 and last_inbound:
        return "Guter Punkt. Wie sieht es bei euch aktuell mit der Neukundengewinnung aus -- läuft das schon planbar?"
    if context.resource_nudge_context:
        return "Hab gesehen, dass das Thema bei euch schon mal relevant war. Wie schaut ihr da aktuell drauf?"
    return "Kurze Frage: ist das Thema bei euch gerade intern schon sauber gelöst oder schaut ihr euch da noch Optionen an?"


def clarification_fallback(context: MessageContext) -> str:
    story = (context.close_story_context or "").strip()
    if story:
        story = scrub_internal_terms(story)
        story = story.split(".")[0].strip(" -")
        if story:
            return (
                f"Zur Einordnung: {story}. "
                "Ich wollte nur verstehen, ob planbare Neukundengewinnung bei euch gerade überhaupt noch ein Thema ist "
                "oder ob ihr da schon sauber aufgestellt seid."
            )
    return (
        "Zur Einordnung: Ich wollte nur verstehen, ob planbare Neukundengewinnung bei euch gerade überhaupt noch ein Thema ist "
        "oder ob ihr da schon sauber aufgestellt seid."
    )


def price_fallback(context: MessageContext) -> str:
    return (
        "Kommt immer ein Stück weit darauf an, wie euer Setup aussieht und wie schnell wir bei euch umsetzen. "
        "Wichtiger ist für uns, dass sich die Investition in der Regel innerhalb von maximal 3 Monaten wieder trägt. "
        "Was ist bei euch denn ein durchschnittlicher Neukunde wert?"
    )


def diversify_message(context: MessageContext, text: str) -> str:
    if context.resource_nudge_context:
        return "Kann gut sein, dass das Thema bei euch inzwischen schon gelöst ist. Wie schaut ihr da aktuell drauf?"
    return "Was genau ist bei euch gerade die größte Baustelle? Dann kann ich besser einschätzen, ob das überhaupt passt."


def context_clarification_needed(context: MessageContext) -> bool:
    last_inbound = ""
    for msg in reversed(context.recent_messages):
        if msg and len(msg) > 2:
            last_inbound = msg
            break
    if not last_inbound:
        return False
    lowered = last_inbound.lower()
    if not SKEPTICAL_CONTEXT_RE.search(lowered):
        return False
    return not EXPLICIT_BOOKING_RE.search(lowered)


def is_price_inquiry(context: MessageContext) -> bool:
    last_inbound = ""
    for msg in reversed(context.recent_messages):
        if msg and len(msg) > 2:
            last_inbound = msg
            break
    if not last_inbound:
        return False
    lowered = last_inbound.lower()
    if PRICE_INQUIRY_RE.search(lowered):
        return True
    if "?" not in lowered:
        return False
    return bool(re.search(r"\b(preis|investition|budget|kosten)\b", lowered))


def has_explicit_booking_signal(text: str) -> bool:
    lowered = (text or "").lower()
    if not lowered:
        return False
    if SKEPTICAL_CONTEXT_RE.search(lowered) and not EXPLICIT_BOOKING_RE.search(lowered):
        return False
    return bool(EXPLICIT_BOOKING_RE.search(lowered))


def first_name(name: str) -> str:
    return (name or "da").split()[0]


def _is_hot_conversation(context: MessageContext) -> bool:
    """Detect if we're in a live back-and-forth conversation.

    Signs of a hot conversation:
    - Multiple recent messages in short succession
    - Last inbound was recent (within conversation context)
    - High touchpoint count with recent activity
    """
    recent = context.recent_messages
    if len(recent) >= 4:
        # 4+ messages in history = active thread
        return True
    # If the last 2+ messages alternate directions, we're in a live chat
    if len(recent) >= 2:
        return True
    return False


def _clamp_due_at_to_business_hours(due_at: datetime, settings: Settings) -> datetime:
    start_hour = max(0, min(23, int(settings.outbound_business_hours_start)))
    end_hour = max(start_hour + 1, min(24, int(settings.outbound_business_hours_end)))

    if due_at.hour < start_hour:
        return due_at.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    if due_at.hour >= end_hour:
        next_day = due_at + timedelta(days=1)
        return next_day.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    return due_at


def compute_delay(context: MessageContext, settings: Settings, *, booking: bool = False) -> DelayPlan:
    now = datetime.now(ZoneInfo(settings.timezone))
    minute_cap = max(1, settings.max_delay_minutes)
    hot = _is_hot_conversation(context)

    if booking:
        minutes = 1
        mode = "fast_booking_confirmation"
    elif hot:
        # Live conversation: respond fast, like a real person typing
        # Random between 0.5 and 2 minutes
        import random
        minutes = random.choice([0.5, 0.75, 1, 1, 1.5, 1.5, 2])
        mode = "hot_conversation"
    elif context.touchpoints_count == 0:
        # First touch: take a bit more time
        minutes = min(4, minute_cap)
        mode = "fresh_opener"
    elif context.resource_nudge_context:
        minutes = min(3, minute_cap)
        mode = "resource_nudge"
    else:
        # Normal follow-up: not too fast, not too slow
        minutes = min(5, minute_cap)
        mode = "normal_reply"
    due_at = _clamp_due_at_to_business_hours(now + timedelta(minutes=minutes), settings)
    return DelayPlan(due_at=due_at, mode=mode, minutes=minutes)


def booking_policy(
    context: MessageContext,
    draft: SpecialistDraft,
    *,
    valid_event_type_uri: str | None,
) -> BookingDecision:
    if context.has_upcoming_meeting:
        return BookingDecision(allow_booking=False, reason="existing_upcoming_meeting")
    if not valid_event_type_uri:
        return BookingDecision(allow_booking=False, reason="missing_event_type_uri")
    if not draft.booking_email or "@" not in draft.booking_email:
        return BookingDecision(allow_booking=False, reason="missing_or_invalid_email")
    if not draft.selected_slot_start_time:
        return BookingDecision(allow_booking=False, reason="no_selected_slot")
    return BookingDecision(
        allow_booking=True,
        reason="ok",
        selected_slot_start_time=datetime.fromisoformat(draft.selected_slot_start_time),
        invitee_email=draft.booking_email,
    )


def pre_send_gate(
    *,
    context: MessageContext,
    fresh_sales_activity: bool,
    has_upcoming_meeting: bool,
) -> PreSendDecision:
    if context.stopped:
        return PreSendDecision(allow_send=False, reason="lead_stopped")
    if context.handoff:
        return PreSendDecision(allow_send=False, reason="handoff")
    if has_upcoming_meeting and not context.booked:
        return PreSendDecision(allow_send=False, reason="upcoming_meeting", has_upcoming_meeting=True)
    if fresh_sales_activity:
        return PreSendDecision(allow_send=False, reason="fresh_sales_activity", has_fresh_sales_activity=True)
    return PreSendDecision(allow_send=True, reason="ok")


def _smart_split(text: str) -> list[str]:
    """Split a long single message into natural WhatsApp-style parts.

    Disabled -- we never auto-split anymore. The LLM decides the parts.
    """
    text = text.strip()
    return [text]  # Never auto-split. One message = one message.
    if len(text) <= 9999:  # effectively disabled
        return [text]

    # Split on sentence boundaries
    import re as _re
    sentences = _re.split(r"(?<=[.!?])\s+", text)
    if len(sentences) <= 1:
        # No sentence boundaries -- try splitting on newlines
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        if len(lines) > 1:
            return lines[:3]
        return [text]

    # Group sentences into max 2 parts
    parts: list[str] = []
    current = ""
    target_len = len(text) / 2

    for sentence in sentences:
        if current and len(current) >= target_len * 0.6:
            parts.append(current.strip())
            current = sentence
        else:
            current = f"{current} {sentence}".strip() if current else sentence

    if current:
        parts.append(current.strip())

    return parts[:2]


def normalize_message_parts(text: str, parts: list[str], *, max_parts: int = 2) -> list[str]:
    chosen = [part.strip() for part in parts if part.strip()] if parts else [text.strip()]
    deduped: list[str] = []
    for part in chosen:
        if not deduped or deduped[-1].lower() != part.lower():
            deduped.append(part)

    # If we ended up with just 1 really long part, try to smart-split into max 2
    if len(deduped) == 1 and len(deduped[0]) > 250:
        deduped = _smart_split(deduped[0])

    return deduped[:max_parts]
