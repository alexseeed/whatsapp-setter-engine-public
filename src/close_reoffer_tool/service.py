from __future__ import annotations

import html
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlmodel import Session, select

from .clients import CloseClient, DraftPersonalization, GeminiClient, TimelinesClient
from .config import Settings
from .models import ReofferRecord, ReofferStatus

logger = logging.getLogger(__name__)


@dataclass
class OwnerConfig:
    display_name: str
    sender_email: str
    email_account_id: str


@dataclass
class LeadContext:
    close_lead_id: str
    lead_name: str | None
    close_url: str | None
    contact_id: str | None
    contact_name: str | None
    contact_email: str | None
    contact_phone: str | None
    first_name: str | None
    closing_activity_id: str | None
    closing_date: datetime | None
    days_since_closing: int | None
    follow_up_due: bool
    latest_chat_activity_at: datetime | None
    has_active_whatsapp_chat: bool
    has_existing_marker: bool
    has_open_reoffer_task: bool
    owner_user_id: str | None
    owner_name: str | None
    owner_resolution_source: str | None
    task_owner_user_id: str | None
    task_owner_name: str | None
    sender_name: str | None
    sender_email: str | None
    email_account_id: str | None
    status_quo: str | None
    challenge: str | None
    goal: str | None
    note: str | None
    true_objection: str | None
    krisp_url: str | None
    gespraechsgrundlage: str | None
    resultat: str | None
    greeting: str
    fallback_opening_line: str
    fallback_personal_context_line: str
    fallback_cta_line: str
    special_offer_line: str
    fallback_email_subject: str
    marker_key: str
    task_dedup_key: str
    skip_reason: str | None


def normalize_email(raw: str | None) -> str | None:
    if not raw:
        return None
    value = str(raw).strip().lower()
    return value or None


def normalize_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    value = str(raw).strip()
    value = re.sub(r"[\s().-]", "", value)
    if value.startswith("00"):
        value = "+" + value[2:]
    if not value.startswith("+"):
        value = "+" + re.sub(r"[^0-9]", "", value)
    value = "+" + re.sub(r"[^0-9]", "", value[1:])
    return value if len(value) >= 8 else None


def clean_name(raw: str | None) -> str:
    return re.sub(r"\s+", " ", str(raw or "")).strip()


def extract_first_name(raw: str | None) -> str | None:
    value = re.sub(r"\s*\([^)]*\)\s*", " ", clean_name(raw))
    first = (value.split(" ")[0] if value else "").strip()
    letters = re.sub(r"[^A-Za-zÄÖÜäöüß-]", "", first)
    return letters or None


def parse_datetime(raw: Any) -> datetime | None:
    if raw in (None, ""):
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo else raw.replace(tzinfo=UTC)
    text = str(raw).strip()
    if not text:
        return None
    try:
        normalized = text.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None


