from __future__ import annotations

import hashlib
import json
import re
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import and_, or_, update
from sqlmodel import Session, select

from ..config import Settings
from ..db import commit_with_retry
from ..models import (
    AppointmentRecord,
    BrowserConversation,
    BrowserConversationMessage,
    BrowserPlatform,
    ConversationMessage,
    ExternalEvent,
    InboundReplyJob,
    InboundReplyJobStatus,
    Lead,
    MessageFeedback,
    MessageDirection,
    MessageIntent,
    ScheduledMessage,
    ScheduledMessageStatus,
    ThreadState,
)
from ..schemas import (
    DispatchResult,
    MessageContext,
    OutboundRunResult,
    PreSendDecision,
    ReviewDecision,
    TimelineIncomingPayload,
)
from .agentic_messaging import AgenticMessagingService
from .account_limits import (
    account_health_by_email,
    dynamic_daily_limit,
    is_risk_managed_whatsapp_account,
)
from .context_builder import (
    build_message_context,
    clean_person_name,
    primary_email_from_close_snapshot,
    primary_phone_from_close_snapshot,
)
from .normalization import normalize_phone, parse_datetime
from .policy import (
    compute_delay,
    fallback_message,
    first_name,
    has_explicit_booking_signal,
    normalize_message_parts,
    pre_send_gate,
    review_message_text,
)
from .system_state import (
    get_bot_settings as get_persisted_bot_settings,
    is_system_paused as is_system_paused_persisted,
)


# Global processing status tracker (in-memory)
# Key: lead_id, Value: {"status": "thinking"|"done"|"error", "started_at": datetime, "detail": str}
_processing_status: dict[int, dict[str, Any]] = {}
MELINA_BOOKING_POOL = (
    "setter-3@example.com",
    "setter-4@example.com",
    "setter-2@example.com",
)
MELINA_FALLBACK_BOOKING_SENDER = "setter-4@example.com"
GCAL_BOOKING_EVENT_NAME = "Skalierungs-Call"
GCAL_BOOKING_DESCRIPTION = (
    "Ereignisname: Skalierungs-Call\n\n"
    "Wir sprechen gemeinsam über deine aktuellen Herausforderungen & Ziele, "
    "um Lösungen & konkrete Handlungsanforderungen für dich zu definieren."
)
UPCOMING_MEETING_TASK_KEYWORDS = (
    "meeting",
    "call",
    "termin",
    "skalierungs",
)
MEETING_SCHEDULING_TASK_HINTS = (
    "terminieren",
    "vereinbaren",
    "buchen",
    "eintragen",
    "slot",
    "finden",
    "suchen",
)
ACTIVE_SALES_STATUS_KEYWORDS = (
    "terminierung",
    "setting",
    "erstgespräch",
    "erstgespraech",
    "skalierungscall",
    "skalierungs-call",
    "closing",
    "closing call",
    "cc",
    "angebot",
    "abschluss",
)
HUMAN_SALES_TASK_KEYWORDS = (
    "follow up",
    "follow-up",
    "wiedervorlage",
    "setting",
    "cc",
    "call",
    "termin",
    "skalierung",
    "closing",
    "angebot",
)
NON_BLOCKING_OUTREACH_TASK_KEYWORDS = (
    "kontakt erstellt",
    "sms",
    "anrufversuch",
    "nicht erreicht",
    "mailbox",
    "voicemail",
)
HUMAN_SALES_ACTIVITY_KEYWORDS = (
    "gesprochen",
    "telefoniert",
    "termin",
    "setting",
    "cc",
    "closing",
    "angebot",
    "skalierungscall",
    "erstgespräch",
    "erstgespraech",
)
NON_BLOCKING_ACTIVITY_KEYWORDS = (
    "anrufversuch",
    "nicht erreicht",
    "keine antwort",
    "keine rückmeldung",
    "keine rueckmeldung",
    "mailbox",
    "voicemail",
    "sms raus",
    "sms geschickt",
    "kontakt erstellt",
)
SALES_PROCESS_ACTIVITY_LOOKBACK_DAYS = 30


