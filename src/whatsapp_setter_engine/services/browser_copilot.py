from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import re
from typing import Any

import httpx
from sqlmodel import Session, select

from ..config import Settings
from ..models import (
    BrowserConversation,
    BrowserConversationMessage,
    BrowserPlatform,
    MessageDirection,
    MessageIntent,
)
from ..schemas import (
    BrowserCopilotRunResult,
    BrowserThreadMessagePayload,
    BrowserThreadSnapshot,
    ManagerDecision,
    MessageContext,
    ReviewDecision,
    SpecialistDraft,
)
from .policy import normalize_message_parts, review_message_text
from .system_state import get_browser_copilot_settings


class BrowserCopilotService:
    def __init__(
        self,
        *,
        session: Session,
        settings: Settings,
        close_client,
        agentic,
        browser_client,
    ) -> None:
        self.session = session
        self.settings = settings
        self.close_client = close_client
        self.agentic = agentic
        self.browser_client = browser_client

    async def process_platform_cycle(
        self,
        *,
        platform: str,
        sync_limit: int | None = None,
        respond_limit: int | None = None,
        allow_disabled_reply_run: bool = False,
    ) -> BrowserCopilotRunResult:
        normalized = self._normalize_platform(platform)
        browser_settings = get_browser_copilot_settings(self.session, self.settings)
        platform_settings = self._platform_settings(normalized, browser_settings)
        if not platform_settings.get("enabled") and not allow_disabled_reply_run:
            return BrowserCopilotRunResult(
                platform=normalized,
                reasons=["platform_disabled"],
            )
        if allow_disabled_reply_run:
            platform_settings = {
                **platform_settings,
                "enabled": True,
                "reply_only": True,
                "followups_enabled": False,
                "business_hours_only": True,
            }

        result = BrowserCopilotRunResult(platform=normalized)
        synced_threads, new_messages, sync_reasons = await self.sync_platform_threads(
            platform=normalized,
            limit=sync_limit or self.settings.browser_copilot_max_threads_per_cycle,
            platform_settings=platform_settings,
        )
        result.synced_threads = synced_threads
        result.new_messages = new_messages
        result.reasons.extend(sync_reasons)

        sent_messages, skipped_threads, send_reasons = await self.run_autopilot(
            platform=normalized,
            platform_settings=platform_settings,
            limit=respond_limit or self.settings.browser_copilot_max_threads_per_cycle,
        )
        result.sent_messages = sent_messages
        result.skipped_threads = skipped_threads
        result.reasons.extend(send_reasons)
        return result

    async def sync_platform_threads(
        self,
        *,
        platform: str,
        limit: int,
        platform_settings: dict[str, Any] | None = None,
    ) -> tuple[int, int, list[str]]:
        normalized = self._normalize_platform(platform)
        config = platform_settings or self._platform_settings(
            normalized,
            get_browser_copilot_settings(self.session, self.settings),
        )
        snapshots = await self.browser_client.sync_warm_threads(normalized, limit=limit)
        synced = 0
        new_messages = 0
        reasons: list[str] = []
        now = datetime.now(timezone.utc)

        for snapshot in snapshots:
            conversation = self._get_or_create_conversation(normalized, snapshot.thread_key)
            extra_state = dict(conversation.extra_state or {})
            is_first_sync = not bool(extra_state.get("initialized"))
            conversation.display_name = snapshot.display_name or conversation.display_name
            conversation.thread_url = snapshot.thread_url or conversation.thread_url
            conversation.profile_url = snapshot.profile_url or conversation.profile_url
            conversation.sender_identity = self.settings.browser_copilot_sender_name
            conversation.can_send = bool(snapshot.can_send)
            if is_first_sync:
                conversation.autosend_enabled = bool(config.get("autosend", True))
                conversation.followups_enabled = bool(config.get("followups_enabled", True))

            existing = self.session.exec(
                select(BrowserConversationMessage)
                .where(BrowserConversationMessage.conversation_id == conversation.id)
                .order_by(BrowserConversationMessage.created_at.desc())
                .limit(40)
            ).all()

            added_messages, manual_detected, saw_new_inbound = self._ingest_snapshot_messages(
                conversation=conversation,
                snapshot_messages=snapshot.messages,
                existing_messages=existing,
                now=now,
                is_first_sync=is_first_sync,
            )
            new_messages += added_messages
            conversation.last_synced_at = now
            next_extra_state = {
                **extra_state,
                "initialized": True,
                "autopilot_ready_at": extra_state.get("autopilot_ready_at") or now.isoformat(),
                "platform": normalized,
            }
            if normalized == BrowserPlatform.LINKEDIN.value and (
                self._linkedin_network_connection_signal(snapshot)
                or next_extra_state.get("linkedin_network_connection")
            ):
                next_extra_state["linkedin_network_connection"] = True
                next_extra_state["linkedin_network_connection_at"] = (
                    next_extra_state.get("linkedin_network_connection_at") or now.isoformat()
                )
            conversation.extra_state = next_extra_state
            if manual_detected:
                conversation.handed_off = True
                conversation.extra_state = {
                    **(conversation.extra_state or {}),
                    "manual_handoff_at": now.isoformat(),
                    "manual_handoff_reason": "browser_outbound_detected",
                }
                reasons.append(f"{conversation.thread_key}: manual_handoff_detected")
            if saw_new_inbound:
                conversation.extra_state = {
                    **(conversation.extra_state or {}),
                    "silent_followups": 0,
                }
            await self._notify_sales_channel_browser_booking_signal(
                conversation=conversation,
                messages=sorted(existing, key=lambda item: self._ensure_utc(item.created_at) or now)[-12:],
                source="sync",
            )
            conversation.updated_at = now
            synced += 1

        return synced, new_messages, reasons

    async def run_autopilot(
        self,
        *,
        platform: str,
        platform_settings: dict[str, Any],
        limit: int,
    ) -> tuple[int, int, list[str]]:
        normalized = self._normalize_platform(platform)
        reasons: list[str] = []
        if platform_settings.get("business_hours_only", True) and not self._in_business_hours():
            return 0, 0, ["outside_business_hours"]

        sent_today = self._browser_sent_today(normalized)
        daily_limit = int(platform_settings.get("daily_limit") or 15)
        sent = 0
        skipped = 0
        now = datetime.now(timezone.utc)

        conversations = self.session.exec(
            select(BrowserConversation)
            .where(BrowserConversation.platform == BrowserPlatform(normalized))
            .where(BrowserConversation.archived.is_(False))
            .order_by(BrowserConversation.last_inbound_at.desc(), BrowserConversation.updated_at.desc())
        ).all()

        for conversation in conversations:
            if sent_today + sent >= daily_limit:
                reasons.append(f"{normalized}: daily_limit_reached")
                break

            mode = self._eligible_mode(conversation, platform_settings, now=now)
            if not mode:
                skipped += 1
                continue

            messages = self.session.exec(
                select(BrowserConversationMessage)
                .where(BrowserConversationMessage.conversation_id == conversation.id)
                .order_by(BrowserConversationMessage.created_at.asc())
                .limit(20)
            ).all()
            if not messages and mode != "opener":
                skipped += 1
                reasons.append(f"{conversation.thread_key}: no_messages")
                continue
            if messages and self._is_stop(messages[-1].text):
                conversation.stopped = True
                reasons.append(f"{conversation.thread_key}: stop_detected")
                skipped += 1
                continue

            if mode == "opener":
                specialist, reviewed = self._fallback_linkedin_network_opener(conversation)
            else:
                try:
                    specialist, reviewed = await asyncio.wait_for(
                        self._draft_browser_reply(
                            conversation=conversation,
                            messages=messages,
                            mode=mode,
                        ),
                        timeout=45,
                    )
                except Exception as exc:
                    skipped += 1
                    reasons.append(f"{conversation.thread_key}: llm_error:{str(exc)[:80]}")
                    reasons.append(f"{normalized}: llm_unavailable_stop_cycle")
                    break

            parts = normalize_message_parts(reviewed.final_text, reviewed.final_parts, max_parts=1)
            try:
                for part in parts:
                    await self.browser_client.send_message(
                        normalized,
                        thread_key=self._raw_thread_key(conversation.thread_key),
                        thread_url=conversation.thread_url,
                        text=part,
                    )
                created_at = datetime.now(timezone.utc)
                outbound_message = BrowserConversationMessage(
                    conversation_id=conversation.id or 0,
                    direction=MessageDirection.OUTBOUND,
                    intent=specialist.intent,
                    stage=specialist.stage,
                    sender_identity=self.settings.browser_copilot_sender_name,
                    text=reviewed.final_text,
                    normalized_text=self._normalize_message_text(reviewed.final_text),
                    message_parts=parts,
                    meta={
                        "platform": normalized,
                        "source": "browser_copilot",
                        "mode": mode,
                    },
                    created_at=created_at,
                )
                self.session.add(outbound_message)
                previous_last_outbound = self._ensure_utc(conversation.last_outbound_at)
                conversation.last_outbound_at = created_at
                conversation.last_stage = specialist.stage
                conversation.touchpoints_count += 1
                conversation.last_message_text = reviewed.final_text
                conversation.recent_outbound_texts = [
                    *conversation.recent_outbound_texts[-4:],
                    reviewed.final_text,
                ]
                silent_followups = int(conversation.extra_state.get("silent_followups") or 0)
                last_inbound_at = self._ensure_utc(conversation.last_inbound_at)
                if mode == "follow_up" and previous_last_outbound and last_inbound_at and previous_last_outbound > last_inbound_at:
                    silent_followups += 1
                elif mode == "reply":
                    silent_followups = 0
                conversation.extra_state = {
                    **(conversation.extra_state or {}),
                    "browser_copilot_has_sent": True,
                    "silent_followups": silent_followups,
                }
                await self._notify_sales_channel_browser_booking_signal(
                    conversation=conversation,
                    messages=[*messages, outbound_message],
                    source="autopilot",
                )
                conversation.updated_at = created_at
                sent += 1
            except Exception as exc:
                skipped += 1
                reasons.append(f"{conversation.thread_key}: send_error:{str(exc)[:80]}")

            if sent >= limit:
                break

        return sent, skipped, reasons

    async def send_direct_reply(
        self,
        *,
        conversation_id: int,
    ) -> dict[str, Any]:
        conversation = self.session.get(BrowserConversation, conversation_id)
        if conversation is None:
            raise KeyError(f"Browser conversation {conversation_id} not found")
        if conversation.stopped or conversation.handed_off or conversation.booked or conversation.archived:
            raise RuntimeError("Conversation is not sendable")
        if not conversation.can_send or not conversation.autosend_enabled:
            raise RuntimeError("Conversation autosend is disabled")
        if conversation.last_inbound_at is None:
            raise RuntimeError("Conversation has no inbound message")

        messages = self.session.exec(
            select(BrowserConversationMessage)
            .where(BrowserConversationMessage.conversation_id == conversation_id)
            .order_by(BrowserConversationMessage.created_at.asc())
            .limit(40)
        ).all()
        if not messages:
            raise RuntimeError("Conversation has no messages")
        if self._is_stop(messages[-1].text):
            conversation.stopped = True
            raise RuntimeError("Latest message is a stop signal")

        specialist, reviewed = await self._draft_browser_reply(
            conversation=conversation,
            messages=messages,
            mode="reply",
        )
        parts = normalize_message_parts(reviewed.final_text, reviewed.final_parts, max_parts=1)
        for part in parts:
            await self.browser_client.send_message(
                conversation.platform.value,
                thread_key=self._raw_thread_key(conversation.thread_key),
                thread_url=conversation.thread_url,
                text=part,
            )

        created_at = datetime.now(timezone.utc)
        outbound_message = BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            intent=specialist.intent,
            stage=specialist.stage,
            sender_identity=self.settings.browser_copilot_sender_name,
            text=reviewed.final_text,
            normalized_text=self._normalize_message_text(reviewed.final_text),
            message_parts=parts,
            meta={
                "platform": conversation.platform.value,
                "source": "browser_copilot_direct",
                "mode": "reply",
            },
            created_at=created_at,
        )
        self.session.add(outbound_message)
        conversation.last_outbound_at = created_at
        conversation.last_stage = specialist.stage
        conversation.touchpoints_count += 1
        conversation.last_message_text = reviewed.final_text
        conversation.recent_outbound_texts = [
            *conversation.recent_outbound_texts[-4:],
            reviewed.final_text,
        ]
        conversation.extra_state = {
            **(conversation.extra_state or {}),
            "browser_copilot_has_sent": True,
            "silent_followups": 0,
        }
        await self._notify_sales_channel_browser_booking_signal(
            conversation=conversation,
            messages=[*messages, outbound_message],
            source="direct_reply",
        )
        conversation.updated_at = created_at
        return {
            "conversation_id": conversation_id,
            "status": "sent",
            "message_text": reviewed.final_text,
            "parts": parts,
        }

    async def send_direct_text(
        self,
        *,
        conversation_id: int,
        text: str,
    ) -> dict[str, Any]:
        conversation = self.session.get(BrowserConversation, conversation_id)
        if conversation is None:
            raise KeyError(f"Browser conversation {conversation_id} not found")
        if conversation.stopped or conversation.handed_off or conversation.booked or conversation.archived:
            raise RuntimeError("Conversation is not sendable")
        if not conversation.can_send:
            raise RuntimeError("Conversation cannot be sent to")

        clean_text = (text or "").strip()
        if not clean_text:
            raise RuntimeError("Text is empty")

        parts = normalize_message_parts(clean_text, [clean_text])
        for part in parts:
            await self.browser_client.send_message(
                conversation.platform.value,
                thread_key=self._raw_thread_key(conversation.thread_key),
                thread_url=conversation.thread_url,
                text=part,
            )

        created_at = datetime.now(timezone.utc)
        outbound_message = BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            sender_identity=self.settings.browser_copilot_sender_name,
            text=clean_text,
            normalized_text=self._normalize_message_text(clean_text),
            message_parts=parts,
            meta={
                "platform": conversation.platform.value,
                "source": "browser_copilot_manual_test",
                "mode": "manual_test",
            },
            created_at=created_at,
        )
        self.session.add(outbound_message)
        conversation.last_outbound_at = created_at
        conversation.touchpoints_count += 1
        conversation.last_message_text = clean_text
        conversation.recent_outbound_texts = [
            *conversation.recent_outbound_texts[-4:],
            clean_text,
        ]
        conversation.extra_state = {
            **(conversation.extra_state or {}),
            "browser_copilot_has_sent": True,
            "silent_followups": 0,
        }
        await self._notify_sales_channel_browser_booking_signal(
            conversation=conversation,
            messages=[outbound_message],
            source="direct_text",
        )
        conversation.updated_at = created_at
        return {
            "conversation_id": conversation_id,
            "status": "sent",
            "message_text": clean_text,
            "parts": parts,
        }

    def _get_or_create_conversation(self, platform: str, raw_thread_key: str) -> BrowserConversation:
        thread_key = self._conversation_key(platform, raw_thread_key)
        conversation = self.session.exec(
            select(BrowserConversation).where(BrowserConversation.thread_key == thread_key)
        ).first()
        if conversation:
            return conversation
        conversation = BrowserConversation(
            platform=BrowserPlatform(platform),
            thread_key=thread_key,
            display_name="Thread",
            sender_identity=self.settings.browser_copilot_sender_name,
        )
        self.session.add(conversation)
        self.session.flush()
        return conversation

    def _ingest_snapshot_messages(
        self,
        *,
        conversation: BrowserConversation,
        snapshot_messages: list[BrowserThreadMessagePayload],
        existing_messages: list[BrowserConversationMessage],
        now: datetime,
        is_first_sync: bool,
    ) -> tuple[int, bool, bool]:
        added = 0
        manual_detected = False
        saw_new_inbound = False
        outbound_count = 0 if is_first_sync else conversation.touchpoints_count
        latest_inbound = self._ensure_utc(conversation.last_inbound_at)
        latest_outbound = self._ensure_utc(conversation.last_outbound_at)
        outbound_texts: list[str] = []
        stop_detected = conversation.stopped

        total_messages = len(snapshot_messages)
        for index, snapshot_message in enumerate(snapshot_messages):
            direction = MessageDirection(snapshot_message.direction)
            normalized_text = self._normalize_message_text(snapshot_message.text)
            if not normalized_text:
                continue
            if self._message_exists(existing_messages, direction=direction, normalized_text=normalized_text):
                if direction == MessageDirection.OUTBOUND:
                    outbound_texts.append(snapshot_message.text)
                continue
            if snapshot_message.created_at is not None:
                created_at = self._ensure_utc(snapshot_message.created_at)
            else:
                offset_ms = max(0, total_messages - index - 1)
                created_at = now - timedelta(milliseconds=offset_ms)
            message = BrowserConversationMessage(
                conversation_id=conversation.id or 0,
                external_message_id=snapshot_message.external_message_id,
                direction=direction,
                sender_identity=snapshot_message.author_name,
                text=snapshot_message.text,
                normalized_text=normalized_text,
                message_parts=[snapshot_message.text],
                meta={
                    "platform": conversation.platform.value,
                    "source": "browser_sync",
                    **(snapshot_message.meta or {}),
                },
                created_at=created_at,
            )
            self.session.add(message)
            existing_messages.insert(0, message)
            added += 1

            is_linkedin_connection_system_text = self._is_linkedin_connection_system_text(
                conversation,
                snapshot_message.text,
            )
            if direction == MessageDirection.INBOUND:
                if not is_linkedin_connection_system_text:
                    latest_inbound = max(filter(None, [latest_inbound, created_at]), default=created_at)
                    saw_new_inbound = True
                    if self._is_stop(snapshot_message.text):
                        stop_detected = True
            else:
                latest_outbound = max(filter(None, [latest_outbound, created_at]), default=created_at)
                outbound_texts.append(snapshot_message.text)
                if is_first_sync:
                    outbound_count += 1
                elif not self._is_our_recent_outbound(conversation, snapshot_message.text):
                    manual_detected = True

        conversation.last_inbound_at = latest_inbound
        conversation.last_outbound_at = latest_outbound
        conversation.touchpoints_count = outbound_count
        conversation.recent_outbound_texts = [*conversation.recent_outbound_texts[-5:], *outbound_texts][-5:]
        if snapshot_messages:
            conversation.last_message_text = snapshot_messages[-1].text
        if stop_detected:
            conversation.stopped = True
        return added, manual_detected, saw_new_inbound

    def _message_exists(
        self,
        existing_messages: list[BrowserConversationMessage],
        *,
        direction: MessageDirection,
        normalized_text: str,
    ) -> bool:
        compare_text = (
            self._normalize_outbound_compare_text(normalized_text)
            if direction == MessageDirection.OUTBOUND
            else self._normalize_message_text(normalized_text)
        )
        for existing in existing_messages[:20]:
            if existing.direction != direction:
                continue
            existing_normalized = (
                self._normalize_outbound_compare_text(existing.normalized_text)
                if direction == MessageDirection.OUTBOUND
                else self._normalize_message_text(existing.normalized_text)
            )
            if existing_normalized == compare_text:
                return True
        return False

    def _is_our_recent_outbound(self, conversation: BrowserConversation, text: str) -> bool:
        normalized = self._normalize_outbound_compare_text(text)
        if not normalized:
            return False
        return normalized in {
            candidate
            for candidate in (
                self._normalize_outbound_compare_text(item)
                for item in conversation.recent_outbound_texts[-5:]
            )
            if candidate
        }

    def _build_context(
        self,
        conversation: BrowserConversation,
        messages: list[BrowserConversationMessage],
    ) -> MessageContext:
        recent_messages = [message.text for message in messages[-8:]]
        recent_outbound_texts = [
            message.text
            for message in messages
            if message.direction == MessageDirection.OUTBOUND
        ][-5:]
        channel_display = "LinkedIn" if conversation.platform == BrowserPlatform.LINKEDIN else "Skool"
        return MessageContext(
            lead_id=conversation.id or 0,
            close_lead_id=f"browser:{conversation.platform.value}:{conversation.id or 0}",
            lead_name=conversation.display_name,
            channel=conversation.platform.value,
            sender_email=self.settings.browser_copilot_sender_name,
            external_context_blurb=(
                f"Der Chat läuft auf {channel_display}. "
                f"Antworte natürlich, locker-professionell und wie in einer echten 1:1-Unterhaltung."
            ),
            recent_messages=recent_messages,
            recent_outbound_texts=recent_outbound_texts,
            touchpoints_count=conversation.touchpoints_count,
            booked=conversation.booked,
            stopped=conversation.stopped,
            handoff=conversation.handed_off,
            metadata={
                "channel_display": channel_display,
                "sender_display_name": self.settings.browser_copilot_sender_name,
                "sender_bot_name": self.settings.browser_copilot_sender_name,
                "thread_url": conversation.thread_url,
                "profile_url": conversation.profile_url,
                "platform": conversation.platform.value,
                "conversation_id": conversation.id,
                "browser_extra_state": conversation.extra_state or {},
            },
        )

    async def _draft_browser_reply(
        self,
        *,
        conversation: BrowserConversation,
        messages: list[BrowserConversationMessage],
        mode: str,
    ):
        context = self._build_context(conversation, messages)
        if mode == "opener":
            context.metadata["human_instruction"] = (
                "Das ist die erste kurze LinkedIn-Begrüßung nach einer angenommenen Vernetzung. "
                "Kein Pitch, kein Link, kein Termin-Vorschlag. Begrüße die Person im Netzwerk "
                "und stelle eine natürliche, offene Frage."
            )
        if mode == "follow_up":
            context.metadata["human_instruction"] = (
                "Das ist ein natürlicher Follow-up in einem bereits warmen Chat. "
                "Keine Eröffnungsnachricht und kein harter Pitch."
            )
        manager = await self.agentic.manager(context)
        if mode == "opener" and manager.route != "opener":
            manager = ManagerDecision(
                route="opener",
                objective="Start a short LinkedIn network greeting after an accepted connection.",
                intent=MessageIntent.OPENER,
                stage="network_opener",
                suggested_part_count=1,
            )
        specialist = await self.agentic.specialist(manager.route, context, manager)
        review = await self.agentic.reviewer(context, manager, specialist)
        reviewed = review_message_text(context, specialist, review)
        return specialist, reviewed

    def _fallback_linkedin_network_opener(
        self,
        conversation: BrowserConversation,
    ) -> tuple[SpecialistDraft, ReviewDecision]:
        display_name = (conversation.display_name or "").strip()
        first_name = re.split(r"\s+", display_name)[0].strip(",.!?") if display_name else ""
        greeting = f"Hey {first_name}," if first_name else "Hey,"
        text = (
            f"{greeting} danke fürs Vernetzen. Freut mich, dass wir hier verbunden sind - "
            "woran arbeitest du gerade hauptsächlich?"
        )
        specialist = SpecialistDraft(
            reply_text=text,
            intent=MessageIntent.OPENER,
            stage="network_opener",
            message_parts=[text],
        )
        review = ReviewDecision(
            approve=True,
            final_text=text,
            final_parts=[text],
        )
        return specialist, review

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

    def _detect_browser_booking_signal(
        self,
        conversation: BrowserConversation,
        messages: list[BrowserConversationMessage],
    ) -> dict[str, str] | None:
        recent = [message for message in messages if str(message.text or "").strip()]
        if not recent:
            return None
        extra_state = dict(conversation.extra_state or {})
        booking_state = extra_state.get("booking") if isinstance(extra_state.get("booking"), dict) else {}
        existing_step = str((booking_state or {}).get("step") or "").strip().lower()
        if existing_step in {"booked", "confirmed", "done", "completed"} or conversation.booked:
            return None

        def normalized_text(message: BrowserConversationMessage | None) -> str:
            return self._normalize_message_text(message.text if message else "")

        inbound_messages = [message for message in recent if message.direction == MessageDirection.INBOUND]
        outbound_messages = [message for message in recent if message.direction == MessageDirection.OUTBOUND]
        latest_inbound = inbound_messages[-1] if inbound_messages else None
        latest_outbound = outbound_messages[-1] if outbound_messages else None
        inbound_text = normalized_text(latest_inbound)
        outbound_text = normalized_text(latest_outbound)

        booking_terms = (
            "termin",
            "call",
            "gespraech",
            "gespräch",
            "sprechen",
            "telefon",
            "zoom",
            "meeting",
            "kalender",
            "calendly",
            "slot",
            "uhr",
        )
        positive_terms = (
            "ja",
            "gern",
            "gerne",
            "passt",
            "klingt gut",
            "lass uns",
            "machen wir",
            "koennen wir",
            "können wir",
            "bin offen",
            "interesse",
        )
        slot_selection_terms = (
            "montag",
            "dienstag",
            "mittwoch",
            "donnerstag",
            "freitag",
            "uhr",
            "der erste",
            "der zweite",
            "der dritte",
            "nummer 1",
            "nummer 2",
            "nummer 3",
        )
        outbound_booking_prompt = any(term in outbound_text for term in booking_terms)
        outbound_slot_proposal = outbound_booking_prompt and any(
            term in outbound_text
            for term in ("passt dir", "welcher", "terminvorschlag", "termine", "slots", "calendly", "frei")
        )
        inbound_explicit_booking = any(term in inbound_text for term in booking_terms)
        inbound_positive_after_booking_prompt = outbound_booking_prompt and any(
            term in inbound_text for term in positive_terms
        )
        inbound_slot_selection = outbound_slot_proposal and any(
            term in inbound_text for term in slot_selection_terms
        )

        stage_signal = any(
            term in self._normalize_message_text(conversation.last_stage)
            for term in ("booking", "termin", "appointment", "calendar", "calendly")
        )
        intent_signal = any(message.intent == MessageIntent.BOOKING for message in recent[-3:])

        if inbound_slot_selection:
            signal_message = latest_inbound
            step = "await_email"
            reason = "slot_selection"
        elif inbound_explicit_booking or inbound_positive_after_booking_prompt:
            signal_message = latest_inbound
            step = "await_slot_preference"
            reason = "lead_booking_interest"
        elif outbound_slot_proposal:
            signal_message = latest_outbound
            step = "await_slot_pick"
            reason = "slot_proposal_sent"
        elif intent_signal or stage_signal or existing_step in {"await_slot_preference", "await_slot_pick", "await_email", "offer_slots"}:
            signal_message = recent[-1]
            step = existing_step or "booking_signal"
            reason = "booking_stage"
        else:
            return None

        if signal_message is None:
            return None
        return {
            "step": step,
            "reason": reason,
            "direction": signal_message.direction.value,
            "text": signal_message.text,
            "at": (self._ensure_utc(signal_message.created_at) or datetime.now(timezone.utc)).isoformat(),
        }

    async def _notify_sales_channel_browser_booking_signal(
        self,
        *,
        conversation: BrowserConversation,
        messages: list[BrowserConversationMessage],
        source: str,
    ) -> bool:
        signal = self._detect_browser_booking_signal(conversation, messages)
        if signal is None:
            return False

        extra_state = dict(conversation.extra_state or {})
        booking_state = extra_state.get("booking") if isinstance(extra_state.get("booking"), dict) else {}
        notification_key = hashlib.sha256(
            "|".join(
                [
                    conversation.platform.value,
                    conversation.thread_key,
                    signal["step"],
                    self._normalize_message_text(signal["text"]),
                ]
            ).encode("utf-8")
        ).hexdigest()
        now_iso = datetime.now(timezone.utc).isoformat()
        next_extra_state = {
            **extra_state,
            "booking": {
                **(booking_state or {}),
                "step": signal["step"],
                "source": "browser_copilot",
                "signal_reason": signal["reason"],
                "signal_direction": signal["direction"],
                "signal_text": self._truncate_notification_text(signal["text"], limit=240),
                "signal_at": signal["at"],
                "updated_at": now_iso,
            },
            "last_browser_booking_signal_key": notification_key,
            "last_browser_booking_signal_at": now_iso,
        }
        conversation.extra_state = next_extra_state
        self.session.add(conversation)

        if extra_state.get("last_sales_channel_booking_proposal_key") == notification_key:
            return False

        platform_label = "LinkedIn" if conversation.platform == BrowserPlatform.LINKEDIN else "Skool"
        link = conversation.thread_url or conversation.profile_url or "unbekannt"
        message = "\n".join(
            [
                f"Termin-Signal aus {platform_label}",
                f"Lead: {conversation.display_name}",
                f"Thread: {link}",
                f"Profil: {conversation.profile_url or 'unbekannt'}",
                f"Phase: {signal['step']}",
                f"Quelle: {source}",
                f"Nachricht: \"{self._truncate_notification_text(signal['text'])}\"",
            ]
        )
        try:
            sent = await self._post_google_chat_text(message)
        except Exception as exc:
            conversation.extra_state = {
                **next_extra_state,
                "last_sales_channel_booking_proposal_error": str(exc)[:200],
            }
            self.session.add(conversation)
            print(f"BROWSER_GOOGLE_CHAT_SALES_NOTIFY_FAILED: {conversation.thread_key} {exc}", flush=True)
            return False
        if not sent:
            return False

        conversation.extra_state = {
            **next_extra_state,
            "last_sales_channel_booking_proposal_key": notification_key,
            "last_sales_channel_booking_proposal_at": datetime.now(timezone.utc).isoformat(),
        }
        self.session.add(conversation)
        return True

    def _eligible_mode(
        self,
        conversation: BrowserConversation,
        platform_settings: dict[str, Any],
        *,
        now: datetime,
    ) -> str | None:
        extra_state = dict(conversation.extra_state or {})
        if conversation.stopped or conversation.handed_off or conversation.booked or conversation.archived:
            return None
        if not conversation.can_send or not conversation.autosend_enabled:
            return None
        last_inbound = self._ensure_utc(conversation.last_inbound_at)
        if not last_inbound:
            if self._is_qualified_new_connection_opener(conversation, platform_settings):
                return "opener"
            return None
        if conversation.last_message_text and self._is_stop(conversation.last_message_text):
            return None

        ready_at = self._parse_extra_state_datetime(extra_state.get("autopilot_ready_at"))
        if ready_at is None:
            return None

        reply_only = bool(platform_settings.get("reply_only"))
        last_outbound = self._ensure_utc(conversation.last_outbound_at)
        if last_outbound is None or last_inbound > last_outbound:
            reply_cooldown = timedelta(
                minutes=max(0, int(self.settings.browser_copilot_reply_cooldown_minutes))
            )
            if last_inbound + reply_cooldown > now:
                return None
            return "reply" if last_inbound >= ready_at else None

        if reply_only or not conversation.followups_enabled or not platform_settings.get("followups_enabled", True):
            return None
        if not extra_state.get("browser_copilot_has_sent"):
            return None
        if conversation.last_inbound_at is None:
            return None

        silent_followups = int(extra_state.get("silent_followups") or 0)
        if silent_followups >= 2:
            return None

        followup_after = timedelta(hours=max(1, int(self.settings.browser_copilot_followup_after_hours)))
        if last_outbound + followup_after > now:
            return None
        return "follow_up"

    def _is_qualified_new_connection_opener(
        self,
        conversation: BrowserConversation,
        platform_settings: dict[str, Any],
    ) -> bool:
        if conversation.platform != BrowserPlatform.LINKEDIN:
            return False
        if not platform_settings.get("allow_new_connection_openers"):
            return False
        if self._ensure_utc(conversation.last_outbound_at) is not None:
            return False
        extra_state = dict(conversation.extra_state or {})
        return bool(extra_state.get("linkedin_network_connection"))

    def _linkedin_network_connection_signal(self, snapshot: BrowserThreadSnapshot) -> bool:
        if snapshot.platform != BrowserPlatform.LINKEDIN.value:
            return False
        haystack = " ".join(
            [
                str(snapshot.meta.get("preview_text") or ""),
                *[message.text for message in snapshot.messages[-6:]],
            ]
        ).lower()
        patterns = [
            "accepted your invitation",
            "accepted your connection request",
            "you are now connected",
            "you're now connected",
            "you’re now connected",
            "is now a connection",
            "hat deine einladung angenommen",
            "hat ihre einladung angenommen",
            "ihr seid jetzt vernetzt",
            "sie sind jetzt vernetzt",
        ]
        return any(pattern in haystack for pattern in patterns)

    def _is_linkedin_connection_system_text(self, conversation: BrowserConversation, text: str) -> bool:
        if conversation.platform != BrowserPlatform.LINKEDIN:
            return False
        return self._linkedin_network_connection_signal(
            BrowserThreadSnapshot(
                platform=BrowserPlatform.LINKEDIN.value,
                thread_key=conversation.thread_key,
                display_name=conversation.display_name,
                messages=[
                    BrowserThreadMessagePayload(
                        direction=MessageDirection.INBOUND.value,
                        text=text,
                    )
                ],
            )
        )

    def _browser_sent_today(self, platform: str) -> int:
        start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        messages = self.session.exec(
            select(BrowserConversationMessage)
            .join(BrowserConversation, BrowserConversation.id == BrowserConversationMessage.conversation_id)
            .where(BrowserConversation.platform == BrowserPlatform(platform))
            .where(BrowserConversationMessage.direction == MessageDirection.OUTBOUND)
            .where(BrowserConversationMessage.created_at >= start)
        ).all()
        return sum(
            1
            for message in messages
            if (message.meta or {}).get("source") in {"browser_copilot", "browser_copilot_direct"}
        )

    def _platform_settings(self, platform: str, settings_state: dict[str, Any]) -> dict[str, Any]:
        platform_state = dict((settings_state.get("platforms") or {}).get(platform, {}))
        return {
            "enabled": bool(platform_state.get("enabled", False)),
            "autosend": bool(platform_state.get("autosend", True)),
            "followups_enabled": bool(platform_state.get("followups_enabled", True)),
            "reply_only": bool(platform_state.get("reply_only", False)),
            "daily_limit": int(platform_state.get("daily_limit") or 15),
            "allow_new_connection_openers": bool(platform_state.get("allow_new_connection_openers", False)),
            "business_hours_only": True,
        }

    def _normalize_platform(self, platform: str) -> str:
        normalized = (platform or "").strip().lower()
        if normalized not in {BrowserPlatform.LINKEDIN.value, BrowserPlatform.SKOOL.value}:
            raise KeyError(f"Unsupported browser copilot platform: {platform}")
        return normalized

    def _conversation_key(self, platform: str, raw_thread_key: str) -> str:
        return f"{platform}:{raw_thread_key}"

    def _raw_thread_key(self, stored_thread_key: str) -> str:
        return stored_thread_key.split(":", 1)[1] if ":" in stored_thread_key else stored_thread_key

    def _is_stop(self, text: str) -> bool:
        lower = self._normalize_message_text(text)
        return any(
            term in lower
            for term in ("stop", "kein interesse", "nicht interessiert", "abmelden", "lass mich in ruhe", "bitte nicht mehr")
        )

    def _normalize_message_text(self, text: str | None) -> str:
        return " ".join((text or "").split()).strip().lower()

    def _normalize_outbound_compare_text(self, text: str | None) -> str:
        normalized = self._normalize_message_text(text)
        if not normalized:
            return ""

        time_pattern = r"\d{1,2}:\d{2}(?:\s?[ap]m)?"
        sender_names = {
            self._normalize_message_text(self.settings.browser_copilot_sender_name),
            "you",
            "du",
        }
        for sender_name in (name for name in sender_names if name):
            normalized = re.sub(
                rf"^{re.escape(sender_name)}\s+{time_pattern}\s+",
                "",
                normalized,
            )
        normalized = re.sub(r"^(?:am|pm)\s+", "", normalized)
        return normalized.strip()

    def _parse_extra_state_datetime(self, value: Any) -> datetime | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    def _ensure_utc(self, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _in_business_hours(self) -> bool:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(self.settings.timezone or "Europe/Berlin")
        now = datetime.now(tz)
        return self.settings.outbound_business_hours_start <= now.hour < self.settings.outbound_business_hours_end