def strip_html(raw: Any) -> str:
    text = str(raw or "")
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.I)
    text = re.sub(r"</p>", " ", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def clean_text(raw: Any) -> str:
    if isinstance(raw, list):
        return ", ".join(filter(None, (clean_text(item) for item in raw)))
    return strip_html(raw)


def shorten(raw: Any, max_len: int = 140) -> str:
    text = clean_text(raw)
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def compact_phrase(raw: Any, max_len: int = 90) -> str:
    text = clean_text(raw)
    if not text:
        return ""
    first_sentence = re.split(r"[.!?]", text, maxsplit=1)[0].strip() or text
    first_clause = re.split(r"[,(:;]", first_sentence, maxsplit=1)[0].strip() or first_sentence
    if len(first_clause) <= max_len:
        return first_clause.rstrip(",:;").strip()
    truncated = first_clause[:max_len]
    boundary = truncated.rfind(" ")
    if boundary > 40:
        truncated = truncated[:boundary]
    return truncated.rstrip(",:;").strip()


def normalize_text(raw: Any) -> str:
    value = unicodedata.normalize("NFD", str(raw or ""))
    value = "".join(char for char in value if unicodedata.category(char) != "Mn")
    value = re.sub(r"[^a-zA-Z0-9]+", " ", value).strip().lower()
    return re.sub(r"\s+", " ", value)


def note_text_value(note: dict[str, Any]) -> str:
    return clean_text(note.get("note_html") or note.get("note") or "")


def latest_chat_activity(chats: list[dict[str, Any]], messages: list[dict[str, Any]]) -> datetime | None:
    latest = None
    for chat in chats:
        for raw in (
            chat.get("updated_at"),
            chat.get("last_message_at"),
            chat.get("date_updated"),
            chat.get("created_at"),
        ):
            parsed = parse_datetime(raw)
            if parsed and (latest is None or parsed > latest):
                latest = parsed
    for message in messages:
        for raw in (
            message.get("timestamp"),
            message.get("created_at"),
            message.get("date_created"),
            message.get("sent_at"),
        ):
            parsed = parse_datetime(raw)
            if parsed and (latest is None or parsed > latest):
                latest = parsed
    return latest


def has_active_chat(chats: list[dict[str, Any]], messages: list[dict[str, Any]], *, max_days: int) -> bool:
    latest = latest_chat_activity(chats, messages)
    if latest is None:
        return False
    age = datetime.now(UTC) - latest
    return age.days < max_days


def format_date_de(raw: datetime | None) -> str | None:
    if raw is None:
        return None
    return raw.astimezone(UTC).strftime("%d.%m.%Y")


def build_html(lines: list[str]) -> str:
    paragraphs = []
    current: list[str] = []
    for line in lines:
        if line:
            current.append(html.escape(line))
            continue
        if current:
            paragraphs.append("<p>" + "<br>".join(current) + "</p>")
            current = []
    if current:
        paragraphs.append("<p>" + "<br>".join(current) + "</p>")
    return "<body>" + "".join(paragraphs) + "</body>"


def build_personal_line(*, challenge: str, goal: str, note: str, objection: str) -> str:
    snippets = [
        compact_phrase(goal, 110),
        compact_phrase(challenge, 110),
        compact_phrase(note, 110),
    ]
    for snippet in snippets:
        if snippet:
            return f"Ich habe mir aus dem Gespräch noch notiert: {snippet.rstrip('.!?,;:')}."
    objection_snippet = compact_phrase(objection, 110)
    if objection_snippet:
        return f"Wir hatten damals auch offen über {objection_snippet.rstrip('.!?,;:')} gesprochen."
    return "Euer Fall ist mir aus dem Gespräch noch gut im Kopf geblieben."


def describe_time_gap(days_since_closing: int | None) -> str:
    if days_since_closing is None:
        return "schon etwas her"
    if days_since_closing < 18:
        return "rund zwei Wochen her"
    if days_since_closing < 32:
        return "rund drei Wochen her"
    if days_since_closing < 45:
        return "rund einen Monat her"
    if days_since_closing < 330:
        months = max(2, round(days_since_closing / 30))
        return f"rund {months} Monate her"
    years = max(1, round(days_since_closing / 365))
    if years == 1:
        return "rund ein Jahr her"
    return f"rund {years} Jahre her"


def build_opening_line(days_since_closing: int | None) -> str:
    return f"unser Gespräch ist inzwischen {describe_time_gap(days_since_closing)}."


def strip_leading_greeting(raw: str) -> str:
    text = clean_text(raw)
    return re.sub(r"^(hallo|hi|guten tag)\s+[^,]{1,40},\s*", "", text, flags=re.I).strip()


def looks_like_offer_line(raw: str) -> bool:
    normalized = normalize_text(raw)
    if "sonderangebot" in normalized or "erfolgsgarantie" in normalized:
        return True
    return "alex" in normalized and ("auf mich zugekommen" in normalized or "kam nochmal auf mich zu" in normalized)


def contains_exact_day_count(raw: str) -> bool:
    return bool(re.search(r"\b\d+\s+tag\w*\b", normalize_text(raw)))


def finalize_sentence(raw: str) -> str:
    text = raw.strip().rstrip(",;:")
    if not text:
        return ""
    if text[-1] not in ".!?":
        text += "."
    return text


class ReofferService:
    def __init__(
        self,
        *,
        settings: Settings,
        session: Session,
        close_client: CloseClient,
        timelines_client: TimelinesClient,
        gemini_client: GeminiClient,
    ) -> None:
        self.settings = settings
        self.session = session
        self.close_client = close_client
        self.timelines_client = timelines_client
        self.gemini_client = gemini_client

    def build(self, *, dry_run: bool = False, limit: int | None = None) -> dict[str, Any]:
        users = self.close_client.list_users()
        summary = {"scanned": 0, "built": 0, "skipped": 0, "failed": 0, "skip_reasons": {}}
        max_items = limit or self.settings.close_reoffer_build_limit_per_run
        for lead in self.close_client.iter_saved_view_leads(
            self.settings.close_reoffer_saved_search_id,
            page_size=self.settings.close_reoffer_search_page_size,
        ):
            if summary["scanned"] >= max_items:
                break
            summary["scanned"] += 1
            try:
                context = self._build_context(lead, users=users)
                record = self._get_or_create_record(context)
                if context.skip_reason:
                    self._mark_skipped(record, context)
                    self.session.commit()
                    summary["skipped"] += 1
                    summary["skip_reasons"][context.skip_reason] = summary["skip_reasons"].get(context.skip_reason, 0) + 1
                    continue
                if record.status == ReofferStatus.SENT:
                    summary["skipped"] += 1
                    summary["skip_reasons"]["already_sent"] = summary["skip_reasons"].get("already_sent", 0) + 1
                    continue
                if dry_run:
                    logger.info("DRY RUN build for %s", context.close_lead_id)
                    summary["built"] += 1
                    continue
                personalization = self._generate_personalization(context)
                self._ensure_built(record, context, personalization)
                self.session.commit()
                summary["built"] += 1
            except Exception as exc:  # noqa: BLE001
                logger.exception("Build failed for lead %s", lead.get("id"))
                summary["failed"] += 1
                marker_key = str(lead.get("id") or "unknown")
                self._mark_failed(marker_key=marker_key, close_lead_id=str(lead.get("id") or ""), reason=str(exc))
                self.session.commit()
        return summary

    def send_ready(self, *, dry_run: bool = False) -> dict[str, Any]:
        if not self.settings.close_reoffer_allow_send:
            logger.warning("Send path is disabled by configuration.")
            return {"queued": 0, "sent": 0, "waiting": 0, "failed": 0, "disabled": True}
        summary = {"queued": 0, "sent": 0, "waiting": 0, "failed": 0}
        records = self.session.exec(
            select(ReofferRecord).where(ReofferRecord.status == ReofferStatus.BUILT)
        ).all()
        for record in records:
            summary["queued"] += 1
            try:
                task = self.close_client.get_task(record.task_id or "")
                if task.get("is_complete") is not True:
                    summary["waiting"] += 1
                    continue
                email = self.close_client.get_email_activity(record.draft_id or "")
                if str(email.get("status") or "").lower() in {"outbox", "sent"}:
                    record.status = ReofferStatus.SENT
                    record.sent_at = record.sent_at or datetime.now(UTC)
                    record.updated_at = datetime.now(UTC)
                    self.session.commit()
                    summary["sent"] += 1
                    continue
                if dry_run:
                    logger.info("DRY RUN send for marker %s", record.marker_key)
                    summary["sent"] += 1
                    continue
                self.close_client.send_draft(
                    record.draft_id or "",
                    sender=f'"{record.sender_name}" <{record.sender_email}>',
                    email_account_id=record.email_account_id or "",
                    send_in=self.settings.close_reoffer_send_in_seconds,
                )
                if not record.sent_note_saved:
                    self.close_client.add_note_html(
                        record.close_lead_id,
                        f"<body><p>[CC_REOFFER_SENT:{record.marker_key}] Re-Offer-Draft versendet.</p></body>",
                    )
                    record.sent_note_saved = True
                record.status = ReofferStatus.SENT
                record.sent_at = datetime.now(UTC)
                record.updated_at = datetime.now(UTC)
                self.session.commit()
                summary["sent"] += 1
            except Exception as exc:  # noqa: BLE001
                logger.exception("Send failed for marker %s", record.marker_key)
                record.status = ReofferStatus.FAILED
                record.skip_reason = str(exc)
                record.updated_at = datetime.now(UTC)
                self.session.commit()
                summary["failed"] += 1
        return summary

    def _generate_personalization(self, context: LeadContext) -> DraftPersonalization | None:
        prompt = (
            "Du schreibst kurze, natuerliche Re-Offer Follow-up-E-Mails auf Deutsch fuer Sales-Closer. "
            "Nutze nur die angegebenen Fakten aus dem Closing-Kontext und erfinde nichts dazu.\n\n"
            "Schreibe NUR gueltiges JSON im folgenden Format:\n"
            '{\n  "subject": "...",\n  "opening_line": "...",\n  "personal_note": "...",\n  "cta_line": "..."\n}\n\n'
            "Regeln:\n"
            "- Ton: persoenlich, souveraen, direkt, freundlich, du-Ansprache.\n"
            "- Keine Markdown-Formatierung, keine Emojis, keine Aufzaehlungen.\n"
            "- Jeder Satz muss sauber und vollstaendig enden. Keine Halbsätze, keine Ellipsen.\n"
            "- Keine Begruessung in den JSON-Feldern, weil die Mail bereits mit einer Begruessung startet.\n"
            "- \"opening_line\" ist genau ein Satz. Er bezieht sich auf das Gespraech und nutzt nur relative Zeitangaben wie \"vor rund zwei Wochen\", \"vor rund 7 Monaten\" oder \"vor rund 2 Jahren\". Keine exakten Tageszahlen.\n"
            "- \"personal_note\" ist genau ein kurzer Satz mit einem konkreten Punkt aus dem Gespraech. Kein Sonderangebot, kein Alex, keine Wiederholung aus \"opening_line\".\n"
            "- \"cta_line\" ist genau ein kurzer, weicher Call-to-Action ohne Druck und ohne Calendly-Link.\n"
            "- Die Formulierung zum Sonderangebot NICHT wiederholen. Sie steht bereits separat in der Mail.\n"
            "- Interne Links wie Krisp niemals in die Mail schreiben.\n\n"
            f"Kontext:\n"
            f"- Empfaenger Vorname: {context.first_name or '-'}\n"
            f"- Lead / Firma: {context.lead_name or '-'}\n"
            f"- Closing Call Datum: {format_date_de(context.closing_date) or '-'}\n"
            f"- Tage seit Closing Call: {context.days_since_closing or '-'}\n"
            f"- Gespraechsgrundlage: {context.gespraechsgrundlage or '-'}\n"
            f"- Status Quo: {context.status_quo or '-'}\n"
            f"- Engpass: {context.challenge or '-'}\n"
            f"- Ziel: {context.goal or '-'}\n"
            f"- Wahrer Einwand: {context.true_objection or '-'}\n"
            f"- Notiz: {context.note or '-'}\n"
            f"- Resultat: {context.resultat or '-'}\n"
            f"- Krisp-Link (nur interner Kontext, nicht in Mail nennen): {context.krisp_url or '-'}\n\n"
            "Bereits separat gesetzte Standardsaetze in der Mail:\n"
            f'- Begruessung: "{context.greeting}"\n'
            f'- Angebotssatz: "{context.special_offer_line}"\n'
            f'- Fallback fuer opening_line: "{context.fallback_opening_line}"\n'
            f'- Fallback fuer personal_note: "{context.fallback_personal_context_line}"\n'
            f'- Fallback fuer cta_line: "{context.fallback_cta_line}"\n'
        )
        try:
            return self.gemini_client.generate_personalization(prompt)
        except Exception:  # noqa: BLE001
            logger.exception("Gemini personalization failed for %s", context.close_lead_id)
            return None

    def _ensure_built(
        self,
        record: ReofferRecord,
        context: LeadContext,
        personalization: DraftPersonalization | None,
    ) -> None:
        subject = self._clean_line(
            getattr(personalization, "subject", None),
            context.fallback_email_subject,
        )
        opening_line = self._clean_line(
            getattr(personalization, "opening_line", None),
            context.fallback_opening_line,
            reject_offer_line=True,
            reject_exact_day_count=True,
        )
        personal_line = self._clean_line(
            getattr(personalization, "personal_note", None),
            context.fallback_personal_context_line,
            reject_offer_line=True,
        )
        cta_line = self._clean_line(
            getattr(personalization, "cta_line", None),
            context.fallback_cta_line,
            reject_offer_line=True,
        )
        lines = [
            context.greeting,
            "",
            opening_line,
            "",
            context.special_offer_line,
            "",
            personal_line,
            "",
            cta_line,
            "",
            "Liebe Grüße",
            context.sender_name or "Casey Setter",
        ]
        body_text = "\n".join(lines)
        body_html = build_html(lines)

        if not record.draft_id:
            draft = self.close_client.create_email_draft(
                lead_id=context.close_lead_id,
                contact_id=context.contact_id or "",
                owner_user_id=context.owner_user_id or "",
                to_email=context.contact_email or "",
                subject=subject,
                body_text=body_text,
                body_html=body_html,
                sender=f'"{context.sender_name}" <{context.sender_email}>',
                email_account_id=context.email_account_id or "",
            )
            record.draft_id = str(draft.get("id") or "")

        if not record.task_id:
            task = self.close_client.create_task(
                lead_id=context.close_lead_id,
                assigned_to=context.task_owner_user_id or "",
                text="Re-Offer-Draft prüfen und danach abhaken.",
                deduplication_key=context.task_dedup_key,
            )
            record.task_id = str(task.get("id") or "")

        if not record.created_note_saved:
            self.close_client.add_note_html(
                context.close_lead_id,
                (
                    "<body><p>"
                    f"[CC_REOFFER_CREATED:{context.marker_key}] "
                    "Re-Offer-Draft und Task erstellt."
                    "</p></body>"
                ),
            )
            record.created_note_saved = True

        record.status = ReofferStatus.BUILT
        record.skip_reason = None
        record.lead_name = context.lead_name
        record.close_url = context.close_url
        record.contact_id = context.contact_id
        record.contact_name = context.contact_name
        record.contact_email = context.contact_email
        record.contact_phone = context.contact_phone
        record.closing_activity_id = context.closing_activity_id
        record.closing_date = context.closing_date
        record.owner_user_id = context.owner_user_id
        record.owner_name = context.owner_name
        record.sender_name = context.sender_name
        record.sender_email = context.sender_email
        record.email_account_id = context.email_account_id
        record.built_at = record.built_at or datetime.now(UTC)
        record.last_evaluated_at = datetime.now(UTC)
        record.updated_at = datetime.now(UTC)
        record.meta = {
            "days_since_closing": context.days_since_closing,
            "owner_resolution_source": context.owner_resolution_source,
            "task_owner_user_id": context.task_owner_user_id,
            "task_owner_name": context.task_owner_name,
            "has_active_whatsapp_chat": context.has_active_whatsapp_chat,
            "latest_chat_activity_at": context.latest_chat_activity_at.isoformat()
            if context.latest_chat_activity_at
            else None,
            "status_quo": context.status_quo,
            "challenge": context.challenge,
            "goal": context.goal,
            "note": context.note,
            "true_objection": context.true_objection,
            "gespraechsgrundlage": context.gespraechsgrundlage,
            "resultat": context.resultat,
            "gemini_used": bool(personalization),
        }
        self.session.add(record)

    def _get_or_create_record(self, context: LeadContext) -> ReofferRecord:
        record = self.session.exec(
            select(ReofferRecord).where(ReofferRecord.marker_key == context.marker_key)
        ).first()
        if record:
            return record
        record = ReofferRecord(
            marker_key=context.marker_key,
            close_lead_id=context.close_lead_id,
            task_dedup_key=context.task_dedup_key,
        )
        self.session.add(record)
        self.session.flush()
        return record

    def _mark_skipped(self, record: ReofferRecord, context: LeadContext) -> None:
        record.status = ReofferStatus.SKIPPED
        record.skip_reason = context.skip_reason
        record.close_lead_id = context.close_lead_id
        record.lead_name = context.lead_name
        record.close_url = context.close_url
        record.contact_id = context.contact_id
        record.contact_name = context.contact_name
        record.contact_email = context.contact_email
        record.contact_phone = context.contact_phone
        record.closing_activity_id = context.closing_activity_id
        record.closing_date = context.closing_date
        record.owner_user_id = context.owner_user_id
        record.owner_name = context.owner_name
        record.sender_name = context.sender_name
        record.sender_email = context.sender_email
        record.email_account_id = context.email_account_id
        record.last_evaluated_at = datetime.now(UTC)
        record.updated_at = datetime.now(UTC)
        record.meta = {
            "days_since_closing": context.days_since_closing,
            "follow_up_due": context.follow_up_due,
            "has_active_whatsapp_chat": context.has_active_whatsapp_chat,
            "has_existing_marker": context.has_existing_marker,
            "has_open_reoffer_task": context.has_open_reoffer_task,
            "task_owner_user_id": context.task_owner_user_id,
            "task_owner_name": context.task_owner_name,
            "latest_chat_activity_at": context.latest_chat_activity_at.isoformat()
            if context.latest_chat_activity_at
            else None,
            "owner_resolution_source": context.owner_resolution_source,
        }
        self.session.add(record)

    def _mark_failed(self, *, marker_key: str, close_lead_id: str, reason: str) -> None:
        record = self.session.exec(
            select(ReofferRecord).where(ReofferRecord.marker_key == marker_key)
        ).first()
        if not record:
            record = ReofferRecord(
                marker_key=marker_key,
                close_lead_id=close_lead_id,
                task_dedup_key=f"failed:{marker_key}",
            )
        record.status = ReofferStatus.FAILED
        record.skip_reason = reason
        record.updated_at = datetime.now(UTC)
        record.last_evaluated_at = datetime.now(UTC)
        self.session.add(record)

    def _build_context(self, lead: dict[str, Any], *, users: list[dict[str, Any]]) -> LeadContext:
        close_lead_id = str(lead.get("id") or "").strip()
        primary_contact = self._pick_primary_contact(lead.get("contacts") or [])
        contact_id = str(primary_contact.get("id") or "").strip() or None
        contact_name = primary_contact.get("display_name") or primary_contact.get("name") or None
        contact_email = self._pick_email(primary_contact)
        contact_phone = self._pick_phone(primary_contact)
        first_name = extract_first_name(
            contact_name or lead.get("display_name") or lead.get("name") or ""
        )
        lead_owner_id = (
            lead.get("custom", {}).get(self.settings.close_reoffer_lead_owner_cf_id) or None
        )
        wiedervorlage_raw = (
            lead.get("custom", {}).get(self.settings.close_reoffer_wiedervorlage_cf_id) or None
        )

        closing_activities = self.close_client.list_custom_activities(
            close_lead_id,
            self.settings.close_reoffer_closing_activity_type_id,
        )
        closing = closing_activities[0] if closing_activities else None
        meetings = self.close_client.list_meetings(close_lead_id)
        notes = self.close_client.list_notes(close_lead_id)
        tasks = self.close_client.list_tasks(close_lead_id)
        chats = self.timelines_client.get_chats_by_phone(contact_phone or "")
        chat_messages = self.timelines_client.get_chat_messages(chats[0].get("id") if chats else None)

        closing_date = parse_datetime(closing.get("date_created") if closing else None) or parse_datetime(
            closing.get("activity_at") if closing else None
        )
        inferred_meeting = self._choose_reference_meeting(meetings, closing_date)
        effective_closing = closing_date or (inferred_meeting[0] if inferred_meeting else None)
        days_since_closing = (
            (datetime.now(UTC) - effective_closing).days if effective_closing else None
        )
        follow_up_due = True
        follow_up_at = parse_datetime(wiedervorlage_raw)
        if follow_up_at:
            follow_up_due = follow_up_at <= datetime.now(UTC)
        latest_chat_at = latest_chat_activity(chats, chat_messages)
        active_chat = has_active_chat(
            chats,
            chat_messages,
            max_days=self.settings.close_reoffer_active_chat_days,
        )

        resolved_owner, owner_source = self._resolve_owner(
            users=users,
            meetings=meetings,
            closing=closing,
            chat_messages=chat_messages,
            closing_date=effective_closing,
            lead_owner_id=lead_owner_id,
        )
        owner_email = normalize_email(
            (resolved_owner or {}).get("email") or self.settings.close_reoffer_fallback_owner_email
        )
        owner_cfg = self._owner_cfg(owner_email)
        task_owner = self._find_user_by_email(users, self.settings.close_reoffer_task_owner_email)

        status_quo = shorten(self._custom_field(closing, self.settings.close_reoffer_status_quo_cf_id))
        challenge = shorten(self._custom_field(closing, self.settings.close_reoffer_challenge_cf_id))
        goal = shorten(self._custom_field(closing, self.settings.close_reoffer_goal_cf_id))
        note = shorten(self._custom_field(closing, self.settings.close_reoffer_note_cf_id))
        true_objection = shorten(
            self._custom_field(closing, self.settings.close_reoffer_true_objection_cf_id)
        )
        krisp_url = self._custom_field(closing, self.settings.close_reoffer_krisp_url_cf_id)
        gespraechsgrundlage = shorten(
            self._custom_field(closing, self.settings.close_reoffer_gespraechsgrundlage_cf_id)
        )
        resultat = shorten(self._custom_field(closing, self.settings.close_reoffer_resultat_cf_id))

        marker_key = str(
            (closing or {}).get("id")
            or ":".join(
                [
                    close_lead_id or "lead",
                    contact_id or "contact",
                    effective_closing.date().isoformat() if effective_closing else "smart-view",
                ]
            )
        )
        base_marker = f"[CC_REOFFER:{marker_key}]"
        task_dedup_key = f"cc_reoffer:{marker_key}"
        created_marker = f"[CC_REOFFER_CREATED:{marker_key}]"
        sent_marker = f"[CC_REOFFER_SENT:{marker_key}]"
        notes_contain_marker = any(
            created_marker in note_text_value(entry) or sent_marker in note_text_value(entry)
            for entry in notes
        )
        open_task_exists = any(
            str(task.get("deduplication_key") or "") == task_dedup_key
            or base_marker in str(task.get("text") or "")
            for task in tasks
        )

        special_offer_line = (
            "Alex kam deswegen noch einmal auf mich zu, weil wir bei der Erfolgsgarantie "
            "ein kleines Sonderangebot machen können."
        )
        fallback_opening = build_opening_line(days_since_closing)
        greeting = f"Hallo {first_name}," if first_name else "Hallo,"
        fallback_personal = build_personal_line(
            challenge=challenge,
            goal=goal,
            note=note,
            objection=true_objection,
        )
        fallback_cta = "Wenn das Thema noch aktuell ist, können wir uns dazu gern kurz austauschen."

        skip_reason = None
        if not close_lead_id:
            skip_reason = "missing_lead_id"
        elif days_since_closing is not None and days_since_closing < self.settings.close_reoffer_min_days_since_closing:
            skip_reason = "closing_too_recent"
        elif not follow_up_due:
            skip_reason = "wiedervorlage_in_future"
        elif active_chat:
            skip_reason = "active_whatsapp_chat"
        elif notes_contain_marker:
            skip_reason = "marker_already_exists"
        elif open_task_exists:
            skip_reason = "reoffer_task_exists"
        elif not contact_id:
            skip_reason = "missing_contact_id"
        elif not contact_email:
            skip_reason = "missing_contact_email"
        elif not (resolved_owner or {}).get("id"):
            skip_reason = "missing_owner_user"
        elif not (task_owner or {}).get("id"):
            skip_reason = "missing_task_owner_user"
        elif not owner_cfg.email_account_id:
            skip_reason = "missing_email_account_mapping"

        return LeadContext(
            close_lead_id=close_lead_id,
            lead_name=lead.get("display_name") or lead.get("name"),
            close_url=lead.get("html_url")
            or lead.get("url")
            or (f"https://app.close.com/lead/{close_lead_id}/" if close_lead_id else None),
            contact_id=contact_id,
            contact_name=contact_name,
            contact_email=contact_email,
            contact_phone=contact_phone,
            first_name=first_name,
            closing_activity_id=(closing or {}).get("id"),
            closing_date=effective_closing,
            days_since_closing=days_since_closing,
            follow_up_due=follow_up_due,
            latest_chat_activity_at=latest_chat_at,
            has_active_whatsapp_chat=active_chat,
            has_existing_marker=notes_contain_marker,
            has_open_reoffer_task=open_task_exists,
            owner_user_id=(resolved_owner or {}).get("id"),
            owner_name=owner_cfg.display_name,
            owner_resolution_source=owner_source,
            task_owner_user_id=(task_owner or {}).get("id"),
            task_owner_name=self._user_display_name(task_owner),
            sender_name=owner_cfg.display_name,
            sender_email=owner_cfg.sender_email,
            email_account_id=owner_cfg.email_account_id,
            status_quo=status_quo or None,
            challenge=challenge or None,
            goal=goal or None,
            note=note or None,
            true_objection=true_objection or None,
            krisp_url=krisp_url or None,
            gespraechsgrundlage=gespraechsgrundlage or None,
            resultat=resultat or None,
            greeting=greeting,
            fallback_opening_line=fallback_opening,
            fallback_personal_context_line=fallback_personal,
            fallback_cta_line=fallback_cta,
            special_offer_line=special_offer_line,
            fallback_email_subject="Kurzes Update zu unserem Gespräch",
            marker_key=marker_key,
            task_dedup_key=task_dedup_key,
            skip_reason=skip_reason,
        )

    def _pick_primary_contact(self, contacts: list[dict[str, Any]]) -> dict[str, Any]:
        if not contacts:
            return {}
        for contact in contacts:
            emails = contact.get("emails") or []
            if any(entry.get("email") for entry in emails):
                return contact
        return contacts[0]

    def _pick_email(self, contact: dict[str, Any]) -> str | None:
        emails = contact.get("emails") or []
        for entry in emails:
            if str(entry.get("type") or "").lower() == "office" and entry.get("email"):
                return normalize_email(entry.get("email"))
        for entry in emails:
            if entry.get("email"):
                return normalize_email(entry.get("email"))
        return None

    def _pick_phone(self, contact: dict[str, Any]) -> str | None:
        phones = contact.get("phones") or []
        for entry in phones:
            if str(entry.get("type") or "").lower() == "mobile":
                return normalize_phone(entry.get("phone") or entry.get("phone_formatted"))
        for entry in phones:
            phone = normalize_phone(entry.get("phone") or entry.get("phone_formatted"))
            if phone:
                return phone
        return None

    def _custom_field(self, obj: dict[str, Any] | None, field_id: str) -> Any:
        if not obj:
            return None
        return obj.get(f"custom.{field_id}") or (obj.get("custom") or {}).get(field_id)

    def _user_display_name(self, user: dict[str, Any] | None) -> str | None:
        if not user:
            return None
        return (
            user.get("display_name")
            or user.get("full_name")
            or user.get("name")
            or " ".join(part for part in [user.get("first_name"), user.get("last_name")] if part).strip()
            or None
        )

    def _find_user_by_id(self, users: list[dict[str, Any]], user_id: str | None) -> dict[str, Any] | None:
        if not user_id:
            return None
        return next((user for user in users if user.get("id") == user_id), None)

    def _find_user_by_email(self, users: list[dict[str, Any]], email: str | None) -> dict[str, Any] | None:
        normalized = normalize_email(email)
        if not normalized:
            return None
        return next((user for user in users if normalize_email(user.get("email")) == normalized), None)

    def _find_user_by_name(self, users: list[dict[str, Any]], name: str | None) -> dict[str, Any] | None:
        normalized = normalize_text(name)
        if not normalized:
            return None
        for user in users:
            user_name = normalize_text(self._user_display_name(user))
            if normalized == user_name or normalized in user_name or user_name in normalized:
                return user
        return None

    def _choose_reference_meeting(
        self,
        meetings: list[dict[str, Any]],
        closing_date: datetime | None,
    ) -> tuple[datetime, dict[str, Any]] | None:
        enriched = []
        for meeting in meetings:
            parsed = parse_datetime(meeting.get("activity_at") or meeting.get("date_created"))
            if parsed:
                enriched.append((parsed, meeting))
        enriched.sort(key=lambda item: item[0], reverse=True)
        if not enriched:
            return None
        if not closing_date:
            return enriched[0]
        for parsed, meeting in enriched:
            if abs((parsed - closing_date).total_seconds()) <= 10 * 24 * 60 * 60:
                return parsed, meeting
        return enriched[0]

    def _choose_meeting_owner(
        self,
        meetings: list[dict[str, Any]],
        closing_date: datetime | None,
    ) -> dict[str, Any] | None:
        enriched = []
        for meeting in meetings:
            parsed = parse_datetime(meeting.get("activity_at") or meeting.get("date_created"))
            if parsed and (meeting.get("user_id") or meeting.get("user_name")):
                enriched.append((parsed, meeting))
        enriched.sort(key=lambda item: item[0], reverse=True)
        if not enriched:
            return None
        nearby = None
        if closing_date:
            for parsed, meeting in enriched:
                if parsed <= closing_date + timedelta(hours=12) and parsed >= closing_date - timedelta(days=10):
                    nearby = meeting
                    break
        return nearby or enriched[0][1]

    def _choose_chat_owner(
        self,
        messages: list[dict[str, Any]],
        closing_date: datetime | None,
    ) -> dict[str, Any] | None:
        internal = []
        for message in messages:
            if message.get("from_me") is not True:
                continue
            parsed = parse_datetime(
                message.get("timestamp")
                or message.get("created_at")
                or message.get("date_created")
                or message.get("sent_at")
            )
            if parsed:
                internal.append((parsed, message))
        internal.sort(key=lambda item: item[0], reverse=True)
        if not internal:
            return None
        if not closing_date:
            return internal[0][1]
        for parsed, message in internal:
            if parsed <= closing_date + timedelta(hours=36):
                return message
        return internal[0][1]

    def _resolve_owner(
        self,
        *,
        users: list[dict[str, Any]],
        meetings: list[dict[str, Any]],
        closing: dict[str, Any] | None,
        chat_messages: list[dict[str, Any]],
        closing_date: datetime | None,
        lead_owner_id: str | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        fallback_user = self._find_user_by_email(users, self.settings.close_reoffer_fallback_owner_email)
        meeting = self._choose_meeting_owner(meetings, closing_date)
        chat_owner_message = self._choose_chat_owner(chat_messages, closing_date)
        candidates = [
            (
                self._find_user_by_id(users, meeting.get("user_id")) if meeting else None,
                "meeting_user_id",
            ),
            (
                self._find_user_by_name(users, meeting.get("user_name")) if meeting else None,
                "meeting_user_name",
            ),
            (
                self._find_user_by_email(users, chat_owner_message.get("author_email")) if chat_owner_message else None,
                "chat_author_email",
            ),
            (
                self._find_user_by_name(users, chat_owner_message.get("author")) if chat_owner_message else None,
                "chat_author_name",
            ),
            (
                self._find_user_by_id(users, closing.get("user_id") if closing else None),
                "closing_activity_user",
            ),
            (self._find_user_by_id(users, lead_owner_id), "lead_owner"),
            (fallback_user, "fallback"),
        ]
        for user, source in candidates:
            if user:
                return user, source
        return None, None

    def _owner_cfg(self, owner_email: str | None) -> OwnerConfig:
        fallback_email = normalize_email(self.settings.close_reoffer_fallback_owner_email) or ""
        payload = self.settings.owner_map.get(owner_email or "") or self.settings.owner_map.get(fallback_email) or {}
        return OwnerConfig(
            display_name=str(payload.get("display_name") or "Casey Setter"),
            sender_email=str(payload.get("sender_email") or fallback_email),
            email_account_id=str(payload.get("email_account_id") or ""),
        )

    def _clean_line(
        self,
        value: str | None,
        fallback: str,
        *,
        reject_offer_line: bool = False,
        reject_exact_day_count: bool = False,
    ) -> str:
        text = str(value or fallback).strip().strip('"\'`')
        text = strip_leading_greeting(text)
        text = re.sub(r"\s+", " ", text)
        text = finalize_sentence(text)
        if not text or "…" in text:
            return fallback
        if reject_offer_line and looks_like_offer_line(text):
            return fallback
        if reject_exact_day_count and contains_exact_day_count(text):
            return fallback
        return text