class SetterOrchestrator:
    def __init__(
        self,
        *,
        session: Session,
        settings: Settings,
        close_client,
        timelines_client,
        calendly_client,
        agentic: AgenticMessagingService,
    ) -> None:
        self.session = session
        self.settings = settings
        self.close_client = close_client
        self.timelines_client = timelines_client
        self.calendly_client = calendly_client
        self.agentic = agentic

    async def _active_whatsapp_sender_emails(self) -> set[str] | None:
        try:
            teammates = await self.timelines_client.workspace_teammates()
        except Exception:
            return None
        active: set[str] = set()
        for teammate in teammates:
            email = str(teammate.get("email") or "").strip().lower()
            if not email:
                continue
            for account in teammate.get("whatsapp_accounts") or []:
                if str(account.get("status") or "").strip().lower() == "active":
                    active.add(email)
                    break
        return active

    @staticmethod
    def _sender_inactive_reason(sender_email: str | None, active_sender_emails: set[str] | None) -> str | None:
        sender = str(sender_email or "").strip().lower()
        if not sender or active_sender_emails is None:
            return None
        if sender not in active_sender_emails:
            return f"sender_account_inactive:{sender}"
        return None

    def _count_sent_silent_followups_since(
        self,
        *,
        lead_id: int,
        last_inbound_at: datetime,
    ) -> int:
        boundary = last_inbound_at
        if boundary.tzinfo is not None:
            boundary = boundary.astimezone(timezone.utc).replace(tzinfo=None)
        return len(
            self.session.exec(
                select(ScheduledMessage)
                .where(ScheduledMessage.lead_id == lead_id)
                .where(ScheduledMessage.status == ScheduledMessageStatus.SENT)
                .where(ScheduledMessage.sent_at >= boundary)
            ).all()
        )

    @staticmethod
    def _lead_first_name_for_salutation(lead: Lead) -> str:
        raw = (lead.display_name or "").strip()
        if not raw:
            return ""
        if "@" in raw:
            raw = re.sub(r"[._+\-]+", " ", raw.split("@", 1)[0])
        cleaned = clean_person_name(raw)
        first = first_name(cleaned).strip()
        if not first:
            return ""
        if first.lower() in {"info", "office", "kontakt", "hello", "hallo", "team", "support", "sales", "mail", "admin", "agentur"}:
            return ""
        return first[:1].upper() + first[1:] if first.islower() else first

    @staticmethod
    def _silent_followup_nudge_text(
        *,
        lead: Lead,
        silent_followups_count: int,
    ) -> str:
        short_name = SetterOrchestrator._lead_first_name_for_salutation(lead)
        initial_named = [
            "{first_name}, wie sieht's da gerade aus?",
            "Kurze Nachfrage, {first_name}: ist das Thema bei euch gerade noch aktuell?",
        ]
        initial_generic = [
            "Kurze Nachfrage: Wie sieht's da gerade aus?",
            "Ist das Thema bei euch gerade noch aktuell?",
        ]
        closing_named = [
            "{first_name}, soll ich das Thema erstmal wieder parken?",
            "Kurze Nachfrage, {first_name}: lieber erstmal auf Eis legen?",
        ]
        closing_generic = [
            "Soll ich das Thema erstmal wieder parken?",
            "Lieber erstmal auf Eis legen?",
        ]
        if silent_followups_count >= 2:
            pool = closing_named if short_name else closing_generic
        else:
            pool = initial_named if short_name else initial_generic
        template = pool[(lead.id or 0) % len(pool)]
        return template.format(first_name=short_name) if short_name else template

    async def sync_smart_view(self) -> int:
        # Legacy auto-sync is intentionally disabled.
        # Smart View leads now go through the manual approval flow in the dashboard.
        return 0

    async def run_outbound(self) -> OutboundRunResult:
        system_paused, _ = is_system_paused_persisted(self.session)
        if system_paused:
            return OutboundRunResult(scanned_leads=0, queued_messages=0, skipped_leads=0, reasons=["system_paused"])
        queued = 0
        skipped = 0
        reasons: list[str] = []
        bot_settings = get_persisted_bot_settings(self.session, self.settings)
        enabled_accounts = set(bot_settings.get("enabled_accounts", []))
        active_sender_emails = await self._active_whatsapp_sender_emails()

        # Daily limit: count bot sends + manual sends per account, including queued sends.
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)
        today_end = today_start + timedelta(days=1)
        tracked_today_all = self.session.exec(
            select(ScheduledMessage)
            .where(
                ScheduledMessage.status.in_(
                    [
                        ScheduledMessageStatus.PENDING,
                        ScheduledMessageStatus.SENDING,
                        ScheduledMessageStatus.SENT,
                    ]
                )
            )
            .where(
                or_(
                    and_(ScheduledMessage.sent_at >= today_start, ScheduledMessage.sent_at < today_end),
                    and_(ScheduledMessage.sent_at.is_(None), ScheduledMessage.due_at >= today_start, ScheduledMessage.due_at < today_end),
                )
            )
        ).all()
        from collections import defaultdict
        sent_per_account: dict[str, set] = defaultdict(set)
        for m in tracked_today_all:
            if m.sender_identity:
                sent_per_account[m.sender_identity].add(m.lead_id)
        # Also count manual outbound sends (via Timelines) toward daily limits
        manual_today = self.session.exec(
            select(ConversationMessage)
            .where(ConversationMessage.direction == "outbound")
            .where(ConversationMessage.created_at >= today_start)
        ).all()
        for m in manual_today:
            meta = m.meta or {}
            if meta.get("source") == "manual_timelines" and meta.get("sender_email"):
                sent_per_account[meta["sender_email"]].add(m.lead_id)
        health_by_email = account_health_by_email(self.session)

        def _compute_dynamic_limit(sender_email: str) -> int:
            """Compute daily limit based on the same account-health stats as the dashboard."""
            health = health_by_email.get(sender_email)
            if health:
                return int(health.get("dynamic_limit") or 0)
            return dynamic_daily_limit(
                leads_contacted=0,
                reply_rate=0,
                is_new_whatsapp_account=is_risk_managed_whatsapp_account(sender_email),
            )

        # Cache dynamic limits per sender to avoid recalculation
        _dynamic_limit_cache: dict[str, int] = {}
        def _get_limit(sender_email: str) -> int:
            if sender_email not in _dynamic_limit_cache:
                _dynamic_limit_cache[sender_email] = _compute_dynamic_limit(sender_email)
            return _dynamic_limit_cache[sender_email]

        candidates = self.session.exec(
            select(Lead).where(Lead.in_scope.is_(True)).order_by(Lead.updated_at.desc())
        ).all()
        scanned = len(candidates)

        for lead in candidates[: self.settings.max_outbound_per_run * 5]:  # scan more, skip per-account
            # Feature: exclude "Bestandskunde" leads from bot outreach
            if lead.status_label == "Bestandskunde":
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: bestandskunde")
                continue
            local_sales_process_reason = self._sales_process_block_reason(
                lead.raw_snapshot or {},
                [],
            )
            if local_sales_process_reason:
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: {local_sales_process_reason}")
                continue
            thread_state = self._get_or_create_thread_state(lead)
            if thread_state.stopped or thread_state.handed_off or thread_state.booked:
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: terminal_state")
                continue
            # Skip snoozed / paused chats
            chat_pause = self._parse_extra_state_datetime(thread_state.extra_state.get("chat_paused_until"))
            if chat_pause and chat_pause > datetime.now(timezone.utc):
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: snoozed_until_{chat_pause.isoformat()}")
                continue
            if thread_state.last_outbound_at and not self._has_new_inbound_since_last_outbound(thread_state):
                last_out = thread_state.last_outbound_at
                if last_out.tzinfo is None:
                    last_out = last_out.replace(tzinfo=timezone.utc)
                cooldown_until = last_out + timedelta(hours=18)
                if cooldown_until > datetime.now(timezone.utc):
                    skipped += 1
                    reasons.append(f"{lead.close_lead_id}: outbound_cooldown")
                    continue

            # Skip if there's an active conversation (inbound in last 24h)
            # The inbound handler takes over in that case -- outbound should not interfere
            if thread_state.last_inbound_at:
                last_in = thread_state.last_inbound_at
                if last_in.tzinfo is None:
                    last_in = last_in.replace(tzinfo=timezone.utc)
                if (datetime.now(timezone.utc) - last_in) < timedelta(hours=24):
                    skipped += 1
                    reasons.append(f"{lead.close_lead_id}: active_conversation")
                    continue

            # Skip if there's already a PENDING message for this lead (prevents duplicates)
            existing_pending = self.session.exec(
                select(ScheduledMessage)
                .where(ScheduledMessage.lead_id == lead.id)
                .where(ScheduledMessage.status == ScheduledMessageStatus.PENDING)
            ).first()
            if existing_pending:
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: already_pending")
                continue

            # Follow-up rules:
            # NO follow-ups if lead never replied to opener
            if thread_state.touchpoints_count > 0 and not thread_state.last_inbound_at:
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: no_reply_to_opener")
                continue
            # Lead replied once but is now silent again → max 2 follow-ups
            silent_followups_count = 0
            if thread_state.last_inbound_at and thread_state.last_outbound_at:
                last_in = thread_state.last_inbound_at
                last_out = thread_state.last_outbound_at
                if last_in.tzinfo is None:
                    last_in = last_in.replace(tzinfo=timezone.utc)
                if last_out.tzinfo is None:
                    last_out = last_out.replace(tzinfo=timezone.utc)
                if last_out > last_in:
                    # We sent something after their last reply — count silent follow-ups
                    silent_followups_count = self._count_sent_silent_followups_since(
                        lead_id=lead.id or 0,
                        last_inbound_at=last_in,
                    )
                    if silent_followups_count >= 2:
                        skipped += 1
                        reasons.append(f"{lead.close_lead_id}: max_silent_followups")
                        continue

            # Check if sender account is enabled in settings
            sender = self._sender_for_lead(lead, thread_state)
            if enabled_accounts and sender not in enabled_accounts:
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: account_disabled_{sender}")
                continue
            inactive_reason = self._sender_inactive_reason(sender, active_sender_emails)
            if inactive_reason:
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: {inactive_reason}")
                continue

            # Check per-account daily limit (dynamic, reply-rate based)
            if len(sent_per_account.get(sender, set())) >= _get_limit(sender):
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: account_limit_{sender}")
                continue
            if queued >= self.settings.max_outbound_per_run:
                break

            close_snapshot = lead.raw_snapshot or {}
            close_activities = await self.close_client.get_recent_activities(lead.close_lead_id, limit=20)

            # For fresh openers (touchpoints_count == 0), strip old conversation context
            # so the bot doesn't reference previous exchanges
            # Give opener the Close context (for time references) but strip recent messages
            is_fresh_opener = thread_state.touchpoints_count == 0
            if is_fresh_opener and self._lead_already_has_any_outbound_opener(lead.id):
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: opener_already_exists")
                continue
            context = build_message_context(
                lead=lead,
                thread_state=thread_state,
                close_snapshot=close_snapshot,
                close_activities=close_activities,
                recent_messages=[] if is_fresh_opener else self._recent_texts(lead.id),
                sender_email=self._sender_for_lead(lead, thread_state),
                has_upcoming_meeting=self._has_upcoming_meeting(close_snapshot) if not is_fresh_opener else False,
            )

            gate = await self._pre_send_gate_live(lead=lead, context=context)
            if not gate.allow_send:
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: {gate.reason}")
                await self._note(lead.close_lead_id, f"[PY_SETTER_BLOCKED] {gate.reason}")
                continue

            if silent_followups_count >= 1:
                nudge_text = self._silent_followup_nudge_text(
                    lead=lead,
                    silent_followups_count=silent_followups_count,
                )
                sender = self._sender_for_lead(lead, thread_state)
                now_utc = datetime.now(timezone.utc)
                self.session.add(
                    ScheduledMessage(
                        lead_id=lead.id or 0,
                        intent=MessageIntent.FOLLOW_UP,
                        stage="silent_followup_nudge",
                        sender_identity=sender,
                        message_text=nudge_text,
                        message_parts=[nudge_text],
                        due_at=now_utc.replace(tzinfo=None),
                        meta={
                            "source": "setter_bot",
                            "delay_mode": "silent_followup_nudge",
                            "delay_minutes": 0,
                            "manager_route": "follow_up",
                            "silent_followup_nudge": True,
                            "silent_followups": silent_followups_count,
                            "sequence_stage": "silent_followup_nudge",
                        },
                    )
                )
                thread_state.pending_followup_step = "silent_followup_nudge"
                thread_state.updated_at = now_utc
                sent_per_account[sender].add(lead.id)
                queued += 1
                continue

            try:
                manager = await self.agentic.manager(context)
                specialist = await self.agentic.specialist(manager.route, context, manager)
                review = await self.agentic.reviewer(context, manager, specialist)
                reviewed = review_message_text(context, specialist, review)
            except Exception as llm_exc:
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: llm_error:{str(llm_exc)[:80]}")
                continue

            if is_fresh_opener and self._lead_already_has_any_outbound_opener(lead.id):
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: opener_already_exists_post_generation")
                continue

            delay = compute_delay(context, self.settings, booking=False)
            sender = self._sender_for_lead(lead, thread_state)
            self.session.add(
                ScheduledMessage(
                    lead_id=lead.id or 0,
                    intent=specialist.intent,
                    stage=specialist.stage,
                    sender_identity=sender,
                    message_text=reviewed.final_text,
                    message_parts=normalize_message_parts(reviewed.final_text, reviewed.final_parts),
                    due_at=delay.due_at.astimezone(timezone.utc).replace(tzinfo=None),
                    meta={
                        "source": "setter_bot",
                        "delay_mode": delay.mode,
                        "delay_minutes": delay.minutes,
                        "manager_route": manager.route,
                        "resource_key": specialist.used_resource_key or manager.resource_key,
                        "sequence_stage": self._next_sequence_stage(thread_state),
                    },
                )
            )
            thread_state.pending_followup_step = specialist.stage
            thread_state.updated_at = datetime.now(timezone.utc)
            sent_per_account[sender].add(lead.id)
            queued += 1

        # --- Auto-reply nudge: follow up after 5 days with no real reply ---
        _nudge_templates_name = ["{first_name}?", "Hey {first_name}, kurze Erinnerung!"]
        _nudge_templates_generic = [
            "Freue mich auf deine Rückmeldung!",
            "Kurze Erinnerung - bist du noch interessiert?",
            "Melde dich gerne, wenn du Zeit hast!",
        ]
        all_leads_for_nudge = self.session.exec(
            select(Lead).where(Lead.in_scope.is_(True))
        ).all()
        for lead in all_leads_for_nudge:
            ts = self._get_or_create_thread_state(lead)
            auto_at = self._auto_reply_reference_time(lead_id=lead.id or 0, thread_state=ts)
            if not auto_at:
                continue
            if ts.extra_state.get("auto_reply_nudge_sent"):
                continue
            if ts.stopped or ts.handed_off or ts.booked:
                continue
            if (datetime.now(timezone.utc) - auto_at) < timedelta(days=5):
                continue
            # Check no real inbound since the auto-reply
            recent_inbounds = self.session.exec(
                select(ConversationMessage)
                .where(ConversationMessage.lead_id == lead.id)
                .where(ConversationMessage.direction == "inbound")
                .where(ConversationMessage.created_at >= auto_at.replace(tzinfo=None))
                .order_by(ConversationMessage.created_at.desc())
                .limit(8)
            ).all()
            last_real_inbound = next(
                (
                    inbound
                    for inbound in recent_inbounds
                    if not self._is_auto_responder(inbound.text or "")
                ),
                None,
            )
            if last_real_inbound:
                # Real reply came in -- clear the auto-reply flag
                es = {**ts.extra_state}
                es.pop("auto_reply_detected_at", None)
                ts.extra_state = es
                continue
            # Pick a nudge deterministically based on lead id
            first_name = self._lead_first_name_for_salutation(lead)
            if first_name:
                tpl = _nudge_templates_name[(lead.id or 0) % len(_nudge_templates_name)]
                nudge_text = tpl.format(first_name=first_name)
            else:
                nudge_text = _nudge_templates_generic[(lead.id or 0) % len(_nudge_templates_generic)]
            sender = self._sender_for_lead(lead, ts)
            inactive_reason = self._sender_inactive_reason(sender, active_sender_emails)
            if inactive_reason:
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: {inactive_reason}")
                continue
            if len(sent_per_account.get(sender, set())) >= _get_limit(sender):
                skipped += 1
                reasons.append(f"{lead.close_lead_id}: account_limit_{sender}")
                continue
            from ..models import MessageIntent as _MI
            self.session.add(
                ScheduledMessage(
                    lead_id=lead.id or 0,
                    intent=_MI.FOLLOW_UP,
                    stage="auto_reply_nudge",
                    sender_identity=sender,
                    message_text=nudge_text,
                    message_parts=[nudge_text],
                    due_at=datetime.now(timezone.utc).replace(tzinfo=None),
                    meta={"source": "setter_bot", "auto_reply_nudge": True},
                )
            )
            es = {**ts.extra_state}
            es.pop("auto_reply_detected_at", None)
            es["auto_reply_nudge_sent"] = True
            ts.extra_state = es
            ts.updated_at = datetime.now(timezone.utc)
            sent_per_account[sender].add(lead.id)
            queued += 1
            reasons.append(f"{lead.close_lead_id}: auto_reply_nudge")

        return OutboundRunResult(
            scanned_leads=scanned,
            queued_messages=queued,
            skipped_leads=skipped,
            reasons=reasons,
        )

    async def process_timelines_incoming(self, payload: TimelineIncomingPayload) -> dict[str, Any]:
        print(
            f"WEBHOOK: phone={payload.phone}, text='{(payload.text or '')[:50]}', "
            f"from_me={payload.from_me}, uid={payload.message_uid}",
            flush=True,
        )
        # Ignore empty/status webhooks (read receipts, typing indicators, etc.)
        if not payload.phone:
            return {"status": "ignored_no_phone"}
        if not payload.text or not payload.text.strip():
            return {"status": "ignored_empty_text"}
        if payload.from_me:
            # Track outbound messages (manual sends via Timelines UI)
            raw = payload.payload or {}
            chat_data = raw.get("chat") or {}
            sender_email = chat_data.get("responsible_email") or chat_data.get("teammate_email") or ""
            sender_name = chat_data.get("responsible_name") or chat_data.get("teammate_name") or ""
            teammate = chat_data.get("teammate") or {}
            if not sender_email and isinstance(teammate, dict):
                sender_email = teammate.get("email") or ""
            print(f"MANUAL_OUTBOUND: phone={payload.phone}, sender_email={sender_email}, sender_name={sender_name}", flush=True)
            matched = self._find_leads_by_phone(payload.phone or "")
            if matched:
                lead = matched[0]
                thread = self._get_or_create_thread_state(lead)
                recent_dashboard_send = self._find_recent_dashboard_send_parent(
                    lead_id=lead.id or 0,
                    text=payload.text or "",
                    sender_email=sender_email or "",
                )
                existing_log = self._find_recent_manual_send_log(
                    lead_id=lead.id or 0,
                    text=payload.text or "",
                    sender_email=sender_email or "",
                )
                if existing_log:
                    existing_log.external_message_id = payload.message_uid
                    existing_log.sender_identity = sender_email or existing_log.sender_identity
                    existing_log.meta = {
                        **(existing_log.meta or {}),
                        "chat_id": payload.chat_id,
                        "source": "manual_timelines",
                        "sender_email": sender_email,
                        "sender_name": sender_name,
                    }
                    self.session.add(existing_log)
                elif isinstance(recent_dashboard_send, ConversationMessage):
                    recent_dashboard_send.external_message_id = payload.message_uid
                    recent_dashboard_send.sender_identity = sender_email or recent_dashboard_send.sender_identity
                    recent_dashboard_send.meta = {
                        **(recent_dashboard_send.meta or {}),
                        "chat_id": payload.chat_id,
                        "source": (recent_dashboard_send.meta or {}).get("source") or "setter_bot",
                        "timelines_echo": True,
                        "sender_email": sender_email,
                        "sender_name": sender_name,
                    }
                    self.session.add(recent_dashboard_send)
                else:
                    source = "setter_bot_timelines_echo" if recent_dashboard_send else "manual_timelines"
                    self.session.add(ConversationMessage(
                        lead_id=lead.id or 0,
                        external_message_id=payload.message_uid,
                        direction=MessageDirection.OUTBOUND,
                        text=payload.text or "",
                        normalized_text=(payload.text or "").strip().lower()[:100],
                        message_parts=[payload.text or ""],
                        sender_identity=sender_email or None,
                        meta={
                            "chat_id": payload.chat_id,
                            "source": source,
                            "timelines_echo": bool(recent_dashboard_send),
                            "sender_email": sender_email,
                            "sender_name": sender_name,
                        },
                    ))
                thread.last_outbound_at = datetime.now(timezone.utc)
                if not existing_log and not recent_dashboard_send:
                    thread.touchpoints_count += 1
                if not recent_dashboard_send:
                    self._apply_manual_handoff(
                        thread,
                        sender_email=sender_email,
                        sender_name=sender_name,
                    )
                commit_with_retry(self.session)
            return {
                "status": "tracked_outbound",
                "sender": sender_email,
                "handed_off": bool(matched) and not bool(recent_dashboard_send),
            }
        if self._is_auto_responder(payload.text or ""):
            print(f"AUTO-RESPONDER detected: {(payload.text or '')[:60]}", flush=True)
            # Store timestamp so run_outbound can nudge after 5 days
            matched_for_auto = self._find_leads_by_phone(payload.phone or "")
            if matched_for_auto:
                _auto_lead = matched_for_auto[0]
                _auto_thread = self._get_or_create_thread_state(_auto_lead)
                if not _auto_thread.extra_state.get("auto_reply_nudge_sent"):
                    _auto_thread.extra_state = {
                        **_auto_thread.extra_state,
                        "auto_reply_detected_at": datetime.now(timezone.utc).isoformat(),
                    }
                    commit_with_retry(self.session)
            return {"status": "ignored_auto_responder"}

        dedupe_key = self._incoming_dedupe_key(payload)
        try:
            existing = self.session.exec(
                select(ExternalEvent).where(ExternalEvent.dedupe_key == dedupe_key)
            ).first()
        except Exception:
            existing = None
        if existing:
            return {"status": "duplicate"}

        text = payload.text or ""
        is_privacy_request = self._is_privacy_request(text)
        matched_leads = self._find_leads_by_phone(payload.phone or "")
        if len(matched_leads) > 1:
            self.session.add(
                ExternalEvent(
                    source="timelines",
                    event_type="inbound_ambiguous_phone",
                    dedupe_key=dedupe_key,
                    payload={
                        **payload.model_dump(),
                        "matched_close_lead_ids": [lead.close_lead_id for lead in matched_leads],
                    },
                )
            )
            if is_privacy_request:
                await self._notify_sales_channel_privacy_request(
                    lead=None,
                    thread_state=None,
                    incoming_text=text,
                    phone=payload.phone,
                    dedupe_key=dedupe_key,
                )
                commit_with_retry(self.session)
                return {"status": "privacy_request_notified"}
            return {"status": "ignored_ambiguous_phone"}

        lead = matched_leads[0] if matched_leads else None
        if not lead or not lead.in_scope:
            self.session.add(
                ExternalEvent(
                    source="timelines",
                    event_type="inbound_ignored",
                    dedupe_key=dedupe_key,
                    payload=payload.model_dump(),
                )
            )
            if is_privacy_request:
                await self._notify_sales_channel_privacy_request(
                    lead=lead,
                    thread_state=None,
                    incoming_text=text,
                    phone=payload.phone,
                    dedupe_key=dedupe_key,
                )
                commit_with_retry(self.session)
                return {"status": "privacy_request_notified"}
            return {"status": "ignored_out_of_scope"}

        thread_state = self._get_or_create_thread_state(lead)
        is_stop = self._is_stop(text)

        self.session.add(
            ConversationMessage(
                lead_id=lead.id or 0,
                external_message_id=payload.message_uid,
                direction=MessageDirection.INBOUND,
                text=text,
                normalized_text=text.strip().lower(),
                message_parts=[text],
                meta={"chat_id": payload.chat_id, "raw_payload": payload.payload},
            )
        )
        self.session.add(
            ExternalEvent(
                source="timelines",
                event_type="inbound_message",
                dedupe_key=dedupe_key,
                lead_id=lead.id,
                payload=payload.model_dump(),
            )
        )
        thread_state.last_inbound_at = datetime.now(timezone.utc)
        # Clear "done" flag on inbound - lead replied, move back to active chats
        if thread_state.extra_state.get("done"):
            _es = {**thread_state.extra_state}
            _es.pop("done", None)
            thread_state.extra_state = _es
        # Clear auto-reply flag on real inbound (lead actually replied)
        if thread_state.extra_state.get("auto_reply_detected_at"):
            _es = {**thread_state.extra_state}
            _es.pop("auto_reply_detected_at", None)
            thread_state.extra_state = _es
        # Cache Timelines metadata from webhook payload
        raw = payload.payload or {}
        tl_chat = raw.get("chat") or {}
        tl_wa_account = raw.get("whatsapp_account") or {}
        if tl_chat.get("chat_id") or payload.chat_id:
            thread_state.extra_state = {
                **thread_state.extra_state,
                "chat_id": str(tl_chat.get("chat_id") or payload.chat_id),
                "wa_account_name": tl_wa_account.get("full_name") or tl_chat.get("responsible_name") or thread_state.extra_state.get("wa_account_name"),
            }
        if is_privacy_request:
            thread_state.handed_off = True
            thread_state.last_stage = "privacy_request"
            thread_state.extra_state = {
                **thread_state.extra_state,
                "privacy_request_open": True,
                "privacy_request_at": datetime.now(timezone.utc).isoformat(),
                "manual_handoff_at": datetime.now(timezone.utc).isoformat(),
                "manual_handoff_name": "DSGVO / Datenschutz",
                "manual_handoff_reason": "privacy_request",
            }
            await self._notify_sales_channel_privacy_request(
                lead=lead,
                thread_state=thread_state,
                incoming_text=text,
                phone=payload.phone,
                dedupe_key=dedupe_key,
            )
            commit_with_retry(self.session)
            return {"status": "privacy_request_notified"}
        # Commit immediately and return 200 -- LLM processing happens in background
        commit_with_retry(self.session)

        if is_stop:
            thread_state.stopped = True
            thread_state.last_stage = "stop"
            thread_state.handed_off = False
            commit_with_retry(self.session)
            await self._note(lead.close_lead_id, "[PY_SETTER_STOP]")
            return {"status": "stopped"}

        if thread_state.handed_off:
            return {"status": "handoff_active"}
        if thread_state.booked or thread_state.stopped:
            return {"status": "terminal_state"}

        job = self._queue_or_refresh_inbound_reply_job(
            lead_id=lead.id or 0,
            chat_id=payload.chat_id,
            dedupe_key=dedupe_key,
        )
        commit_with_retry(self.session)
        _processing_status[lead.id or 0] = {"status": "waiting", "detail": "Warte auf weitere Nachrichten (3s)..."}
        return {"status": "queued", "job_id": job.id}

    def _apply_manual_handoff(
        self,
        thread_state: ThreadState,
        *,
        sender_email: str,
        sender_name: str,
    ) -> None:
        thread_state.handed_off = True
        thread_state.updated_at = datetime.now(timezone.utc)
        thread_state.extra_state = {
            **thread_state.extra_state,
            "manual_handoff_at": datetime.now(timezone.utc).isoformat(),
            "manual_handoff_email": sender_email or "",
            "manual_handoff_name": sender_name or sender_email or "",
        }

    def _queue_or_refresh_inbound_reply_job(
        self,
        *,
        lead_id: int,
        chat_id: str | None,
        dedupe_key: str,
    ) -> InboundReplyJob:
        now_utc = datetime.now(timezone.utc)
        now_naive = now_utc.replace(tzinfo=None)
        active_statuses = [
            InboundReplyJobStatus.PENDING,
            InboundReplyJobStatus.PROCESSING,
        ]
        existing = self.session.exec(
            select(InboundReplyJob)
            .where(InboundReplyJob.lead_id == lead_id)
            .where(InboundReplyJob.status.in_(active_statuses))
            .order_by(InboundReplyJob.created_at.desc())
            .limit(1)
        ).first()
        if existing:
            existing.chat_id = chat_id or existing.chat_id
            existing.latest_event_dedupe_key = dedupe_key
            existing.available_after = now_naive + timedelta(seconds=3)
            existing.updated_at = now_utc
            existing.error = None
            existing.meta = {
                **(existing.meta or {}),
                "coalesced_count": int((existing.meta or {}).get("coalesced_count", 0)) + 1,
            }
            self.session.add(existing)
            return existing

        job = InboundReplyJob(
            lead_id=lead_id,
            chat_id=chat_id,
            latest_event_dedupe_key=dedupe_key,
            available_after=now_naive + timedelta(seconds=3),
            status=InboundReplyJobStatus.PENDING,
            meta={"coalesced_count": 0},
        )
        self.session.add(job)
        self.session.flush()
        return job

    def _requeue_stale_inbound_jobs(self) -> None:
        now_utc = datetime.now(timezone.utc)
        now_naive = now_utc.replace(tzinfo=None)
        stale_cutoff = now_naive - timedelta(minutes=5)
        stale_jobs = self.session.exec(
            select(InboundReplyJob)
            .where(InboundReplyJob.status == InboundReplyJobStatus.PROCESSING)
            .where(InboundReplyJob.locked_at.is_not(None))
            .where(InboundReplyJob.locked_at < stale_cutoff)
        ).all()
        for job in stale_jobs:
            job.status = InboundReplyJobStatus.PENDING
            job.locked_at = None
            job.available_after = now_naive + timedelta(seconds=1)
            job.updated_at = now_utc
            job.error = "stale_processing_requeued"
            self.session.add(job)

    def _recover_cancelled_inbound_jobs_after_live_gate_fix(self, *, limit: int = 10) -> int:
        """Retry once when a real inbound was cancelled by the old sales-process gate."""
        now_utc = datetime.now(timezone.utc)
        now_naive = now_utc.replace(tzinfo=None)
        active_jobs = self.session.exec(
            select(InboundReplyJob.lead_id).where(
                InboundReplyJob.status.in_(
                    [
                        InboundReplyJobStatus.PENDING,
                        InboundReplyJobStatus.PROCESSING,
                    ]
                )
            )
        ).all()
        active_lead_ids = {int(lead_id) for lead_id in active_jobs}
        cutoff = now_naive - timedelta(days=14)
        candidates = self.session.exec(
            select(InboundReplyJob)
            .where(InboundReplyJob.status == InboundReplyJobStatus.CANCELLED)
            .where(InboundReplyJob.error == "live_gate:active_sales_process")
            .where(InboundReplyJob.completed_at >= cutoff)
            .order_by(InboundReplyJob.completed_at.desc())
            .limit(limit * 3)
        ).all()
        recovered = 0
        for job in candidates:
            if recovered >= limit:
                break
            if job.lead_id in active_lead_ids:
                continue
            meta = dict(job.meta or {})
            if meta.get("recovered_after_live_gate_fix"):
                continue
            lead = self.session.get(Lead, job.lead_id)
            if not lead:
                continue
            thread_state = self.session.exec(
                select(ThreadState).where(ThreadState.lead_id == job.lead_id)
            ).first()
            if not thread_state or thread_state.stopped or thread_state.handed_off or thread_state.booked:
                continue
            last_inbound = thread_state.last_inbound_at
            last_outbound = thread_state.last_outbound_at
            if not last_inbound:
                continue
            if last_outbound and self._as_utc_aware(last_outbound) >= self._as_utc_aware(last_inbound):
                continue
            job.status = InboundReplyJobStatus.PENDING
            job.available_after = now_naive + timedelta(seconds=1)
            job.locked_at = None
            job.completed_at = None
            job.error = None
            job.updated_at = now_utc
            job.meta = {
                **meta,
                "recovered_after_live_gate_fix": True,
                "recovered_after_live_gate_fix_at": now_utc.isoformat(),
                "previous_error": "live_gate:active_sales_process",
            }
            self.session.add(job)
            active_lead_ids.add(job.lead_id)
            recovered += 1
        if recovered:
            self.session.flush()
        return recovered

    async def process_due_inbound_jobs(self, *, max_jobs: int = 3) -> int:
        system_paused, _ = is_system_paused_persisted(self.session)
        if system_paused:
            return 0

        self._requeue_stale_inbound_jobs()
        self._recover_cancelled_inbound_jobs_after_live_gate_fix()
        now_utc = datetime.now(timezone.utc)
        now_naive = now_utc.replace(tzinfo=None)
        jobs = self.session.exec(
            select(InboundReplyJob)
            .where(InboundReplyJob.status == InboundReplyJobStatus.PENDING)
            .where(InboundReplyJob.available_after <= now_naive)
            .order_by(InboundReplyJob.available_after.asc())
            .limit(max_jobs)
        ).all()

        claimed_job_ids: list[int] = []
        for job in jobs:
            active_processing = self.session.exec(
                select(InboundReplyJob)
                .where(InboundReplyJob.lead_id == job.lead_id)
                .where(InboundReplyJob.status == InboundReplyJobStatus.PROCESSING)
            ).first()
            if active_processing and active_processing.id != job.id:
                continue
            job.status = InboundReplyJobStatus.PROCESSING
            job.locked_at = now_naive
            job.attempts += 1
            job.updated_at = now_utc
            self.session.add(job)
            claimed_job_ids.append(job.id or 0)
            _processing_status[job.lead_id] = {"status": "thinking", "detail": "Generiert Antwort..."}

        if not claimed_job_ids:
            commit_with_retry(self.session)
            return 0

        commit_with_retry(self.session)
        processed = 0
        for job_id in claimed_job_ids:
            await self._process_inbound_reply_job(job_id)
            processed += 1
        return processed

    async def _process_inbound_reply_job(self, job_id: int) -> None:
        """Generate and queue a response for a persisted inbound reply job."""
        job = self.session.get(InboundReplyJob, job_id)
        if not job or job.status != InboundReplyJobStatus.PROCESSING:
            return

        lead_id = job.lead_id
        locked_at = job.locked_at or datetime.now(timezone.utc).replace(tzinfo=None)
        if locked_at.tzinfo is None:
            locked_at_aware = locked_at.replace(tzinfo=timezone.utc)
        else:
            locked_at_aware = locked_at

        try:
            lead = self.session.get(Lead, lead_id)
            if not lead:
                _processing_status[lead_id] = {"status": "error", "detail": "Lead nicht gefunden"}
                if job:
                    job.status = InboundReplyJobStatus.CANCELLED
                    job.error = "Lead nicht gefunden"
                    job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    job.locked_at = None
                    job.updated_at = datetime.now(timezone.utc)
                    self.session.add(job)
                    commit_with_retry(self.session)
                return

            close_lead_id = lead.close_lead_id
            thread_state = self._get_or_create_thread_state(lead)
            if thread_state.stopped or thread_state.handed_off or thread_state.booked:
                _processing_status[lead_id] = {"status": "skipped", "detail": f"Terminal: stopped={thread_state.stopped} booked={thread_state.booked} handed_off={thread_state.handed_off}"}
                job.status = InboundReplyJobStatus.CANCELLED
                job.error = "terminal_state"
                job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                job.locked_at = None
                job.updated_at = datetime.now(timezone.utc)
                self.session.add(job)
                commit_with_retry(self.session)
                return
            chat_pause = self._parse_extra_state_datetime(thread_state.extra_state.get("chat_paused_until"))
            if chat_pause and chat_pause > datetime.now(timezone.utc):
                _processing_status[lead_id] = {"status": "skipped", "detail": "Chat pausiert"}
                job.status = InboundReplyJobStatus.CANCELLED
                job.error = "chat_paused"
                job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                job.locked_at = None
                job.updated_at = datetime.now(timezone.utc)
                self.session.add(job)
                commit_with_retry(self.session)
                return

            close_snapshot = lead.raw_snapshot or {}
            try:
                close_activities = await self.close_client.get_recent_activities(close_lead_id, limit=20)
            except Exception:
                close_activities = []

            recent = [
                message.text
                for message in self.session.exec(
                    select(ConversationMessage)
                    .where(ConversationMessage.lead_id == lead_id)
                    .order_by(ConversationMessage.created_at.desc())
                    .limit(8)
                ).all()
            ][::-1]

            context = build_message_context(
                lead=lead,
                thread_state=thread_state,
                close_snapshot=close_snapshot,
                close_activities=close_activities,
                recent_messages=recent,
                sender_email=self._sender_for_lead(lead, thread_state),
                has_upcoming_meeting=self._has_upcoming_meeting(close_snapshot),
            )

            gate = await self._pre_send_gate_live(lead=lead, context=context)
            if not gate.allow_send:
                self._cancel_active_scheduled_messages_for_lead(
                    lead.id,
                    reason=f"inbound_blocked:{gate.reason}",
                )
                _processing_status[lead_id] = {"status": "blocked", "detail": f"Blockiert: {gate.reason}"}
                job.status = InboundReplyJobStatus.CANCELLED
                job.error = f"live_gate:{gate.reason}"
                job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
                job.locked_at = None
                job.updated_at = datetime.now(timezone.utc)
                self.session.add(job)
                commit_with_retry(self.session)
                return

            try:
                manager = await self.agentic.manager(context)
                specialist = await self.agentic.specialist(manager.route, context, manager)
                review = await self.agentic.reviewer(context, manager, specialist)
                reviewed = review_message_text(context, specialist, review)
            except Exception as llm_exc:
                _processing_status[lead_id] = {"status": "error", "detail": f"LLM Error: {str(llm_exc)[:100]}"}
                try:
                    await self._note(close_lead_id, f"[PY_SETTER_LLM_ERROR] {str(llm_exc)[:100]}")
                except Exception:
                    pass
                job.status = InboundReplyJobStatus.FAILED
                job.error = f"llm_error:{str(llm_exc)[:150]}"
                job.locked_at = None
                job.updated_at = datetime.now(timezone.utc)
                self.session.add(job)
                commit_with_retry(self.session)
                return

            snooze_until = getattr(specialist, "snooze_until", None)
            snooze_reason = getattr(specialist, "snooze_reason", None)
            if snooze_until:
                try:
                    pause_dt = datetime.fromisoformat(snooze_until).replace(hour=7, minute=0, second=0)
                    thread_state.extra_state = {
                        **thread_state.extra_state,
                        "chat_paused_until": pause_dt.isoformat(),
                        "snooze_reason": snooze_reason or "",
                    }
                    thread_state.touchpoints_count = 1
                    print(f"SNOOZE: {close_lead_id} until {snooze_until} reason={snooze_reason}", flush=True)
                    try:
                        await self._note(close_lead_id, f"[PY_SETTER_SNOOZE] until {snooze_until} reason={snooze_reason}")
                    except Exception:
                        pass
                except (ValueError, TypeError) as exc:
                    print(f"SNOOZE_PARSE_ERROR: {close_lead_id} value={snooze_until!r} err={exc}", flush=True)

            text = context.recent_messages[-1] if context.recent_messages else ""
            last_inbound = text.lower()
            lead_wants_booking = has_explicit_booking_signal(last_inbound)
            already_in_booking = thread_state.extra_state.get("booking", {}).get("step") in (
                "await_slot_preference",
                "await_slot_pick",
                "await_email",
            )
            slot_selection_keywords = ("montag", "dienstag", "mittwoch", "donnerstag", "freitag", "uhr", "der erste", "der zweite", "der dritte", "nummer 1", "nummer 2", "nummer 3")
            last_outbound = (context.recent_outbound_texts[-1] if context.recent_outbound_texts else "").lower()
            lead_picked_slot = any(keyword in last_inbound for keyword in slot_selection_keywords) and any(keyword in last_outbound for keyword in ("slot", "termin", "uhr", "frei", "passen"))
            lead_proposed_concrete_slot = self._looks_like_direct_slot_selection(last_inbound)
            should_enter_booking_flow = already_in_booking or lead_wants_booking or lead_picked_slot or lead_proposed_concrete_slot
            should_notify_sales_channel = lead_wants_booking or lead_picked_slot or lead_proposed_concrete_slot

            if should_notify_sales_channel:
                await self._notify_sales_channel_booking_proposal(
                    lead=lead,
                    thread_state=thread_state,
                    incoming_text=text,
                    job=job,
                    context=context,
                )

            if should_enter_booking_flow:
                booking_state = thread_state.extra_state.get("booking", {})
                booking_step = booking_state.get("step", "offer_slots")
                preferred_sender = booking_state.get("booking_sender") or self._sender_for_lead(lead, thread_state)
                sender, event_type_uri = self._resolve_booking_target(
                    preferred_sender,
                    booking_state.get("event_type_uri"),
                )

                if lead_picked_slot and specialist.selected_slot_start_time and booking_step in ("offer_slots", "await_slot_pick"):
                    booking_step = "await_slot_pick"

                if booking_step in ("offer_slots", "await_slot_preference"):
                    selected_time, _matched_slots = await self._resolve_selected_time_from_request(
                        incoming_text=text,
                        booking_state=booking_state,
                        event_type_uri=event_type_uri,
                    )
                    if selected_time:
                        booking_review = await self._handle_selected_booking_slot(
                            lead=lead,
                            thread_state=thread_state,
                            close_lead_id=close_lead_id,
                            sender=sender,
                            event_type_uri=event_type_uri,
                            selected_time=selected_time,
                            booking_email=specialist.booking_email or lead.primary_email,
                        )
                        if booking_review:
                            reviewed = booking_review
                    if not selected_time:
                        booking_review, next_booking_state = await self._prepare_booking_offer_review(
                            incoming_text=text,
                            booking_state=booking_state,
                            sender_email=sender,
                            event_type_uri=event_type_uri,
                        )
                        if booking_review:
                            reviewed = booking_review
                        if next_booking_state:
                            thread_state.extra_state = {
                                **thread_state.extra_state,
                                "booking": next_booking_state,
                            }
                            booking_state = next_booking_state
                            booking_step = next_booking_state.get("step", booking_step)
                            sender = next_booking_state.get("booking_sender", sender)
                            event_type_uri = next_booking_state.get("event_type_uri", event_type_uri)

                elif booking_step == "await_slot_pick":
                    offered = booking_state.get("offered_slots", [])
                    matched_slot = self._match_slot_from_text(text, offered)
                    selected_time = matched_slot.get("start_time") if matched_slot else specialist.selected_slot_start_time

                    if selected_time:
                        booking_review = await self._handle_selected_booking_slot(
                            lead=lead,
                            thread_state=thread_state,
                            close_lead_id=close_lead_id,
                            sender=sender,
                            event_type_uri=event_type_uri,
                            selected_time=selected_time,
                            booking_email=specialist.booking_email or lead.primary_email,
                        )
                        if booking_review:
                            reviewed = booking_review

                elif booking_step == "await_email":
                    selected_slot = booking_state.get("selected_slot")
                    crm_email = booking_state.get("crm_email")
                    new_email = specialist.booking_email or self._extract_email_from_text(text)
                    confirm_words = ("ja", "passt", "genau", "ok", "klar", "jep", "jap", "jo", "joa", "stimmt", "richtig", "korrekt")
                    confirmed_crm = crm_email and any(word in (text or "").lower().split() for word in confirm_words)
                    email = new_email if (new_email and "@" in new_email) else (crm_email if confirmed_crm else None)

                    if email and "@" in email and selected_slot:
                        booking_review = await self._handle_selected_booking_slot(
                            lead=lead,
                            thread_state=thread_state,
                            close_lead_id=close_lead_id,
                            sender=sender,
                            event_type_uri=event_type_uri,
                            selected_time=selected_slot,
                            booking_email=email,
                        )
                        if booking_review:
                            reviewed = booking_review

                if reviewed and reviewed.final_text and not thread_state.booked:
                    fake_booking_phrases = ("einladung kommt", "einladung geht", "ist gebucht", "trage das ein", "slot halte ich fest")
                    if any(phrase in reviewed.final_text.lower() for phrase in fake_booking_phrases):
                        neutral_fallback = fallback_message(context)
                        print(f"BOOKING_SAFETY_NET: Replaced fake booking text with neutral fallback for {close_lead_id}", flush=True)
                        reviewed = ReviewDecision(
                            approve=True,
                            final_text=neutral_fallback,
                            final_parts=[neutral_fallback],
                            issues=[],
                        )

            self._remember_booking_confirmation_state(
                thread_state=thread_state,
                lead=lead,
                draft=specialist,
                reviewed=reviewed,
            )

            self.session.refresh(job)
            latest_job = self.session.get(InboundReplyJob, job_id)
            if latest_job and latest_job.status == InboundReplyJobStatus.PROCESSING:
                latest_updated_at = latest_job.updated_at
                if latest_updated_at and latest_updated_at.tzinfo is None:
                    latest_updated_at = latest_updated_at.replace(tzinfo=timezone.utc)
                if latest_updated_at and latest_updated_at > locked_at_aware:
                    latest_job.status = InboundReplyJobStatus.PENDING
                    latest_job.locked_at = None
                    latest_job.available_after = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=3)
                    latest_job.updated_at = datetime.now(timezone.utc)
                    latest_job.error = None
                    self.session.add(latest_job)
                    commit_with_retry(self.session)
                    _processing_status[lead_id] = {"status": "waiting", "detail": "Neue Nachricht erkannt, starte neu..."}
                    return

            sender = self._sender_for_lead(lead, thread_state)
            if self._should_suppress_post_booking_confirmation_follow_up(
                context=context,
                thread_state=thread_state,
            ):
                try:
                    await self._note(close_lead_id, "[PY_SETTER_BOOKING_CONFIRM_ACK_SUPPRESSED]")
                except Exception:
                    pass
                latest_job = self.session.get(InboundReplyJob, job_id)
                if latest_job and latest_job.status == InboundReplyJobStatus.PROCESSING:
                    latest_job.status = InboundReplyJobStatus.COMPLETED
                    latest_job.locked_at = None
                    latest_job.updated_at = datetime.now(timezone.utc)
                    self.session.add(latest_job)
                    commit_with_retry(self.session)
                _processing_status[lead_id] = {"status": "done", "detail": "Booking-Bestätigung erkannt, kein generischer Follow-up gesendet."}
                return
            delay = compute_delay(context, self.settings, booking=should_enter_booking_flow)
            booking_confirmation = self._has_booked_appointment_for_lead(lead.id or 0)
            self._cancel_active_scheduled_messages_for_lead(
                lead.id,
                reason="inbound_reply_replaced",
            )
            booking_state_after_review = thread_state.extra_state.get("booking", {}) if should_enter_booking_flow else {}
            offered_slots_after_review = (
                booking_state_after_review.get("offered_slots", [])
                if booking_state_after_review.get("step") == "await_slot_pick"
                else []
            )
            formatted_offered_slots = self._format_slots_for_chat(offered_slots_after_review) if offered_slots_after_review else ""
            if reviewed and reviewed.final_text and formatted_offered_slots and formatted_offered_slots in reviewed.final_text:
                await self._notify_sales_channel_booking_slots_offered(
                    lead=lead,
                    thread_state=thread_state,
                    sender=sender,
                    message_text=reviewed.final_text,
                    offered_slots=offered_slots_after_review,
                    scheduled_for=delay.due_at,
                )
            self.session.add(
                ScheduledMessage(
                    lead_id=lead.id or 0,
                    intent=specialist.intent,
                    stage=specialist.stage,
                    sender_identity=sender,
                    message_text=reviewed.final_text,
                    message_parts=normalize_message_parts(reviewed.final_text, reviewed.final_parts),
                    due_at=delay.due_at.astimezone(timezone.utc).replace(tzinfo=None),
                    meta={
                        "source": "setter_bot_inbound_reply",
                        "chat_id": job.chat_id,
                        "delay_mode": delay.mode,
                        "delay_minutes": delay.minutes,
                        "manager_route": manager.route,
                        "inbound_job_id": job.id,
                        "booking_confirmation": booking_confirmation,
                    },
                )
            )
            thread_state.pending_followup_step = specialist.stage
            thread_state.updated_at = datetime.now(timezone.utc)
            job.status = InboundReplyJobStatus.COMPLETED
            job.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            job.locked_at = None
            job.error = None
            job.updated_at = datetime.now(timezone.utc)
            self.session.add(job)
            commit_with_retry(self.session)
            _processing_status[lead_id] = {"status": "done", "detail": f"In Queue ({delay.mode}, {delay.minutes}min)"}
        except Exception as exc:
            self.session.rollback()
            failed_job = self.session.get(InboundReplyJob, job_id)
            if failed_job:
                failed_job.status = InboundReplyJobStatus.FAILED
                failed_job.error = str(exc)[:200]
                failed_job.locked_at = None
                failed_job.updated_at = datetime.now(timezone.utc)
                self.session.add(failed_job)
                commit_with_retry(self.session)
            _processing_status[lead_id] = {"status": "error", "detail": f"Fehler: {str(exc)[:100]}"}

    @staticmethod
    def _get_or_create_thread_state_with_session(session, lead: Lead) -> ThreadState:
        state = session.exec(select(ThreadState).where(ThreadState.lead_id == lead.id)).first()
        if not state:
            state = ThreadState(lead_id=lead.id or 0)
            session.add(state)
            session.flush()
        return state

    async def _process_inbound_legacy(self, *, lead, thread_state, close_snapshot, close_activities, text, payload):
        """Legacy inbound processing -- kept for reference but no longer called directly."""
        context = build_message_context(
            lead=lead,
            thread_state=thread_state,
            close_snapshot=close_snapshot,
            close_activities=close_activities,
            recent_messages=self._recent_texts(lead.id),
            sender_email=self._sender_for_lead(lead, thread_state),
            has_upcoming_meeting=self._has_upcoming_meeting(close_snapshot),
        )
        try:
            manager = await self.agentic.manager(context)
            specialist = await self.agentic.specialist(manager.route, context, manager)
            review = await self.agentic.reviewer(context, manager, specialist)
            reviewed = review_message_text(context, specialist, review)
        except Exception as llm_exc:
            await self._note(lead.close_lead_id, f"[PY_SETTER_LLM_ERROR] {str(llm_exc)[:100]}")
            return {"status": "llm_error", "detail": str(llm_exc)[:100]}

        # Check if we should enter booking flow
        last_inbound = (context.recent_messages[-1] if context.recent_messages else "").lower()
        lead_wants_booking = has_explicit_booking_signal(last_inbound)
        already_in_booking = thread_state.extra_state.get("booking", {}).get("step") in (
            "await_slot_preference",
            "await_slot_pick",
            "await_email",
        )
        # Also detect slot selection: if the lead mentions a day/time and we previously offered slots
        slot_selection_keywords = ("montag", "dienstag", "mittwoch", "donnerstag", "freitag", "uhr", "10:00", "11:00", "12:00", "13:00", "14:00", "15:00", "16:00", "17:00", "18:00", "der erste", "der zweite", "der dritte", "nummer 1", "nummer 2", "nummer 3")
        last_outbound = (context.recent_outbound_texts[-1] if context.recent_outbound_texts else "").lower()
        lead_picked_slot = any(kw in last_inbound for kw in slot_selection_keywords) and ("slot" in last_outbound or "termin" in last_outbound or "uhr" in last_outbound or "frei" in last_outbound)

        if manager.route == "booking" and (lead_wants_booking or already_in_booking or lead_picked_slot):
            booking_state = thread_state.extra_state.get("booking", {})
            booking_step = booking_state.get("step", "offer_slots")
            sender, event_type_uri = self._resolve_booking_target(
                booking_state.get("booking_sender") or self.settings.default_sender_email,
                booking_state.get("event_type_uri"),
            )

            # If lead already picked a slot (even if we didn't formally offer them), jump to email step
            if lead_picked_slot and specialist.selected_slot_start_time and booking_step in ("offer_slots", "await_slot_pick"):
                booking_step = "await_slot_pick"  # Force into slot-pick handling

            if booking_step in ("offer_slots", "await_slot_preference"):
                booking_review, next_booking_state = await self._prepare_booking_offer_review(
                    incoming_text=text,
                    booking_state=booking_state,
                    sender_email=sender,
                    event_type_uri=event_type_uri,
                )
                if booking_review:
                    reviewed = booking_review
                if next_booking_state:
                    thread_state.extra_state = {
                        **thread_state.extra_state,
                        "booking": next_booking_state,
                    }
                    booking_state = next_booking_state
                    booking_step = next_booking_state.get("step", booking_step)
                    sender = next_booking_state.get("booking_sender", sender)
                    event_type_uri = next_booking_state.get("event_type_uri", event_type_uri)

            elif booking_step == "await_slot_pick":
                # Lead responded -- match their choice against offered slots
                offered = booking_state.get("offered_slots", [])
                matched_slot = self._match_slot_from_text(text, offered)
                selected_time = matched_slot.get("start_time") if matched_slot else None
                if not selected_time:
                    selected_time, _matched_slots = await self._resolve_selected_time_from_request(
                        incoming_text=text,
                        booking_state=booking_state,
                        event_type_uri=event_type_uri,
                    )
                if (
                    not selected_time
                    and self._should_accept_specialist_selected_slot(
                        incoming_text=text,
                        selected_slot_start_time=specialist.selected_slot_start_time,
                    )
                ):
                    selected_time = specialist.selected_slot_start_time

                if selected_time:
                    booking_review = await self._handle_selected_booking_slot(
                        lead=lead,
                        thread_state=thread_state,
                        close_lead_id=lead.close_lead_id,
                        sender=sender,
                        event_type_uri=event_type_uri,
                        selected_time=selected_time,
                        booking_email=specialist.booking_email or lead.primary_email,
                    )
                    if booking_review:
                        reviewed = booking_review
                elif self._looks_like_vague_booking_window(text):
                    clarification = self._clarifying_booking_window_reply(text)
                    thread_state.extra_state = {
                        **thread_state.extra_state,
                        "booking": self._booking_state_payload(
                            step="await_slot_pick",
                            booking_sender=sender,
                            event_type_uri=event_type_uri,
                            preferred_time_window=booking_state.get("preferred_time_window"),
                            preferred_weekday=booking_state.get("preferred_weekday"),
                            preferred_weekday_label=booking_state.get("preferred_weekday_label"),
                        ),
                    }
                    reviewed = ReviewDecision(
                        approve=True,
                        final_text=clarification,
                        final_parts=[clarification],
                        issues=[],
                    )

            elif booking_step == "await_email":
                # Lead should have confirmed CRM email or sent a new one
                selected_slot = booking_state.get("selected_slot")
                crm_email = booking_state.get("crm_email")
                new_email = specialist.booking_email or self._extract_email_from_text(text)

                # Check if lead confirmed the CRM email ("ja", "passt", "genau", etc.)
                confirm_words = ("ja", "passt", "genau", "ok", "klar", "jep", "jap", "jo", "joa", "stimmt", "richtig", "👍", "korrekt")
                confirmed_crm = crm_email and any(w in (text or "").lower().split() for w in confirm_words)

                email = new_email if (new_email and "@" in new_email) else (crm_email if confirmed_crm else None)
                if email and "@" in email and selected_slot:
                    booking_review = await self._handle_selected_booking_slot(
                        lead=lead,
                        thread_state=thread_state,
                        close_lead_id=lead.close_lead_id,
                        sender=sender,
                        event_type_uri=event_type_uri,
                        selected_time=selected_slot,
                        booking_email=email,
                    )
                    if booking_review:
                        reviewed = booking_review

        self._remember_booking_confirmation_state(
            thread_state=thread_state,
            lead=lead,
            draft=specialist,
            reviewed=reviewed,
        )

        if self._should_suppress_post_booking_confirmation_follow_up(
            context=context,
            thread_state=thread_state,
        ):
            await self._note(lead.close_lead_id, "[PY_SETTER_BOOKING_CONFIRM_ACK_SUPPRESSED]")
            return {"status": "ok", "detail": "suppressed_after_booking_confirmation"}

        lead_wants_booking = manager.route == "booking"
        gate = await self._pre_send_gate_live(lead=lead, context=context)
        if not gate.allow_send:
            await self._note(lead.close_lead_id, f"[PY_SETTER_BLOCKED] {gate.reason}")
            return {"status": "blocked", "reason": gate.reason}

        delay = compute_delay(context, self.settings, booking=lead_wants_booking)
        booking_confirmation = self._has_booked_appointment_for_lead(lead.id or 0)
        self.session.add(
            ScheduledMessage(
                lead_id=lead.id or 0,
                intent=specialist.intent,
                stage=specialist.stage,
                sender_identity=self.settings.default_sender_email,
                message_text=reviewed.final_text,
                message_parts=normalize_message_parts(reviewed.final_text, reviewed.final_parts),
                due_at=delay.due_at.astimezone(timezone.utc).replace(tzinfo=None),
                meta={
                    "chat_id": payload.chat_id,
                    "delay_mode": delay.mode,
                    "delay_minutes": delay.minutes,
                    "manager_route": manager.route,
                    "sequence_stage": specialist.stage,
                    "booking_confirmation": booking_confirmation,
                },
            )
        )
        return {"status": "queued"}

    async def dispatch_due_messages(self) -> DispatchResult:
        system_paused, _ = is_system_paused_persisted(self.session)
        if system_paused:
            return DispatchResult(attempted=0, sent=0, blocked=0, failed=0)
        now = datetime.now(timezone.utc)
        # SQLite stores naive datetimes, so compare with naive UTC for reliable matching
        now_naive = now.replace(tzinfo=None)
        due = self.session.exec(
            select(ScheduledMessage)
            .where(ScheduledMessage.status == ScheduledMessageStatus.PENDING)
            .where(ScheduledMessage.due_at <= now_naive)
            .order_by(ScheduledMessage.due_at.asc())
        ).all()

        attempted = sent = blocked = failed = 0
        active_sender_emails = await self._active_whatsapp_sender_emails()
        for item in due:
            attempted += 1
            if not self._claim_scheduled_message_for_delivery(message_id=item.id or 0):
                continue
            item = self.session.get(ScheduledMessage, item.id)
            if not item:
                continue
            inactive_reason = self._sender_inactive_reason(item.sender_identity, active_sender_emails)
            if inactive_reason:
                item.status = ScheduledMessageStatus.BLOCKED
                item.meta = {**(item.meta or {}), "blocked_reason": inactive_reason}
                self.session.add(item)
                commit_with_retry(self.session)
                blocked += 1
                continue
            lead = self.session.get(Lead, item.lead_id)
            if not lead or not lead.primary_phone:
                item.status = ScheduledMessageStatus.BLOCKED
                self.session.add(item)
                commit_with_retry(self.session)
                blocked += 1
                continue
            delivered_to_timelines = False
            try:
                close_snapshot = await self._refresh_close_snapshot(lead)
                thread = self._get_or_create_thread_state(lead)
                context = build_message_context(
                    lead=lead,
                    thread_state=thread,
                    close_snapshot=close_snapshot,
                    close_activities=await self.close_client.get_recent_activities(lead.close_lead_id, limit=20),
                    recent_messages=self._recent_texts(lead.id),
                    sender_email=item.sender_identity,
                    has_upcoming_meeting=self._has_upcoming_meeting(close_snapshot),
                )
                if not self._is_verified_booking_confirmation_message(item, thread):
                    gate = await self._pre_send_gate_live(lead=lead, context=context)
                    if not gate.allow_send:
                        item.status = ScheduledMessageStatus.BLOCKED
                        item.meta = {**item.meta, "blocked_reason": gate.reason}
                        self.session.add(item)
                        commit_with_retry(self.session)
                        blocked += 1
                        await self._note(lead.close_lead_id, f"[PY_SETTER_BLOCKED] {gate.reason}")
                        continue

                parts = item.message_parts or [item.message_text]
                cancelled_during_send = False
                send_results: list[dict[str, Any]] = []
                for i, part in enumerate(parts):
                    self.session.refresh(item)
                    if item.status == ScheduledMessageStatus.CANCELLED or (item.meta or {}).get("cancel_requested"):
                        cancelled_during_send = True
                        break
                    if i > 0:
                        # Small delay between parts -- looks like typing
                        import asyncio as _aio
                        import random as _rnd
                        await _aio.sleep(_rnd.uniform(2, 6))
                        self.session.refresh(item)
                        if item.status == ScheduledMessageStatus.CANCELLED or (item.meta or {}).get("cancel_requested"):
                            cancelled_during_send = True
                            break
                    send_result = await self.timelines_client.send_message(
                        phone=lead.primary_phone,
                        text=part,
                        owner_email=item.sender_identity,
                        chat_id=item.meta.get("chat_id"),
                    )
                    send_results.append(send_result or {})
                delivered_to_timelines = bool(send_results)

                if cancelled_during_send:
                    item.status = ScheduledMessageStatus.CANCELLED
                    item.meta = {
                        **(item.meta or {}),
                        "cancelled_during_send": True,
                    }
                    self.session.add(item)
                    commit_with_retry(self.session)
                    continue

                item.status = ScheduledMessageStatus.SENT
                item.sent_at = now
                item.meta = {**(item.meta or {}), "timelines_send_results": send_results}
                thread.last_outbound_at = now
                thread.last_stage = item.stage
                thread.touchpoints_count += 1
                thread.last_message_text = item.message_text
                thread.recent_outbound_texts = [*thread.recent_outbound_texts[-4:], item.message_text]
                # Cache chat_id after first send
                if not thread.extra_state.get("chat_id") and lead.primary_phone:
                    try:
                        tl_chats = await self.timelines_client.list_chats_by_phone(lead.primary_phone)
                        if tl_chats:
                            thread.extra_state = {**thread.extra_state, "chat_id": str(tl_chats[0]["id"]), "wa_account_name": tl_chats[0].get("responsible_name", "")}
                    except Exception:
                        pass
                self.session.add(
                    ConversationMessage(
                        lead_id=lead.id or 0,
                        direction=MessageDirection.OUTBOUND,
                        intent=item.intent,
                        stage=item.stage,
                        sender_identity=item.sender_identity,
                        text=item.message_text,
                        normalized_text=item.message_text.strip().lower(),
                        message_parts=item.message_parts,
                        meta=item.meta,
                    )
                )
                commit_with_retry(self.session)
                sent += 1
                try:
                    await self._note(lead.close_lead_id, f"[PY_SETTER_SENT:{item.stage.upper()}]")
                except Exception as note_exc:
                    item.meta = {**item.meta, "post_send_note_error": str(note_exc)}
                    self.session.add(item)
                    commit_with_retry(self.session)
            except Exception as exc:
                if delivered_to_timelines:
                    item.status = ScheduledMessageStatus.SENT
                    item.sent_at = now
                    item.meta = {
                        **(item.meta or {}),
                        "post_send_persistence_error": str(exc),
                    }
                    sent += 1
                else:
                    item.status = ScheduledMessageStatus.FAILED
                    item.meta = {**item.meta, "error": str(exc)}
                    failed += 1
                self.session.add(item)
                commit_with_retry(self.session)

        return DispatchResult(attempted=attempted, sent=sent, blocked=blocked, failed=failed)

    def _upsert_lead(self, close_lead: dict[str, Any]) -> Lead:
        lead = self.session.exec(select(Lead).where(Lead.close_lead_id == close_lead["id"])).first()
        if not lead:
            lead = Lead(
                close_lead_id=close_lead["id"],
                display_name=close_lead.get("display_name") or close_lead.get("name") or "Lead",
            )
            self.session.add(lead)
            self.session.flush()

        lead.display_name = close_lead.get("display_name") or close_lead.get("name") or lead.display_name
        lead.primary_email = primary_email_from_close_snapshot(close_lead)
        lead.primary_phone = primary_phone_from_close_snapshot(close_lead)
        lead.status_label = close_lead.get("status_label")
        # Respect manually archived leads
        existing_thread = self.session.exec(select(ThreadState).where(ThreadState.lead_id == lead.id)).first() if lead.id else None
        is_archived = existing_thread and existing_thread.extra_state.get("archived")
        # Feature: "Bestandskunde" leads are excluded from bot outreach
        is_bestandskunde = close_lead.get("status_label") == "Bestandskunde"
        is_active_sales_process = self._sales_process_block_reason(close_lead, []) is not None
        if is_bestandskunde or is_active_sales_process:
            lead.in_scope = False
        elif not is_archived:
            lead.in_scope = True
        # Keep preferred_sender if set
        has_preferred = existing_thread and existing_thread.extra_state.get("preferred_sender")
        if not has_preferred:
            lead.owner_email = self.settings.default_sender_email
        lead.raw_snapshot = close_lead
        lead.updated_at = datetime.now(timezone.utc)
        self._get_or_create_thread_state(lead)
        return lead

    def _get_or_create_thread_state(self, lead: Lead) -> ThreadState:
        if lead.id is None:
            self.session.add(lead)
            self.session.flush()
        state = self.session.exec(select(ThreadState).where(ThreadState.lead_id == lead.id)).first()
        if not state:
            state = ThreadState(lead_id=lead.id or 0)
            self.session.add(state)
            self.session.flush()
        return state

    def _find_leads_by_phone(self, phone: str) -> list[Lead]:
        normalized = normalize_phone(phone)
        if not normalized:
            return []
        return list(self.session.exec(select(Lead).where(Lead.primary_phone == normalized)).all())

    def _find_recent_manual_send_log(
        self,
        *,
        lead_id: int,
        text: str,
        sender_email: str,
    ) -> ConversationMessage | None:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
        normalized_text = (text or "").strip().lower()[:100]
        candidates = self.session.exec(
            select(ConversationMessage)
            .where(ConversationMessage.lead_id == lead_id)
            .where(ConversationMessage.direction == MessageDirection.OUTBOUND)
            .where(ConversationMessage.created_at >= cutoff)
            .order_by(ConversationMessage.created_at.desc())
            .limit(8)
        ).all()
        for candidate in candidates:
            if candidate.external_message_id:
                continue
            meta = candidate.meta or {}
            if not meta.get("manually_sent"):
                continue
            if candidate.normalized_text != normalized_text:
                continue
            if sender_email and candidate.sender_identity and candidate.sender_identity != sender_email:
                continue
            return candidate
        return None

    def _find_recent_dashboard_send_parent(
        self,
        *,
        lead_id: int,
        text: str,
        sender_email: str,
    ) -> ConversationMessage | ScheduledMessage | None:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
        normalized_text = " ".join((text or "").split()).strip().lower()
        if not normalized_text:
            return None
        scheduled_candidates = self.session.exec(
            select(ScheduledMessage)
            .where(ScheduledMessage.lead_id == lead_id)
            .where(ScheduledMessage.sender_identity == sender_email if sender_email else True)
            .where(ScheduledMessage.status.in_([ScheduledMessageStatus.SENDING, ScheduledMessageStatus.SENT]))
            .order_by(ScheduledMessage.sent_at.desc())
            .limit(8)
        ).all()
        for candidate in scheduled_candidates:
            if candidate.status == ScheduledMessageStatus.SENT and candidate.sent_at:
                sent_at = candidate.sent_at
                if sent_at.tzinfo is None:
                    sent_at = sent_at.replace(tzinfo=timezone.utc)
                if sent_at < cutoff:
                    continue
            candidate_parts = candidate.message_parts or [candidate.message_text]
            normalized_parts = [
                " ".join(str(part or "").split()).strip().lower()
                for part in candidate_parts
                if str(part or "").strip()
            ]
            if normalized_text in normalized_parts:
                return candidate
        candidates = self.session.exec(
            select(ConversationMessage)
            .where(ConversationMessage.lead_id == lead_id)
            .where(ConversationMessage.direction == MessageDirection.OUTBOUND)
            .where(ConversationMessage.created_at >= cutoff)
            .order_by(ConversationMessage.created_at.desc())
            .limit(8)
        ).all()
        for candidate in candidates:
            meta = candidate.meta or {}
            if not (
                meta.get("manually_sent")
                or meta.get("source") in {"setter_bot", "setter_bot_inbound_reply", "setter_bot_timelines_echo"}
            ):
                continue
            if sender_email and candidate.sender_identity and candidate.sender_identity != sender_email:
                continue
            candidate_parts = candidate.message_parts or [candidate.text]
            normalized_parts = [
                " ".join(str(part or "").split()).strip().lower()
                for part in candidate_parts
                if str(part or "").strip()
            ]
            if normalized_text in normalized_parts:
                return candidate
        return None

    def _auto_reply_reference_time(
        self,
        *,
        lead_id: int,
        thread_state: ThreadState,
    ) -> datetime | None:
        auto_at = self._parse_extra_state_datetime(
            (thread_state.extra_state or {}).get("auto_reply_detected_at")
        )
        if auto_at:
            return auto_at
        latest_inbound = self.session.exec(
            select(ConversationMessage)
            .where(ConversationMessage.lead_id == lead_id)
            .where(ConversationMessage.direction == MessageDirection.INBOUND)
            .order_by(ConversationMessage.created_at.desc())
            .limit(1)
        ).first()
        if not latest_inbound or not self._is_auto_responder(latest_inbound.text or ""):
            return None
        created_at = latest_inbound.created_at
        if not created_at:
            return None
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        thread_state.extra_state = {
            **thread_state.extra_state,
            "auto_reply_detected_at": created_at.isoformat(),
        }
        thread_state.updated_at = datetime.now(timezone.utc)
        self.session.add(thread_state)
        return created_at

    def _claim_scheduled_message_for_delivery(
        self,
        *,
        message_id: int,
        allow_blocked: bool = False,
    ) -> bool:
        allowed_statuses = [ScheduledMessageStatus.PENDING]
        if allow_blocked:
            allowed_statuses.append(ScheduledMessageStatus.BLOCKED)
        result = self.session.exec(
            update(ScheduledMessage)
            .where(ScheduledMessage.id == message_id)
            .where(ScheduledMessage.status.in_(allowed_statuses))
            .values(status=ScheduledMessageStatus.SENDING)
        )
        commit_with_retry(self.session)
        return (result.rowcount or 0) > 0

    @staticmethod
    def _parse_extra_state_datetime(raw_value: Any) -> datetime | None:
        if not raw_value:
            return None
        try:
            parsed = datetime.fromisoformat(str(raw_value))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    def _recent_texts(self, lead_id: int | None) -> list[str]:
        if not lead_id:
            return []
        rows = self.session.exec(
            select(ConversationMessage)
            .where(ConversationMessage.lead_id == lead_id)
            .order_by(ConversationMessage.created_at.desc())
            .limit(8)
        ).all()
        return [row.text for row in reversed(rows)]

    def _lead_already_has_any_outbound_opener(self, lead_id: int | None) -> bool:
        """Automatic opener guard: never queue a fresh opener once any outbound already exists."""
        if not lead_id:
            return False
        existing_scheduled = self.session.exec(
            select(ScheduledMessage.id)
            .where(ScheduledMessage.lead_id == lead_id)
            .where(
                ScheduledMessage.status.in_(
                    [
                        ScheduledMessageStatus.PENDING,
                        ScheduledMessageStatus.BLOCKED,
                        ScheduledMessageStatus.SENDING,
                        ScheduledMessageStatus.SENT,
                    ]
                )
            )
            .limit(1)
        ).first()
        if existing_scheduled is not None:
            return True
        existing_outbound = self.session.exec(
            select(ConversationMessage.id)
            .where(ConversationMessage.lead_id == lead_id)
            .where(ConversationMessage.direction == MessageDirection.OUTBOUND)
            .limit(1)
        ).first()
        return existing_outbound is not None

    def _has_upcoming_meeting(self, close_snapshot: dict[str, Any]) -> bool:
        # Check Close's num_upcoming_meetings field (includes Calendly bookings)
        num_upcoming_meetings = close_snapshot.get("num_upcoming_meetings")
        try:
            if num_upcoming_meetings is not None and int(num_upcoming_meetings) > 0:
                return True
        except (TypeError, ValueError):
            pass
        # Fall back to explicit upcoming meeting tasks, but ignore generic
        # scheduling/todo tasks like "Skalierungscall terminieren".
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
            if not due_at:
                continue
            if due_at.date() < today_utc:
                continue
            return True
        return False

    @staticmethod
    def _normalized_close_text(value: Any) -> str:
        text = str(value or "").strip().lower()
        return (
            text.replace("ä", "ae")
            .replace("ö", "oe")
            .replace("ü", "ue")
            .replace("ß", "ss")
        )

    @classmethod
    def _text_has_any_keyword(cls, text: str, keywords: tuple[str, ...]) -> bool:
        normalized = cls._normalized_close_text(text)
        for keyword in keywords:
            normalized_keyword = cls._normalized_close_text(keyword)
            if normalized_keyword == "cc":
                if re.search(r"(^|[^a-z0-9])cc([^a-z0-9]|$)", normalized):
                    return True
                continue
            if normalized_keyword in normalized:
                return True
        return False

    def _has_active_sales_status(self, close_snapshot: dict[str, Any]) -> bool:
        status_label = str(close_snapshot.get("status_label") or "")
        return self._text_has_any_keyword(status_label, ACTIVE_SALES_STATUS_KEYWORDS)

    def _has_active_sales_opportunity(
        self,
        close_snapshot: dict[str, Any],
        *,
        opportunity_since: datetime | None = None,
    ) -> bool:
        if opportunity_since and opportunity_since.tzinfo is None:
            opportunity_since = opportunity_since.replace(tzinfo=timezone.utc)
        closed_statuses = {"closed", "closed_lost", "closed_won", "lost", "won", "inactive"}
        for opportunity in close_snapshot.get("opportunities") or []:
            if not isinstance(opportunity, dict):
                continue
            status = self._normalized_close_text(
                opportunity.get("status_type")
                or opportunity.get("status")
                or opportunity.get("status_label")
                or ""
            )
            if status and status in closed_statuses:
                continue
            if opportunity_since:
                timestamp = parse_datetime(
                    opportunity.get("date_updated")
                    or opportunity.get("date_created")
                    or opportunity.get("date")
                )
                if not timestamp:
                    continue
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                if timestamp < opportunity_since:
                    continue
            return True
        return False

    def _has_open_human_sales_task(
        self,
        close_snapshot: dict[str, Any],
        *,
        task_since: datetime | None = None,
    ) -> bool:
        if task_since and task_since.tzinfo is None:
            task_since = task_since.replace(tzinfo=timezone.utc)
        for task in close_snapshot.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            if task.get("is_complete"):
                continue
            timestamp = parse_datetime(
                task.get("date_created")
                or task.get("date")
                or task.get("date_updated")
                or task.get("due_date")
            )
            if task_since:
                if not timestamp:
                    continue
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                if timestamp < task_since:
                    continue
            text = " ".join(
                str(task.get(field) or "")
                for field in ("text", "assigned_to_name", "created_by_name", "updated_by_name")
            )
            if self._text_has_any_keyword(text, NON_BLOCKING_OUTREACH_TASK_KEYWORDS):
                continue
            if self._text_has_any_keyword(text, HUMAN_SALES_TASK_KEYWORDS):
                return True
        return False

    def _has_sales_process_activity(
        self,
        activities: list[dict[str, Any]],
        *,
        activity_since: datetime | None = None,
    ) -> bool:
        if activity_since and activity_since.tzinfo is None:
            activity_since = activity_since.replace(tzinfo=timezone.utc)
        for activity in activities:
            timestamp = parse_datetime(
                activity.get("date_created")
                or activity.get("date")
                or activity.get("date_updated")
            )
            if activity_since:
                if not timestamp:
                    continue
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                if timestamp < activity_since:
                    continue
            activity_type = str(activity.get("_type") or "")
            if activity_type == "WhatsAppMessage":
                continue
            text = self._close_activity_text(activity)
            if self._text_has_any_keyword(text, NON_BLOCKING_ACTIVITY_KEYWORDS):
                continue
            if activity_type == "Note" and str(activity.get("note") or activity.get("text") or "").startswith("[PY_SETTER_"):
                continue
            if activity_type == "Meeting":
                return True
            if activity_type == "Call":
                status = self._normalized_close_text(activity.get("status"))
                try:
                    duration = int(activity.get("duration") or 0)
                except (TypeError, ValueError):
                    duration = 0
                if status == "completed" and duration > 0:
                    return True
                if self._text_has_any_keyword(text, HUMAN_SALES_ACTIVITY_KEYWORDS):
                    return True
                continue
            if activity_type.startswith("CustomActivity"):
                return True
            if self._text_has_any_keyword(text, HUMAN_SALES_ACTIVITY_KEYWORDS):
                return True
        return False

    def _sales_process_block_reason(
        self,
        close_snapshot: dict[str, Any],
        activities: list[dict[str, Any]],
        *,
        activity_since: datetime | None = None,
    ) -> str | None:
        if self._has_active_sales_opportunity(close_snapshot, opportunity_since=activity_since):
            return "active_sales_process"
        if self._has_open_human_sales_task(close_snapshot, task_since=activity_since):
            return "active_sales_process"
        activity_cutoff = activity_since or (datetime.now(timezone.utc) - timedelta(days=SALES_PROCESS_ACTIVITY_LOOKBACK_DAYS))
        if self._has_sales_process_activity(activities, activity_since=activity_cutoff):
            return "active_sales_process"
        return None

    def _has_booked_appointment_for_lead(self, lead_id: int) -> bool:
        if not lead_id:
            return False
        appointment = self.session.exec(
            select(AppointmentRecord)
            .where(AppointmentRecord.lead_id == lead_id)
            .where(AppointmentRecord.status == "booked")
            .order_by(AppointmentRecord.created_at.desc())
            .limit(1)
        ).first()
        return appointment is not None

    def _is_verified_booking_confirmation_message(
        self,
        message: ScheduledMessage,
        thread_state: ThreadState,
    ) -> bool:
        meta = dict(message.meta or {})
        if not meta.get("booking_confirmation"):
            return False
        if thread_state.stopped or thread_state.handed_off or not thread_state.booked:
            return False
        booking_state = thread_state.extra_state.get("booking", {})
        if not isinstance(booking_state, dict) or booking_state.get("step") != "done":
            return False
        appointment = self.session.exec(
            select(AppointmentRecord)
            .where(AppointmentRecord.lead_id == message.lead_id)
            .where(AppointmentRecord.status == "booked")
            .order_by(AppointmentRecord.created_at.desc())
            .limit(1)
        ).first()
        if not appointment:
            return False
        invitee_email = str(appointment.invitee_email or "").strip().lower()
        return not invitee_email or invitee_email in str(message.message_text or "").lower()

    @staticmethod
    def _as_utc_aware(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _cancel_active_scheduled_messages_for_lead(
        self,
        lead_id: int | None,
        *,
        reason: str,
        include_blocked: bool = True,
    ) -> list[int]:
        if not lead_id:
            return []
        active_statuses = [ScheduledMessageStatus.PENDING]
        if include_blocked:
            active_statuses.append(ScheduledMessageStatus.BLOCKED)
        active_messages = self.session.exec(
            select(ScheduledMessage)
            .where(ScheduledMessage.lead_id == lead_id)
            .where(ScheduledMessage.status.in_(active_statuses))
        ).all()
        cancelled_ids: list[int] = []
        for message in active_messages:
            original_meta = dict(message.meta or {})
            self.session.add(
                MessageFeedback(
                    scheduled_message_id=message.id,
                    lead_id=message.lead_id,
                    action="cancel",
                    original_text=message.message_text,
                    context_snapshot={
                        "meta": original_meta,
                        "stage": message.stage,
                        "cancel_reason": reason,
                    },
                )
            )
            message.status = ScheduledMessageStatus.CANCELLED
            message.meta = {
                **original_meta,
                "cancel_reason": reason,
                "cancelled_by_replacement": True,
            }
            self.session.add(message)
            if message.id:
                cancelled_ids.append(message.id)
        return cancelled_ids

    @staticmethod
    def _close_activity_text(activity: dict[str, Any]) -> str:
        return " ".join(
            str(activity.get(field) or "")
            for field in (
                "text",
                "note",
                "message_markdown",
                "body_text",
                "subject",
                "summary",
                "created_by_name",
                "user_name",
                "assigned_to",
                "responsible_name",
                "owner_name",
            )
        ).strip()

    def _has_fresh_sales_activity(self, activities: list[dict[str, Any]]) -> bool:
        """Check for fresh HUMAN sales activity (calls, manual notes, meetings).

        Excludes:
        - Bot-generated notes (start with [PY_SETTER_)
        - WhatsAppMessage activities entirely
        Close often mirrors the normal WhatsApp chat stream here, which should not
        block the bot by itself. Real manual takeover is enforced via handed_off.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(hours=8)
        for activity in activities:
            timestamp = parse_datetime(
                activity.get("date_created")
                or activity.get("date_updated")
                or activity.get("date")
            )
            if not timestamp or timestamp < cutoff:
                continue
            activity_type = activity.get("_type") or ""
            # Skip bot-generated notes
            if activity_type == "Note":
                body = str(activity.get("note") or activity.get("text") or "")
                if body.startswith("[PY_SETTER_"):
                    continue
            if activity_type == "WhatsAppMessage":
                continue
            # Any other activity (Call, Meeting, Email, manual Note) counts as fresh human activity
            return True
        return False

    async def _note(self, close_lead_id: str, text: str) -> None:
        await self.close_client.add_note(close_lead_id, text)

    async def _post_google_chat_text(self, text: str) -> bool:
        webhook_url = str(self.settings.google_chat_sales_webhook_url or "").strip()
        if not webhook_url:
            return False
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(webhook_url, json={"text": text})
            response.raise_for_status()
        return True

    @staticmethod
    def _truncate_notification_text(text: str, limit: int = 700) -> str:
        cleaned = " ".join(str(text or "").split())
        if len(cleaned) <= limit:
            return cleaned
        return f"{cleaned[: limit - 3].rstrip()}..."

    def _lead_close_url(self, lead: Lead) -> str:
        close_url = ""
        if isinstance(lead.raw_snapshot, dict):
            close_url = str(lead.raw_snapshot.get("html_url") or "")
        return close_url or f"https://app.close.com/lead/{lead.close_lead_id}/"

    def _format_booking_time_for_notification(self, value: datetime | None) -> str:
        if not value:
            return "unbekannt"
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        try:
            dt = dt.astimezone(ZoneInfo(self.settings.timezone or "Europe/Berlin"))
        except Exception:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%d.%m.%Y %H:%M")

    def _local_day_window(self, day: str | None = None) -> tuple[datetime, datetime, date]:
        try:
            tz = ZoneInfo(self.settings.timezone or "Europe/Berlin")
        except Exception:
            tz = ZoneInfo("Europe/Berlin")
        report_day = date.fromisoformat(day) if day else datetime.now(tz).date()
        start_local = datetime.combine(report_day, datetime.min.time(), tzinfo=tz)
        end_local = start_local + timedelta(days=1)
        start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
        end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)
        return start_utc, end_utc, report_day

    def _is_datetime_in_window(self, value: datetime | None, start: datetime, end: datetime) -> bool:
        if not value:
            return False
        normalized = self._as_utc_aware(value).replace(tzinfo=None)
        return start <= normalized < end

    def _latest_inbound_for_lead(self, lead_id: int) -> ConversationMessage | None:
        return self.session.exec(
            select(ConversationMessage)
            .where(ConversationMessage.lead_id == lead_id)
            .where(ConversationMessage.direction == MessageDirection.INBOUND)
            .order_by(ConversationMessage.created_at.desc())
            .limit(1)
        ).first()

    def build_end_of_day_report(self, *, day: str | None = None) -> tuple[str, dict[str, Any]]:
        start_utc, end_utc, report_day = self._local_day_window(day)
        sent_messages = self.session.exec(
            select(ScheduledMessage)
            .where(ScheduledMessage.status == ScheduledMessageStatus.SENT)
            .where(ScheduledMessage.sent_at >= start_utc)
            .where(ScheduledMessage.sent_at < end_utc)
        ).all()
        sent_lead_ids = {message.lead_id for message in sent_messages}
        sent_opener_lead_ids = {
            message.lead_id
            for message in sent_messages
            if message.intent == MessageIntent.OPENER or message.stage == "outreach"
        }
        sent_reply_lead_ids = sent_lead_ids - sent_opener_lead_ids

        inbound_messages = self.session.exec(
            select(ConversationMessage)
            .where(ConversationMessage.direction == MessageDirection.INBOUND)
            .where(ConversationMessage.created_at >= start_utc)
            .where(ConversationMessage.created_at < end_utc)
        ).all()
        inbound_lead_ids = {message.lead_id for message in inbound_messages}
        voice_inbounds = [
            message for message in inbound_messages if str(message.text or "").startswith("[Sprachnachricht]")
        ]

        appointments = self.session.exec(
            select(AppointmentRecord)
            .where(AppointmentRecord.created_at >= start_utc)
            .where(AppointmentRecord.created_at < end_utc)
        ).all()
        booked_appointments = [
            appointment for appointment in appointments if str(appointment.status or "").lower() == "booked"
        ]

        booking_phase_count = 0
        booking_signals_today = 0
        stuck_items: list[dict[str, Any]] = []
        active_job_lead_ids = {
            int(lead_id)
            for lead_id in self.session.exec(
                select(InboundReplyJob.lead_id).where(
                    InboundReplyJob.status.in_(
                        [
                            InboundReplyJobStatus.PENDING,
                            InboundReplyJobStatus.PROCESSING,
                        ]
                    )
                )
            ).all()
        }
        for thread_state in self.session.exec(select(ThreadState)).all():
            extra_state = dict(thread_state.extra_state or {})
            booking_state = extra_state.get("booking") if isinstance(extra_state.get("booking"), dict) else {}
            if (
                booking_state.get("step") in {"offer_slots", "await_slot_preference", "await_slot_pick", "await_email"}
                and not thread_state.booked
                and not thread_state.stopped
                and not thread_state.handed_off
            ):
                booking_phase_count += 1
            if self._is_datetime_in_window(
                self._parse_extra_state_datetime(extra_state.get("last_sales_channel_booking_proposal_at")),
                start_utc,
                end_utc,
            ):
                booking_signals_today += 1
            if thread_state.stopped or thread_state.handed_off or thread_state.booked:
                continue
            if thread_state.lead_id in active_job_lead_ids:
                continue
            if not thread_state.last_inbound_at:
                continue
            if not self._is_datetime_in_window(thread_state.last_inbound_at, start_utc, end_utc):
                continue
            if thread_state.last_outbound_at and self._as_utc_aware(thread_state.last_outbound_at) >= self._as_utc_aware(thread_state.last_inbound_at):
                continue
            lead = self.session.get(Lead, thread_state.lead_id)
            latest_inbound = self._latest_inbound_for_lead(thread_state.lead_id)
            stuck_items.append(
                {
                    "lead_id": thread_state.lead_id,
                    "name": (lead.display_name if lead else f"Lead {thread_state.lead_id}") or f"Lead {thread_state.lead_id}",
                    "close_url": self._lead_close_url(lead) if lead else "",
                    "last_inbound_at": self._format_booking_time_for_notification(thread_state.last_inbound_at),
                    "is_voice": bool(latest_inbound and str(latest_inbound.text or "").startswith("[Sprachnachricht]")),
                }
            )

        blocked_jobs = self.session.exec(
            select(InboundReplyJob)
            .where(InboundReplyJob.status.in_([InboundReplyJobStatus.CANCELLED, InboundReplyJobStatus.FAILED]))
            .where(InboundReplyJob.completed_at >= start_utc)
            .where(InboundReplyJob.completed_at < end_utc)
        ).all()
        blocked_by_reason: dict[str, int] = {}
        for job in blocked_jobs:
            reason = (job.error or "unknown").split(":", 2)
            key = ":".join(reason[:2]) if len(reason) >= 2 and reason[0] == "live_gate" else (job.error or "unknown")
            blocked_by_reason[key] = blocked_by_reason.get(key, 0) + 1

        browser_messages = self.session.exec(
            select(BrowserConversationMessage, BrowserConversation)
            .join(BrowserConversation, BrowserConversation.id == BrowserConversationMessage.conversation_id)
            .where(BrowserConversationMessage.created_at >= start_utc)
            .where(BrowserConversationMessage.created_at < end_utc)
        ).all()
        browser_metrics: dict[str, dict[str, int]] = {
            BrowserPlatform.LINKEDIN.value: {
                "sent_messages": 0,
                "sent_conversations": 0,
                "inbound_messages": 0,
                "inbound_conversations": 0,
                "booking_phase": 0,
                "booked": 0,
            },
            BrowserPlatform.SKOOL.value: {
                "sent_messages": 0,
                "sent_conversations": 0,
                "inbound_messages": 0,
                "inbound_conversations": 0,
                "booking_phase": 0,
                "booked": 0,
            },
        }
        sent_browser_conversations: dict[str, set[int]] = {platform: set() for platform in browser_metrics}
        inbound_browser_conversations: dict[str, set[int]] = {platform: set() for platform in browser_metrics}
        for browser_message, browser_conversation in browser_messages:
            platform = browser_conversation.platform.value
            if platform not in browser_metrics:
                continue
            if browser_message.direction == MessageDirection.OUTBOUND and (browser_message.meta or {}).get("source") in {
                "browser_copilot",
                "browser_copilot_direct",
            }:
                browser_metrics[platform]["sent_messages"] += 1
                if browser_conversation.id:
                    sent_browser_conversations[platform].add(browser_conversation.id)
            if browser_message.direction == MessageDirection.INBOUND:
                browser_metrics[platform]["inbound_messages"] += 1
                if browser_conversation.id:
                    inbound_browser_conversations[platform].add(browser_conversation.id)
        for platform in browser_metrics:
            browser_metrics[platform]["sent_conversations"] = len(sent_browser_conversations[platform])
            browser_metrics[platform]["inbound_conversations"] = len(inbound_browser_conversations[platform])
        for browser_conversation in self.session.exec(select(BrowserConversation)).all():
            platform = browser_conversation.platform.value
            if platform not in browser_metrics:
                continue
            if browser_conversation.booked:
                browser_metrics[platform]["booked"] += 1
            booking_state = (
                browser_conversation.extra_state.get("booking")
                if isinstance(browser_conversation.extra_state, dict)
                and isinstance(browser_conversation.extra_state.get("booking"), dict)
                else {}
            )
            if (
                booking_state.get("step") in {"offer_slots", "await_slot_preference", "await_slot_pick", "await_email"}
                and not browser_conversation.booked
                and not browser_conversation.stopped
                and not browser_conversation.handed_off
            ):
                browser_metrics[platform]["booking_phase"] += 1

        metrics = {
            "report_day": report_day.isoformat(),
            "sent_leads": len(sent_lead_ids),
            "sent_messages": len(sent_messages),
            "sent_openers": len(sent_opener_lead_ids),
            "sent_replies": len(sent_reply_lead_ids),
            "inbound_leads": len(inbound_lead_ids),
            "inbound_messages": len(inbound_messages),
            "voice_inbounds": len(voice_inbounds),
            "booked_appointments": len(booked_appointments),
            "booked_leads": len({appointment.lead_id for appointment in booked_appointments}),
            "booking_phase": booking_phase_count,
            "booking_signals_today": booking_signals_today,
            "stuck_inbounds": len(stuck_items),
            "stuck_preview": stuck_items[:5],
            "blocked_jobs": blocked_by_reason,
            "browser": browser_metrics,
        }

        lines = [
            f"🌙 Setter Daily Report · {report_day.strftime('%d.%m.%Y')}",
            "",
            "📲 WhatsApp",
            f"• Angeschrieben: {metrics['sent_leads']} Leads / {metrics['sent_messages']} Nachrichten",
            f"• Neue Opener: {metrics['sent_openers']} Leads",
            f"• Weitergeschrieben: {metrics['sent_replies']} Leads",
            f"• Inbounds: {metrics['inbound_leads']} Leads / {metrics['inbound_messages']} Nachrichten",
            "",
            "💬 LinkedIn & Skool",
            (
                "• LinkedIn: "
                f"{browser_metrics['linkedin']['sent_conversations']} Chats / "
                f"{browser_metrics['linkedin']['sent_messages']} Sends · "
                f"{browser_metrics['linkedin']['inbound_conversations']} Inbound-Chats · "
                f"{browser_metrics['linkedin']['booking_phase']} Terminphase · "
                f"{browser_metrics['linkedin']['booked']} gebucht"
            ),
            (
                "• Skool: "
                f"{browser_metrics['skool']['sent_conversations']} Chats / "
                f"{browser_metrics['skool']['sent_messages']} Sends · "
                f"{browser_metrics['skool']['inbound_conversations']} Inbound-Chats · "
                f"{browser_metrics['skool']['booking_phase']} Terminphase · "
                f"{browser_metrics['skool']['booked']} gebucht"
            ),
            "",
            "📅 Termine",
            f"• Gebucht: {metrics['booked_appointments']} Termine",
            f"• WhatsApp Terminphase: {metrics['booking_phase']}",
            f"• Neue Terminsignale: {metrics['booking_signals_today']}",
            "",
            "🎙️ Qualität & offene Punkte",
            f"• Sprachnachrichten: {metrics['voice_inbounds']} empfangen",
            f"• Offene Inbounds ohne aktive Antwort-Queue: {metrics['stuck_inbounds']}",
        ]
        for item in stuck_items[:5]:
            marker = "Sprachnachricht" if item["is_voice"] else "Text"
            close_part = f" ({item['close_url']})" if item["close_url"] else ""
            lines.append(f"- {item['name']}: {marker}, letzter Inbound {item['last_inbound_at']}{close_part}")
        if blocked_by_reason:
            reason_text = ", ".join(f"{reason}: {count}" for reason, count in sorted(blocked_by_reason.items()))
            lines.append(f"Blocker heute: {reason_text}")
        return "\n".join(lines), metrics

    async def send_end_of_day_report(self, *, day: str | None = None, force: bool = False) -> dict[str, Any]:
        _, _, report_day = self._local_day_window(day)
        dedupe_key = f"report:eod:whatsapp:{report_day.isoformat()}"
        existing = self.session.exec(select(ExternalEvent).where(ExternalEvent.dedupe_key == dedupe_key)).first()
        if existing and not force:
            return {"status": "already_sent", "report_day": report_day.isoformat(), "sent": False}

        message, metrics = self.build_end_of_day_report(day=report_day.isoformat())
        sent = await self._post_google_chat_text(message)
        if not sent:
            return {"status": "skipped_no_webhook", "report_day": report_day.isoformat(), "sent": False, "metrics": metrics}

        event = existing or ExternalEvent(
            source="setter",
            event_type="end_of_day_report",
            dedupe_key=dedupe_key,
        )
        event.payload = {
            "message": message,
            "metrics": metrics,
            "force": force,
            "sent_at": datetime.now(timezone.utc).isoformat(),
        }
        self.session.add(event)
        commit_with_retry(self.session)
        return {"status": "sent", "report_day": report_day.isoformat(), "sent": True, "metrics": metrics}

    @staticmethod
    def _is_privacy_request(text: str) -> bool:
        lower = " ".join(str(text or "").lower().split())
        if not lower:
            return False
        if any(term in lower for term in ("dsgvo", "datenschutz", "auskunftsersuchen")):
            return True
        if "auskunft" in lower and any(term in lower for term in ("daten", "datensatz", "gespeichert")):
            return True
        if any(term in lower for term in ("löschen", "loeschen", "löschung", "loeschung")) and any(
            term in lower for term in ("daten", "datensatz", "kontakt", "nummer")
        ):
            return True
        return "rechtliche schritte" in lower and "frist" in lower

    @staticmethod
    def _extract_privacy_request_email(text: str) -> str | None:
        match = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", str(text or ""))
        return match.group(0) if match else None

    @staticmethod
    def _extract_privacy_request_deadline(text: str) -> str | None:
        match = re.search(r"\b(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2,4})\b", str(text or ""))
        if not match:
            return None
        day, month, year = (int(part) for part in match.groups())
        if year < 100:
            year += 2000
        try:
            return date(year, month, day).strftime("%d.%m.%Y")
        except ValueError:
            return None

    async def _notify_sales_channel_privacy_request(
        self,
        *,
        lead: Lead | None,
        thread_state: ThreadState | None,
        incoming_text: str,
        phone: str | None = None,
        dedupe_key: str | None = None,
    ) -> bool:
        key_basis = dedupe_key or incoming_text or phone or (lead.close_lead_id if lead else "unknown")
        lead_key = lead.close_lead_id if lead else normalize_phone(phone or "") or "unknown"
        notification_key = hashlib.sha256(
            f"privacy_request|{lead_key}|{key_basis}".encode("utf-8")
        ).hexdigest()
        extra_state = dict((thread_state.extra_state if thread_state else {}) or {})
        if extra_state.get("last_sales_channel_privacy_request_key") == notification_key:
            return False

        email = self._extract_privacy_request_email(incoming_text)
        deadline = self._extract_privacy_request_deadline(incoming_text)
        close_url = self._lead_close_url(lead) if lead else "-"
        sender = ""
        if thread_state:
            sender = (
                extra_state.get("preferred_sender")
                or extra_state.get("wa_account_name")
                or ""
            )
        if not sender and lead:
            sender = lead.owner_email or ""

        message_lines = [
            "🚨 DSGVO / Datenschutz-Anfrage",
            f"Lead: {(lead.display_name if lead else '') or 'unbekannt'}",
            f"Close: {close_url}",
            f"Telefon: {(lead.primary_phone if lead else None) or phone or 'unbekannt'}",
        ]
        if sender:
            message_lines.append(f"WhatsApp-Account: {sender}")
        if email:
            message_lines.append(f"Antwort-E-Mail: {email}")
        if deadline:
            message_lines.append(f"Frist: {deadline}")
        message_lines.append(f"Nachricht: \"{self._truncate_notification_text(incoming_text)}\"")
        message_lines.append("Bitte manuell bearbeiten und DSGVO-Auskunft/Löschung nachhalten.")

        try:
            sent = await self._post_google_chat_text("\n".join(message_lines))
        except Exception as exc:
            if thread_state:
                thread_state.extra_state = {
                    **extra_state,
                    "last_sales_channel_privacy_request_error": str(exc)[:200],
                }
                self.session.add(thread_state)
            print(f"GOOGLE_CHAT_PRIVACY_NOTIFY_FAILED: {lead_key} {exc}", flush=True)
            return False
        if not sent:
            return False

        if thread_state:
            thread_state.extra_state = {
                **extra_state,
                "privacy_request_open": True,
                "privacy_request_at": datetime.now(timezone.utc).isoformat(),
                "last_sales_channel_privacy_request_key": notification_key,
                "last_sales_channel_privacy_request_at": datetime.now(timezone.utc).isoformat(),
                "last_sales_channel_privacy_request_email": email or "",
                "last_sales_channel_privacy_request_deadline": deadline or "",
            }
            self.session.add(thread_state)
        return True

    async def _notify_sales_channel_booking_proposal(
        self,
        *,
        lead: Lead,
        thread_state: ThreadState,
        incoming_text: str,
        job: InboundReplyJob,
        context: MessageContext,
    ) -> bool:
        key_basis = job.latest_event_dedupe_key or incoming_text or str(job.id or "")
        notification_key = hashlib.sha256(
            f"{lead.close_lead_id}|{key_basis}".encode("utf-8")
        ).hexdigest()
        extra_state = dict(thread_state.extra_state or {})
        if extra_state.get("last_sales_channel_booking_proposal_key") == notification_key:
            return False

        close_url = self._lead_close_url(lead)
        sender = context.sender_email or self._sender_for_lead(lead, thread_state)
        message = "\n".join(
            [
                "Termin-Vorschlag vom Lead",
                f"Lead: {lead.display_name or context.lead_name}",
                f"Close: {close_url}",
                f"WhatsApp-Account: {sender}",
                f"Nachricht: \"{self._truncate_notification_text(incoming_text)}\"",
            ]
        )
        try:
            sent = await self._post_google_chat_text(message)
        except Exception as exc:
            thread_state.extra_state = {
                **extra_state,
                "last_sales_channel_booking_proposal_error": str(exc)[:200],
            }
            self.session.add(thread_state)
            print(f"GOOGLE_CHAT_SALES_NOTIFY_FAILED: {lead.close_lead_id} {exc}", flush=True)
            return False
        if not sent:
            return False

        thread_state.extra_state = {
            **extra_state,
            "last_sales_channel_booking_proposal_key": notification_key,
            "last_sales_channel_booking_proposal_at": datetime.now(timezone.utc).isoformat(),
        }
        self.session.add(thread_state)
        return True

    async def _notify_sales_channel_booking_slots_offered(
        self,
        *,
        lead: Lead,
        thread_state: ThreadState,
        sender: str,
        message_text: str,
        offered_slots: list[dict[str, Any]],
        scheduled_for: datetime | None = None,
    ) -> bool:
        slot_key = "|".join(str(slot.get("start_time") or "") for slot in offered_slots)
        notification_key = hashlib.sha256(
            f"booking_slots_offered|{lead.close_lead_id}|{sender}|{slot_key}|{message_text}".encode("utf-8")
        ).hexdigest()
        extra_state = dict(thread_state.extra_state or {})
        if extra_state.get("last_sales_channel_booking_slots_offered_key") == notification_key:
            return False

        close_url = self._lead_close_url(lead)
        slots_text = self._format_slots_for_chat(offered_slots) or "-"
        scheduled_text = ""
        if scheduled_for:
            scheduled_text = self._format_booking_time_for_notification(scheduled_for)
        message_lines = [
            "🗓️ Terminvorschläge an Lead vorbereitet",
            f"Lead: {lead.display_name}",
            f"Close: {close_url}",
            f"WhatsApp-Account: {sender}",
        ]
        if scheduled_text:
            message_lines.append(f"Geplanter Versand: {scheduled_text}")
        message_lines.extend(
            [
                "Vorgeschlagene Slots:",
                slots_text,
                f"Nachricht an Lead: \"{self._truncate_notification_text(message_text)}\"",
            ]
        )
        try:
            sent = await self._post_google_chat_text("\n".join(message_lines))
        except Exception as exc:
            thread_state.extra_state = {
                **extra_state,
                "last_sales_channel_booking_slots_offered_error": str(exc)[:200],
            }
            self.session.add(thread_state)
            print(f"GOOGLE_CHAT_BOOKING_SLOTS_NOTIFY_FAILED: {lead.close_lead_id} {exc}", flush=True)
            return False
        if not sent:
            return False

        thread_state.extra_state = {
            **extra_state,
            "last_sales_channel_booking_slots_offered_key": notification_key,
            "last_sales_channel_booking_slots_offered_at": datetime.now(timezone.utc).isoformat(),
        }
        self.session.add(thread_state)
        return True

    async def _notify_sales_channel_booking_confirmed(
        self,
        *,
        lead: Lead,
        thread_state: ThreadState,
        appointment: AppointmentRecord,
        booked_via: str,
    ) -> bool:
        key_basis = "|".join(
            [
                str(appointment.id or ""),
                lead.close_lead_id,
                str(appointment.selected_slot_start_at or ""),
                str(appointment.invitee_email or ""),
                booked_via,
            ]
        )
        notification_key = hashlib.sha256(key_basis.encode("utf-8")).hexdigest()
        extra_state = dict(thread_state.extra_state or {})
        if extra_state.get("last_sales_channel_booking_confirmed_key") == notification_key:
            return False

        message = "\n".join(
            [
                "Termin gebucht",
                f"Lead: {lead.display_name}",
                f"Close: {self._lead_close_url(lead)}",
                f"Termin: {self._format_booking_time_for_notification(appointment.selected_slot_start_at)}",
                f"Setter: {appointment.setter_email}",
                f"E-Mail: {appointment.invitee_email or 'unbekannt'}",
                f"Gebucht via: {booked_via}",
            ]
        )
        try:
            sent = await self._post_google_chat_text(message)
        except Exception as exc:
            thread_state.extra_state = {
                **extra_state,
                "last_sales_channel_booking_confirmed_error": str(exc)[:200],
            }
            self.session.add(thread_state)
            print(f"GOOGLE_CHAT_BOOKING_NOTIFY_FAILED: {lead.close_lead_id} {exc}", flush=True)
            return False
        if not sent:
            return False

        thread_state.extra_state = {
            **extra_state,
            "last_sales_channel_booking_confirmed_key": notification_key,
            "last_sales_channel_booking_confirmed_at": datetime.now(timezone.utc).isoformat(),
        }
        self.session.add(thread_state)
        return True

    @staticmethod
    def _is_auto_responder(text: str) -> bool:
        """Detect auto-responder / out-of-office messages."""
        lower = text.lower().strip()
        auto_patterns = [
            "automatische antwort",
            "auto-reply",
            "autoresponder",
            "abwesenheitsnotiz",
            "out of office",
            "ich bin derzeit nicht erreichbar",
            "bin momentan nicht erreichbar",
            "ich bin gerade nicht verfügbar",
            "bin im urlaub",
            "bin aktuell im urlaub",
            "ich befinde mich derzeit",
            "vielen dank für ihre nachricht",
            "vielen dank für deine nachricht. ich melde mich",
            "danke für ihre nachricht",
            "danke für deine nachricht. ich",
            "wir melden uns schnellstmöglich",
            "wir melden uns schnellstmoeglich",
            "zeitnah zur verfügung",
            "zeitnah zur verfuegung",
            "i am currently out",
            "i'm currently out",
            "thank you for your message",
            "diese nummer wird nicht",
            "diese nummer ist nicht",
            "nicht mehr aktiv",
            "nicht mehr in benutzung",
            "wende dich bitte an",
            "bitte kontaktiere",
            "erreichbar ab",
            "zurück am",
            "zurück ab",
            "bin ab dem",
            "melde mich sobald",
            "melde mich schnellstmöglich",
        ]
        return any(p in lower for p in auto_patterns)

    def _is_stop(self, text: str) -> bool:
        lower = text.lower()
        return any(
            term in lower
            for term in ("stop", "kein interesse", "nicht interessiert", "abmelden", "lass mich in ruhe", "bitte nicht mehr")
        )

    @staticmethod
    def _http_response_detail(response: httpx.Response) -> str:
        try:
            payload = response.json()
            return json.dumps(payload, ensure_ascii=False)
        except ValueError:
            return (response.text or "").strip()

    @staticmethod
    def _google_calendar_event_summary(lead: Lead) -> str:
        display_name = (lead.display_name or "").strip()
        if not display_name:
            return "Team Example Agency"
        return f"{display_name} und Team Example Agency"

    @staticmethod
    def _google_calendar_event_description() -> str:
        return GCAL_BOOKING_DESCRIPTION

    async def _create_google_calendar_event(
        self,
        summary: str,
        description: str,
        start_time_iso: str,
        duration_minutes: int,
        attendee_email: str,
        attendee_name: str,
        calendar_email: str,
    ) -> dict[str, Any]:
        """Create a Google Calendar event via OAuth2 API. Returns the created event dict."""
        s = self.settings
        webhook_error: RuntimeError | None = None
        if s.n8n_gcal_booking_webhook_url:
            try:
                async with httpx.AsyncClient(timeout=20) as client:
                    response = await client.post(
                        s.n8n_gcal_booking_webhook_url,
                        json={
                            "calendarEmail": calendar_email,
                            "summary": summary,
                            "description": description,
                            "startTimeIso": start_time_iso,
                            "durationMinutes": duration_minutes,
                            "attendeeEmail": attendee_email,
                            "attendeeName": attendee_name,
                        },
                    )
                    if response.status_code >= 400:
                        detail = self._http_response_detail(response)
                        raise RuntimeError(
                            f"n8n Google Calendar webhook failed: HTTP {response.status_code}: {detail}"
                        )
                    try:
                        result = response.json()
                    except ValueError:
                        raise RuntimeError("n8n Google Calendar webhook returned non-JSON response")
                    meet_link = result.get("hangoutLink")
                    if not meet_link:
                        conference_data = result.get("conferenceData") or {}
                        for entry_point in conference_data.get("entryPoints", []):
                            if entry_point.get("entryPointType") == "video" and entry_point.get("uri"):
                                meet_link = entry_point["uri"]
                                break
                    if meet_link:
                        print(
                            f"N8N_GCAL_EVENT_CREATED: {result.get('id')} for {attendee_email} at {start_time_iso} meet={meet_link}",
                            flush=True,
                        )
                    else:
                        print(
                            f"N8N_GCAL_EVENT_CREATED_WITHOUT_MEET: {result.get('id')} for {attendee_email} at {start_time_iso} calendar={calendar_email}",
                            flush=True,
                        )
                    return result
            except RuntimeError as webhook_exc:
                webhook_error = webhook_exc
                print(f"N8N_GCAL_BOOKING_FAILED: {webhook_exc}", flush=True)
        if not (s.gcal_client_id and s.gcal_client_secret and s.gcal_refresh_token):
            if webhook_error is not None:
                raise webhook_error
            raise RuntimeError("Google Calendar credentials not configured")
        if not calendar_email:
            raise RuntimeError("Google Calendar target missing")

        from zoneinfo import ZoneInfo

        booking_timezone = s.timezone or "Europe/Berlin"
        start_dt = parse_datetime(start_time_iso)
        if start_dt is None:
            raise RuntimeError(f"Invalid Google Calendar start time: {start_time_iso}")
        if start_dt.tzinfo is None:
            start_dt = start_dt.replace(tzinfo=ZoneInfo(booking_timezone))
        end_dt = start_dt + timedelta(minutes=duration_minutes)

        async with httpx.AsyncClient(timeout=15) as client:
            token_response = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": s.gcal_client_id,
                    "client_secret": s.gcal_client_secret,
                    "refresh_token": s.gcal_refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            if token_response.status_code >= 400:
                detail = self._http_response_detail(token_response)
                raise RuntimeError(
                    f"Google token refresh failed: HTTP {token_response.status_code}: {detail}"
                )
            access_token = token_response.json().get("access_token")
            if not access_token:
                raise RuntimeError("Google token refresh failed: missing access_token")

            event = {
                "summary": summary,
                "description": description,
                "start": {"dateTime": start_dt.isoformat(), "timeZone": booking_timezone},
                "end": {"dateTime": end_dt.isoformat(), "timeZone": booking_timezone},
                "attendees": [
                    {
                        "email": attendee_email,
                        "displayName": attendee_name,
                    }
                ],
            }
            cal_url = (
                "https://www.googleapis.com/calendar/v3/calendars/"
                f"{urllib.parse.quote(calendar_email, safe='')}/events"
            )
            event_response = await client.post(
                cal_url,
                params={"sendUpdates": "all"},
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json=event,
            )
            if event_response.status_code >= 400:
                detail = self._http_response_detail(event_response)
                raise RuntimeError(
                    f"Google Calendar create failed: HTTP {event_response.status_code}: {detail}"
                )
            result = event_response.json()
            print(
                f"GCAL_EVENT_CREATED: {result.get('id')} for {attendee_email} at {start_dt.isoformat()}",
                flush=True,
            )
            return result

    def _sender_for_lead(self, lead: Lead, thread_state: ThreadState | None) -> str:
        """Get the right sender email for a lead -- preferred_sender or default."""
        if thread_state and thread_state.extra_state.get("preferred_sender"):
            return thread_state.extra_state["preferred_sender"]
        if lead.owner_email and lead.owner_email != self.settings.default_sender_email:
            return lead.owner_email
        return self.settings.default_sender_email

    def _event_type_uri_for_sender(self, sender_email: str) -> str | None:
        return self.settings.calendly_event_type_map.get(sender_email)

    def _booking_sender_candidates(self, sender_email: str) -> list[str]:
        normalized_sender = (sender_email or "").strip().lower() or self.settings.default_sender_email.lower()
        if normalized_sender == "primary@example.com":
            candidates = [
                candidate
                for candidate in MELINA_BOOKING_POOL
                if self.settings.get_booking_link(candidate)
                or self._event_type_uri_for_sender(candidate)
                or (
                    self._has_google_calendar_credentials()
                    and self.settings.get_explicit_gcal_calendar(candidate)
                )
            ]
            if candidates:
                has_pool_event_type = any(self._event_type_uri_for_sender(candidate) for candidate in candidates)
                if not has_pool_event_type and MELINA_FALLBACK_BOOKING_SENDER in candidates:
                    return [MELINA_FALLBACK_BOOKING_SENDER]
                return candidates
        return [(sender_email or "").strip() or self.settings.default_sender_email]

    def _select_distributed_booking_sender(self, candidates: list[str]) -> str:
        if len(candidates) <= 1:
            return candidates[0]
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).replace(tzinfo=None)
        booked_today = self.session.exec(
            select(AppointmentRecord).where(AppointmentRecord.created_at >= today_start)
        ).all()
        counts = {candidate: 0 for candidate in candidates}
        for record in booked_today:
            if record.setter_email in counts and record.status == "booked":
                counts[record.setter_email] += 1
        order = {candidate: index for index, candidate in enumerate(candidates)}
        return min(candidates, key=lambda candidate: (counts.get(candidate, 0), order[candidate]))

    def _resolve_booking_target(
        self,
        sender_email: str,
        stored_event_type_uri: str | None = None,
    ) -> tuple[str, str | None]:
        sender_candidates = self._booking_sender_candidates(sender_email)
        booking_sender = self._select_distributed_booking_sender(sender_candidates)
        if stored_event_type_uri:
            return booking_sender, stored_event_type_uri
        event_type_uri = self._event_type_uri_for_sender(booking_sender)
        if event_type_uri:
            return booking_sender, event_type_uri
        if len(sender_candidates) > 1:
            for candidate_sender in sender_candidates:
                candidate_event_type_uri = self._event_type_uri_for_sender(candidate_sender)
                if candidate_event_type_uri:
                    return candidate_sender, candidate_event_type_uri
            return booking_sender, None
        for candidate_sender, candidate_event_type_uri in self.settings.calendly_event_type_map.items():
            if candidate_event_type_uri:
                return candidate_sender, candidate_event_type_uri
        return booking_sender, None

    @staticmethod
    def _booking_state_payload(
        *,
        step: str,
        booking_sender: str,
        event_type_uri: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "step": step,
            "booking_sender": booking_sender,
        }
        if event_type_uri:
            payload["event_type_uri"] = event_type_uri
        for key, value in extra.items():
            if value is not None:
                payload[key] = value
        return payload

    async def _refresh_close_snapshot(self, lead: Lead) -> dict[str, Any]:
        close_snapshot = await self.close_client.get_lead(lead.close_lead_id)
        lead.display_name = close_snapshot.get("display_name") or close_snapshot.get("name") or lead.display_name
        lead.primary_email = primary_email_from_close_snapshot(close_snapshot)
        lead.primary_phone = primary_phone_from_close_snapshot(close_snapshot)
        lead.status_label = close_snapshot.get("status_label")
        if self._sales_process_block_reason(close_snapshot, [], activity_since=lead.created_at) is not None:
            lead.in_scope = False
        lead.raw_snapshot = close_snapshot
        lead.updated_at = datetime.now(timezone.utc)
        self.session.add(lead)
        self.session.flush()
        return close_snapshot

    async def _pre_send_gate_live(
        self,
        *,
        lead: Lead,
        context: MessageContext,
        ignore_upcoming_meeting: bool = False,
    ):
        close_snapshot = await self._refresh_close_snapshot(lead)
        activities = await self.close_client.get_recent_activities(lead.close_lead_id, limit=20)
        has_upcoming_meeting = self._has_upcoming_meeting(close_snapshot)
        sales_process_reason = self._sales_process_block_reason(
            close_snapshot,
            activities,
            activity_since=lead.created_at,
        )
        if sales_process_reason:
            return PreSendDecision(allow_send=False, reason=sales_process_reason)
        allow_low_context_resource_opener = bool(
            (context.metadata or {}).get("cold_resource_signup_opener")
        ) and context.touchpoints_count == 0
        return pre_send_gate(
            context=context.model_copy(update={"has_upcoming_meeting": has_upcoming_meeting}),
            fresh_sales_activity=(
                False
                if allow_low_context_resource_opener
                else self._has_fresh_sales_activity(activities)
            ),
            has_upcoming_meeting=(has_upcoming_meeting and not ignore_upcoming_meeting),
        )

    def _incoming_dedupe_key(self, payload: TimelineIncomingPayload) -> str:
        if payload.message_uid:
            return payload.message_uid
        basis = "|".join(
            [
                normalize_phone(payload.phone) or "",
                (payload.text or "").strip().lower(),
                payload.chat_id or "",
            ]
        )
        digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()
        return f"timelines:{digest}"

    def _has_new_inbound_since_last_outbound(self, thread_state: ThreadState) -> bool:
        if not thread_state.last_outbound_at:
            return True
        if not thread_state.last_inbound_at:
            return False
        last_out = thread_state.last_outbound_at
        last_in = thread_state.last_inbound_at
        if last_out.tzinfo is None:
            last_out = last_out.replace(tzinfo=timezone.utc)
        if last_in.tzinfo is None:
            last_in = last_in.replace(tzinfo=timezone.utc)
        return last_in > last_out

    async def _fetch_available_slots(self, event_type_uri: str) -> list[dict[str, str]]:
        """Fetch available Calendly slots for the next 5 business days."""
        now = datetime.now(timezone.utc)
        # Calendly needs clean hour-boundary timestamps
        start = now.strftime("%Y-%m-%dT%H:00:00Z")
        end = (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:00:00Z")
        raw_slots = await self.calendly_client.list_event_type_available_times(
            event_type_uri=event_type_uri,
            start_time=start,
            end_time=end,
        )
        slots = []
        for slot in raw_slots:
            start_time = slot.get("start_time") or ""
            if start_time:
                slots.append({"start_time": start_time, "status": slot.get("status", "available")})
        return [s for s in slots if s["status"] == "available"][:10]

    @staticmethod
    def _normalize_booking_slot_start(value: str | None) -> str | None:
        parsed = parse_datetime(value)
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    async def _fetch_available_slots_for_window(
        self,
        *,
        event_type_uri: str,
        window_start: datetime,
        window_end: datetime,
    ) -> list[dict[str, str]]:
        raw_slots = await self.calendly_client.list_event_type_available_times(
            event_type_uri=event_type_uri,
            start_time=window_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            end_time=window_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        slots: list[dict[str, str]] = []
        for slot in raw_slots:
            start_time = slot.get("start_time") or ""
            if start_time and slot.get("status", "available") == "available":
                slots.append({"start_time": start_time, "status": "available"})
        return slots

    async def _validate_selected_calendly_slot(
        self,
        *,
        event_type_uri: str,
        selected_time: str,
    ) -> tuple[bool, list[dict[str, str]]]:
        from zoneinfo import ZoneInfo

        selected_dt = parse_datetime(selected_time)
        if selected_dt is None:
            return True, []
        if selected_dt.tzinfo is None:
            selected_dt = selected_dt.replace(tzinfo=timezone.utc)

        try:
            available_slots = await self._fetch_available_slots_for_window(
                event_type_uri=event_type_uri,
                window_start=selected_dt - timedelta(hours=12),
                window_end=selected_dt + timedelta(hours=36),
            )
        except Exception:
            return True, []

        normalized_selected = self._normalize_booking_slot_start(selected_time)
        normalized_available = {
            self._normalize_booking_slot_start(slot.get("start_time")): slot
            for slot in available_slots
        }
        if normalized_selected and normalized_selected in normalized_available:
            return True, available_slots

        try:
            booking_tz = ZoneInfo(self.settings.timezone or "Europe/Berlin")
        except Exception:
            booking_tz = timezone.utc
        selected_local_date = selected_dt.astimezone(booking_tz).date()

        same_day_slots: list[dict[str, str]] = []
        for slot in available_slots:
            slot_dt = parse_datetime(slot.get("start_time"))
            if slot_dt is None:
                continue
            if slot_dt.tzinfo is None:
                slot_dt = slot_dt.replace(tzinfo=timezone.utc)
            if slot_dt.astimezone(booking_tz).date() == selected_local_date:
                same_day_slots.append(slot)
        return False, (same_day_slots or available_slots)[:5]

    def _format_slots_for_chat(self, slots: list[dict[str, str]]) -> str:
        """Format Calendly slots as a nice WhatsApp-friendly list."""
        from zoneinfo import ZoneInfo
        berlin = ZoneInfo("Europe/Berlin")
        lines = []
        weekdays_de = {"Monday": "Montag", "Tuesday": "Dienstag", "Wednesday": "Mittwoch",
                       "Thursday": "Donnerstag", "Friday": "Freitag", "Saturday": "Samstag", "Sunday": "Sonntag"}
        for i, slot in enumerate(slots, 1):
            try:
                dt = datetime.fromisoformat(slot["start_time"].replace("Z", "+00:00")).astimezone(berlin)
                day = weekdays_de.get(dt.strftime("%A"), dt.strftime("%A"))
                lines.append(f"{i}. {day}, {dt.strftime('%d.%m.')} um {dt.strftime('%H:%M')} Uhr")
            except Exception:
                continue
        return "\n".join(lines)

    @staticmethod
    def _weekday_preference_from_text(text: str) -> tuple[int, str] | None:
        lowered = (text or "").lower()
        weekdays = {
            "montag": (0, "Montag"),
            "dienstag": (1, "Dienstag"),
            "mittwoch": (2, "Mittwoch"),
            "donnerstag": (3, "Donnerstag"),
            "freitag": (4, "Freitag"),
            "samstag": (5, "Samstag"),
            "sonntag": (6, "Sonntag"),
        }
        for token, preference in weekdays.items():
            if token in lowered:
                return preference
        return None

    @staticmethod
    def _time_window_preference_from_text(text: str) -> str | None:
        lowered = (text or "").lower()
        morning_tokens = ("vormittag", "vormittags", "morgens", "früh", "frueh")
        afternoon_tokens = ("nachmittag", "nachmittags", "abends", "später", "spaeter")
        if any(token in lowered for token in morning_tokens):
            return "morning"
        if any(token in lowered for token in afternoon_tokens):
            return "afternoon"
        return None

    @staticmethod
    def _time_window_label(time_window: str | None) -> str:
        if time_window == "morning":
            return "vormittags"
        if time_window == "afternoon":
            return "nachmittags"
        return ""

    @staticmethod
    def _slot_time_preference_from_text(text: str) -> dict[str, Any] | None:
        lowered = (text or "").lower()
        patterns = (
            ("not_before", r"\bab\s*(\d{1,2})(?::(\d{2}))?\s*(?:uhr)?\b"),
            ("exact", r"\bum\s*(\d{1,2})(?::(\d{2}))?\s*(?:uhr)?\b"),
            ("exact", r"\b(\d{1,2}):(\d{2})\b"),
            ("exact", r"\b(\d{1,2})\s*uhr\b"),
        )
        for mode, pattern in patterns:
            match = re.search(pattern, lowered)
            if not match:
                continue
            try:
                hour = int(match.group(1))
                minute = int(match.group(2)) if (match.lastindex or 0) >= 2 and match.group(2) is not None else None
            except (TypeError, ValueError):
                continue
            if hour < 0 or hour > 23:
                continue
            if minute is not None and (minute < 0 or minute > 59):
                continue
            return {
                "mode": mode,
                "hour": hour,
                "minute": minute,
            }
        return None

    def _relative_date_preference_from_text(self, text: str):
        lowered = (text or "").lower()
        from zoneinfo import ZoneInfo

        try:
            booking_tz = ZoneInfo(self.settings.timezone or "Europe/Berlin")
        except Exception:
            booking_tz = ZoneInfo("Europe/Berlin")
        today = datetime.now(booking_tz).date()

        if "übermorgen" in lowered or "uebermorgen" in lowered:
            return today + timedelta(days=2)
        if re.search(r"\bmorgen\b", lowered):
            return today + timedelta(days=1)
        if re.search(r"\bheute\b", lowered):
            return today
        return None

    def _looks_like_direct_slot_selection(self, text: str) -> bool:
        lowered = (text or "").lower()
        weekday_preference = self._weekday_preference_from_text(text)
        relative_date = self._relative_date_preference_from_text(text)
        time_preference = self._slot_time_preference_from_text(text)
        time_window = self._time_window_preference_from_text(text)
        confirmation_tokens = (
            "passt",
            "geht",
            "ginge",
            "gerne",
            "klar",
            "super",
            "perfekt",
            "sieht gut aus",
            "würde passen",
            "waere gut",
            "wäre gut",
        )
        has_confirmation = any(token in lowered for token in confirmation_tokens)
        if time_preference and (weekday_preference or relative_date):
            return True
        if (weekday_preference or relative_date) and time_window and has_confirmation:
            return True
        if weekday_preference and has_confirmation:
            return True
        return False

    @staticmethod
    def _looks_like_vague_booking_window(text: str) -> bool:
        lowered = (text or "").lower()
        if not lowered:
            return False

        month_pattern = (
            "januar|februar|märz|maerz|april|mai|juni|juli|august|september|oktober|"
            "november|dezember"
        )
        if re.search(rf"\b(?:anfang|mitte|ende)\s+(?:[a-zäöüß]+\s+)?(?:{month_pattern})\b", lowered):
            return True
        if re.search(r"\b(?:anfang|mitte|ende)\s+des\s+monats\b", lowered):
            return True
        if re.search(rf"\b(?:im|ab)\s+(?:{month_pattern})\b", lowered):
            if not re.search(r"\b\d{{1,2}}(?::\d{{2}})?\s*uhr\b", lowered):
                return True
        if any(
            token in lowered
            for token in ("nächste woche", "naechste woche", "übernächste woche", "uebernaechste woche")
        ):
            if not re.search(r"\b(montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag|\d{1,2}(?::\d{2})?\s*uhr)\b", lowered):
                return True
        return False

    @staticmethod
    def _contains_specific_calendar_date(text: str) -> bool:
        lowered = (text or "").lower()
        if not lowered:
            return False
        month_pattern = "januar|februar|märz|maerz|april|mai|juni|juli|august|september|oktober|november|dezember"
        if re.search(r"\b\d{1,2}\.\d{1,2}\.?(?:\d{2,4})?\b", lowered):
            return True
        if re.search(rf"\b\d{{1,2}}\.?\s*(?:{month_pattern})\b", lowered):
            return True
        if re.search(rf"\b(?:{month_pattern})\s+\d{{1,2}}\.?\b", lowered):
            return True
        return False

    def _should_accept_specialist_selected_slot(
        self,
        *,
        incoming_text: str,
        selected_slot_start_time: str | None,
    ) -> bool:
        if not selected_slot_start_time:
            return False
        if self._looks_like_vague_booking_window(incoming_text):
            return False
        if self._looks_like_direct_slot_selection(incoming_text):
            return True
        if self._contains_specific_calendar_date(incoming_text):
            return True
        return False

    @staticmethod
    def _clarifying_booking_window_reply(text: str) -> str:
        lowered = (text or "").lower()
        if "mai" in lowered:
            return (
                "Klar, Mai geht auch. Hast du da schon eher einen konkreten Tag im Kopf "
                "oder eher vormittags/nachmittags? Dann ziehe ich dir passende Slots."
            )
        return (
            "Klar, das passt. Hast du da schon eher einen konkreten Tag im Kopf "
            "oder eher vormittags/nachmittags? Dann ziehe ich dir passende Slots."
        )

    @staticmethod
    def _filter_slots_for_preferences(
        offered_slots: list[dict[str, str]],
        *,
        weekday: int | None = None,
        time_window: str | None = None,
        target_date=None,
        time_mode: str | None = None,
        hour: int | None = None,
        minute: int | None = None,
    ) -> list[dict[str, str]]:
        if weekday is None and not time_window and target_date is None and time_mode is None:
            return offered_slots
        from zoneinfo import ZoneInfo

        berlin = ZoneInfo("Europe/Berlin")
        filtered: list[dict[str, str]] = []
        for slot in offered_slots:
            try:
                dt = datetime.fromisoformat(slot["start_time"].replace("Z", "+00:00")).astimezone(berlin)
            except Exception:
                continue
            if weekday is not None and dt.weekday() != weekday:
                continue
            if target_date is not None and dt.date() != target_date:
                continue
            if time_window == "morning" and dt.hour >= 12:
                continue
            if time_window == "afternoon" and dt.hour < 12:
                continue
            if time_mode == "exact":
                if hour is not None and dt.hour != hour:
                    continue
                if minute is not None and dt.minute != minute:
                    continue
            if time_mode == "not_before" and hour is not None:
                if (dt.hour, dt.minute) < (hour, minute or 0):
                    continue
            filtered.append(slot)
        return filtered

    def _has_google_calendar_credentials(self) -> bool:
        settings = self.settings
        return bool(
            settings.n8n_gcal_booking_webhook_url
            or (settings.gcal_client_id and settings.gcal_client_secret and settings.gcal_refresh_token)
        )

    def _build_direct_booking_datetime_from_text(
        self,
        *,
        incoming_text: str,
        booking_state: dict[str, Any],
    ) -> str | None:
        time_preference = self._slot_time_preference_from_text(incoming_text)
        if not time_preference or time_preference.get("mode") != "exact":
            return None

        from zoneinfo import ZoneInfo

        try:
            booking_tz = ZoneInfo(self.settings.timezone or "Europe/Berlin")
        except Exception:
            booking_tz = ZoneInfo("Europe/Berlin")

        now = datetime.now(booking_tz).replace(second=0, microsecond=0)
        target_date = self._relative_date_preference_from_text(incoming_text)
        weekday_preference = self._weekday_preference_from_text(incoming_text)
        if target_date is None and weekday_preference:
            days_ahead = (weekday_preference[0] - now.weekday()) % 7
            target_date = (now + timedelta(days=days_ahead)).date()
        if target_date is None:
            target_date = booking_state.get("preferred_date")
        if target_date is None:
            return None

        candidate = datetime(
            target_date.year,
            target_date.month,
            target_date.day,
            int(time_preference["hour"]),
            int(time_preference["minute"] or 0),
            tzinfo=booking_tz,
        )
        if candidate <= now and weekday_preference and self._relative_date_preference_from_text(incoming_text) is None:
            candidate = candidate + timedelta(days=7)
        if candidate <= now:
            return None
        return candidate.isoformat()

    async def _resolve_selected_time_from_request(
        self,
        *,
        incoming_text: str,
        booking_state: dict[str, Any],
        event_type_uri: str | None,
    ) -> tuple[str | None, list[dict[str, str]]]:
        offered_slots = booking_state.get("offered_slots", []) or []
        matched_slot = self._match_slot_from_text(incoming_text, offered_slots)
        if matched_slot:
            return matched_slot.get("start_time"), offered_slots

        if not self._looks_like_direct_slot_selection(incoming_text):
            return None, []

        weekday_preference = self._weekday_preference_from_text(incoming_text)
        target_date = self._relative_date_preference_from_text(incoming_text)
        time_window = self._time_window_preference_from_text(incoming_text) or booking_state.get("preferred_time_window")
        time_preference = self._slot_time_preference_from_text(incoming_text)

        matched_slots: list[dict[str, str]] = []
        if event_type_uri:
            try:
                slots = await self._fetch_available_slots(event_type_uri)
            except Exception:
                slots = []
            matched_slots = self._filter_slots_for_preferences(
                slots,
                weekday=weekday_preference[0] if weekday_preference else booking_state.get("preferred_weekday"),
                time_window=time_window,
                target_date=target_date,
                time_mode=time_preference.get("mode") if time_preference else None,
                hour=time_preference.get("hour") if time_preference else None,
                minute=time_preference.get("minute") if time_preference else None,
            )
            if matched_slots and time_preference:
                precise_match = self._match_slot_from_text(incoming_text, matched_slots)
                chosen_slot = precise_match or matched_slots[0]
                return chosen_slot.get("start_time"), matched_slots

        fallback_time = self._build_direct_booking_datetime_from_text(
            incoming_text=incoming_text,
            booking_state=booking_state,
        )
        return fallback_time, matched_slots

    async def _book_selected_slot(
        self,
        *,
        lead: Lead,
        sender: str,
        event_type_uri: str | None,
        selected_time: str,
        booking_email: str,
    ) -> tuple[str | None, dict[str, Any]]:
        booking_errors: list[str] = []
        if event_type_uri:
            try:
                slot_is_available, alternative_slots = await self._validate_selected_calendly_slot(
                    event_type_uri=event_type_uri,
                    selected_time=selected_time,
                )
                if not slot_is_available:
                    return None, {
                        "reason": "calendly_slot_unavailable",
                        "alternative_slots": alternative_slots,
                        "errors": ["Calendly slot is no longer available"],
                    }
            except Exception as availability_exc:
                availability_error = f"Calendly availability check failed: {availability_exc}"
                booking_errors.append(availability_error)
                print(f"CALENDLY_AVAILABILITY_FAILED: {availability_exc}", flush=True)
            try:
                invitee = await self.calendly_client.create_invitee(
                    event_type_uri=event_type_uri,
                    start_time=selected_time,
                    invitee_email=booking_email,
                    invitee_name=lead.display_name,
                    invitee_timezone=self.settings.timezone or "Europe/Berlin",
                )
                return "calendly", invitee
            except Exception as calendly_exc:
                booking_errors.append(str(calendly_exc))
                print(f"CALENDLY_BOOKING_FAILED: {calendly_exc}", flush=True)

        if self._has_google_calendar_credentials():
            try:
                gcal_calendar = self.settings.get_gcal_calendar(sender)
                gcal_result = await self._create_google_calendar_event(
                    summary=self._google_calendar_event_summary(lead),
                    description=self._google_calendar_event_description(),
                    start_time_iso=selected_time,
                    duration_minutes=self.settings.gcal_event_duration_minutes,
                    attendee_email=booking_email,
                    attendee_name=lead.display_name,
                    calendar_email=gcal_calendar,
                )
                return "gcal", gcal_result
            except Exception as gcal_exc:
                booking_errors.append(str(gcal_exc))
                print(f"GCAL_BOOKING_FAILED: {gcal_exc}", flush=True)

        return None, {
            "reason": "booking_unavailable",
            "errors": booking_errors,
        }

    async def _handle_selected_booking_slot(
        self,
        *,
        lead: Lead,
        thread_state: ThreadState,
        close_lead_id: str,
        sender: str,
        event_type_uri: str | None,
        selected_time: str,
        booking_email: str | None,
    ) -> ReviewDecision | None:
        email = (booking_email or "").strip()
        if not email or "@" not in email:
            crm_email = lead.primary_email
            thread_state.extra_state = {
                **thread_state.extra_state,
                "booking": self._booking_state_payload(
                    step="await_email",
                    booking_sender=sender,
                    event_type_uri=event_type_uri,
                    selected_slot=selected_time,
                    crm_email=crm_email,
                ),
            }
            if crm_email:
                final_text = f"Top, den Slot halte ich fest. Die Bestätigung geht an {crm_email} -- passt das so?"
            else:
                final_text = "Top, den Slot halte ich fest. Schick mir kurz deine E-Mail, dann bekommst du die Bestätigung."
            return ReviewDecision(
                approve=True,
                final_text=final_text,
                final_parts=[final_text],
                issues=[],
            )

        booked_via, booking_meta = await self._book_selected_slot(
            lead=lead,
            sender=sender,
            event_type_uri=event_type_uri,
            selected_time=selected_time,
            booking_email=email,
        )
        if booked_via:
            appointment = AppointmentRecord(
                lead_id=lead.id or 0,
                setter_email=sender,
                calendly_event_type_uri=event_type_uri,
                selected_slot_start_at=parse_datetime(selected_time),
                invitee_email=email,
                calendly_invitee_uri=booking_meta.get("resource", {}).get("uri") if booked_via == "calendly" else booking_meta.get("id"),
                status="booked",
                meta=booking_meta,
            )
            self.session.add(appointment)
            self.session.flush()
            thread_state.booked = True
            thread_state.pending_selected_slot = None
            thread_state.extra_state = {
                **thread_state.extra_state,
                "booking": self._booking_state_payload(
                    step="done",
                    booking_sender=sender,
                    event_type_uri=event_type_uri,
                ),
            }
            try:
                await self._note(close_lead_id, f"[PY_SETTER_BOOKED][{booked_via}]")
            except Exception:
                pass
            await self._notify_sales_channel_booking_confirmed(
                lead=lead,
                thread_state=thread_state,
                appointment=appointment,
                booked_via=booked_via,
            )
            final_text = f"Top, Einladung geht an {email} raus."
            return ReviewDecision(
                approve=True,
                final_text=final_text,
                final_parts=[final_text],
                issues=[],
            )

        failure_reason = booking_meta.get("reason") or "booking_unavailable"
        alternative_slots = booking_meta.get("alternative_slots") or []
        failure_errors = [str(error) for error in (booking_meta.get("errors") or []) if error]
        failure_detail = "; ".join(failure_errors)[:180]

        if failure_reason == "calendly_slot_unavailable" and alternative_slots:
            try:
                await self._note(close_lead_id, "[PY_SETTER_BOOKING_FAILED] slot unavailable")
            except Exception:
                pass
            thread_state.pending_selected_slot = None
            thread_state.extra_state = {
                **thread_state.extra_state,
                "booking": self._booking_state_payload(
                    step="await_slot_pick",
                    booking_sender=sender,
                    event_type_uri=event_type_uri,
                    offered_slots=alternative_slots,
                ),
            }
            final_text = (
                "Der genannte Slot ist gerade nicht mehr frei. "
                f"Ich habe aktuell diese Zeiten offen:\n\n{self._format_slots_for_chat(alternative_slots)}\n\n"
                "Welcher passt dir am besten?"
            )
            return ReviewDecision(
                approve=True,
                final_text=final_text,
                final_parts=[final_text],
                issues=[],
            )

        try:
            note_text = "[PY_SETTER_BOOKING_FAILED] "
            if failure_detail:
                note_text += failure_detail
            else:
                note_text += failure_reason
            await self._note(close_lead_id, note_text[:240])
        except Exception:
            pass
        fallback_link = self.settings.get_booking_link(sender)
        if fallback_link:
            if failure_reason == "calendly_slot_unavailable":
                final_text = (
                    "Der genannte Slot ist gerade nicht mehr frei. "
                    f"Nimm bitte kurz diesen Link, dann ist der Termin sicher drin: {fallback_link}"
                )
            else:
                final_text = (
                    "Ich bekomme die direkte Buchung gerade technisch nicht sauber bestätigt. "
                    f"Nimm bitte kurz diesen Link, dann ist der Termin sicher drin: {fallback_link}"
                )
        else:
            final_text = (
                "Ich bekomme die direkte Buchung gerade technisch nicht sauber bestätigt. "
                "Ich prüfe den Termin direkt und melde mich sauber zurück."
            )
        return ReviewDecision(
            approve=True,
            final_text=final_text,
            final_parts=[final_text],
            issues=[],
        )

    async def _prepare_booking_offer_review(
        self,
        *,
        incoming_text: str,
        booking_state: dict[str, Any],
        sender_email: str,
        event_type_uri: str | None,
    ) -> tuple[ReviewDecision | None, dict[str, Any] | None]:
        weekday_preference = self._weekday_preference_from_text(incoming_text)
        preferred_weekday = booking_state.get("preferred_weekday")
        preferred_weekday_label = booking_state.get("preferred_weekday_label")
        if weekday_preference:
            preferred_weekday, preferred_weekday_label = weekday_preference
        time_window = self._time_window_preference_from_text(incoming_text) or booking_state.get("preferred_time_window")

        booking_link = self.settings.get_booking_link(sender_email)
        if event_type_uri:
            try:
                slots = await self._fetch_available_slots(event_type_uri)
            except Exception:
                slots = []
            preferred_slots = self._filter_slots_for_preferences(
                slots,
                weekday=preferred_weekday,
                time_window=time_window,
            )
            if preferred_slots:
                offered_slots = preferred_slots[:5]
                if preferred_weekday_label and time_window:
                    intro = f"Ich habe am {preferred_weekday_label} {self._time_window_label(time_window)} diese Slots frei:"
                elif preferred_weekday_label:
                    intro = f"Ich habe am {preferred_weekday_label} diese Slots frei:"
                elif time_window:
                    intro = f"Ich habe {self._time_window_label(time_window)} diese Slots frei:"
                else:
                    intro = "Hier sind ein paar freie Termine:"
                final_text = f"{intro}\n\n{self._format_slots_for_chat(offered_slots)}\n\nWelcher passt dir am besten?"
                next_state = self._booking_state_payload(
                    step="await_slot_pick",
                    booking_sender=sender_email,
                    event_type_uri=event_type_uri,
                    offered_slots=offered_slots,
                    preferred_weekday=preferred_weekday,
                    preferred_weekday_label=preferred_weekday_label,
                    preferred_time_window=time_window,
                )
                return (
                    ReviewDecision(
                        approve=True,
                        final_text=final_text,
                        final_parts=[final_text],
                        issues=[],
                    ),
                    next_state,
                )

        if not event_type_uri and preferred_weekday_label and not time_window:
            prompt = (
                f"Passt, {preferred_weekday_label} geht klar. Eher vormittags oder nachmittags bei dir? "
                "Dann schaue ich nach einem konkreten Setter-Slot."
            )
            next_state = self._booking_state_payload(
                step="await_slot_preference",
                booking_sender=sender_email,
                event_type_uri=event_type_uri,
                preferred_weekday=preferred_weekday,
                preferred_weekday_label=preferred_weekday_label,
            )
            return (
                ReviewDecision(
                    approve=True,
                    final_text=prompt,
                    final_parts=[prompt],
                    issues=[],
                ),
                next_state,
            )

        if booking_link:
            if preferred_weekday_label and time_window:
                intro = (
                    f"Alles klar, dann such dir hier direkt am besten einen {preferred_weekday_label}-Slot "
                    f"{self._time_window_label(time_window)} aus:"
                )
            elif preferred_weekday_label:
                intro = f"Alles klar, dann such dir hier direkt einen passenden {preferred_weekday_label}-Slot aus:"
            elif time_window:
                intro = (
                    f"Alles klar, dann such dir hier direkt einen passenden Slot "
                    f"{self._time_window_label(time_window)} aus:"
                )
            else:
                intro = "Such dir hier einfach einen Slot aus:"
            final_text = f"{intro} {booking_link}"
            return (
                ReviewDecision(
                    approve=True,
                    final_text=final_text,
                    final_parts=[final_text],
                    issues=[],
                ),
                None,
            )
        return None, None

    @staticmethod
    def _extract_email_from_text(text: str) -> str | None:
        """Try to find an email address in a message text."""
        import re
        match = re.search(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}", text or "")
        return match.group(0) if match else None

    @staticmethod
    def _match_slot_from_text(text: str, offered_slots: list[dict]) -> dict | None:
        """Match a lead's slot selection text against the offered slots.

        Handles: "mittwoch 14 uhr", "der zweite", "nummer 2", "14:00", "Donnerstag", etc.
        """
        if not text or not offered_slots:
            return None
        lower = text.lower().strip()
        from zoneinfo import ZoneInfo
        berlin = ZoneInfo("Europe/Berlin")

        weekdays_de = {
            "montag": 0, "dienstag": 1, "mittwoch": 2, "donnerstag": 3,
            "freitag": 4, "samstag": 5, "sonntag": 6,
        }
        ordinals = {
            "erste": 0, "erster": 0, "1": 0, "nummer 1": 0, "der erste": 0,
            "zweite": 1, "zweiter": 1, "2": 1, "nummer 2": 1, "der zweite": 1,
            "dritte": 2, "dritter": 2, "3": 2, "nummer 3": 2, "der dritte": 2,
            "vierte": 3, "vierter": 3, "4": 3, "nummer 4": 3, "der vierte": 3,
            "fünfte": 4, "fünfter": 4, "5": 4, "nummer 5": 4, "der fünfte": 4,
        }

        # Check ordinal selection ("der zweite", "nummer 2")
        for key, idx in ordinals.items():
            if key in lower and idx < len(offered_slots):
                return offered_slots[idx]

        # Check weekday + optional time match
        matched_day = None
        for day_name, day_num in weekdays_de.items():
            if day_name in lower:
                matched_day = day_num
                break

        # Extract hour from text
        import re
        hour_match = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(?:uhr)?", lower)
        matched_hour = int(hour_match.group(1)) if hour_match else None

        best = None
        for slot in offered_slots:
            try:
                dt = datetime.fromisoformat(slot["start_time"].replace("Z", "+00:00")).astimezone(berlin)
                if matched_day is not None and dt.weekday() != matched_day:
                    continue
                if matched_hour is not None and dt.hour != matched_hour:
                    continue
                best = slot
                break  # First match wins
            except Exception:
                continue

        return best

    @staticmethod
    def _looks_like_booking_email_confirmation_prompt(text: str) -> bool:
        lowered = (text or "").lower()
        if not lowered:
            return False
        prompts = (
            "oder nutzt du gerade eine andere adresse",
            "passt das so",
            "bestätigung geht an",
            "einladung an",
            "schick mir kurz deine e-mail",
        )
        return any(prompt in lowered for prompt in prompts)

    @staticmethod
    def _is_simple_confirmation_reply(text: str) -> bool:
        lowered = re.sub(r"[!?.]", " ", (text or "").lower()).strip()
        if not lowered:
            return False
        compact = " ".join(lowered.split())
        if compact in {
            "ja",
            "jo",
            "jop",
            "jup",
            "yes",
            "ok",
            "okay",
            "passt",
            "passt so",
            "genau",
            "korrekt",
            "richtig",
            "klar",
            "top",
            "perfekt",
            "super",
            "alles klar",
        }:
            return True
        return compact in {"ja passt", "ja passt so", "jo passt", "super passt"}

    def _remember_booking_confirmation_state(
        self,
        *,
        thread_state: ThreadState,
        lead: Lead,
        draft,
        reviewed: ReviewDecision | None,
    ) -> bool:
        if thread_state.booked:
            return False
        booking_state = thread_state.extra_state.get("booking", {})
        if booking_state.get("step") in ("await_email", "await_slot_pick", "done"):
            return False
        selected_slot = (
            getattr(draft, "selected_slot_start_time", None)
            or booking_state.get("selected_slot")
            or thread_state.pending_selected_slot
        )
        if not selected_slot:
            return False
        reply_text = (
            (reviewed.final_text if reviewed else "")
            or getattr(draft, "reply_text", "")
            or ""
        )
        if not self._looks_like_booking_email_confirmation_prompt(reply_text):
            return False
        crm_email = getattr(draft, "booking_email", None) or lead.primary_email or booking_state.get("crm_email")
        thread_state.pending_selected_slot = selected_slot
        thread_state.extra_state = {
            **thread_state.extra_state,
            "booking": self._booking_state_payload(
                step="await_email",
                booking_sender=booking_state.get("booking_sender") or self._sender_for_lead(lead, thread_state),
                event_type_uri=booking_state.get("event_type_uri"),
                selected_slot=selected_slot,
                crm_email=crm_email,
            ),
        }
        return True

    def _should_suppress_post_booking_confirmation_follow_up(
        self,
        *,
        context: MessageContext,
        thread_state: ThreadState,
    ) -> bool:
        if thread_state.booked:
            return False
        if thread_state.extra_state.get("booking", {}).get("step") in ("await_slot_preference", "await_email", "await_slot_pick"):
            return False
        last_inbound = (context.recent_messages[-1] if context.recent_messages else "").strip()
        last_outbound = (context.recent_outbound_texts[-1] if context.recent_outbound_texts else "").strip()
        if not self._is_simple_confirmation_reply(last_inbound):
            return False
        return self._looks_like_booking_email_confirmation_prompt(last_outbound)

    def _next_sequence_stage(self, thread_state: ThreadState) -> str:
        stages = [
            "seed",
            "followup_value",
            "followup_case_study",
            "followup_call_nudge",
            "breakup",
        ]
        index = min(thread_state.touchpoints_count, len(stages) - 1)
        return stages[index]
