from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from .clients import CloseClient, GoogleCalendarClient
from .config import Settings
from .models import NoShowRecord, NoShowStatus

logger = logging.getLogger(__name__)


@dataclass
class OwnerConfig:
    display_name: str
    sender_name: str
    sender_email: str
    sender_account_id: str


@dataclass
class NoShowEvent:
    meeting_id: str
    lead_id: str
    title: str
    user_id: str | None
    user_name: str | None
    calendar_id: str | None
    starts_at: datetime | None
    ends_at: datetime | None
    trigger_reason: str
    reason: str
    source: str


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


def task_text_title(raw: str) -> str:
    for line in str(raw or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned
    return ""


def parse_task_text(raw: str) -> tuple[str, dict[str, str]]:
    lines = [line.strip() for line in str(raw or "").splitlines() if line.strip()]
    title = lines[0] if lines else ""
    meta: dict[str, str] = {}
    for line in lines[1:]:
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        meta[key.strip()] = value.strip()
    return title, meta


def build_marker(meeting_id: str) -> str:
    return f"[NOSHOW_AUTOMATION:{meeting_id}]"


def build_release_marker(meeting_id: str) -> str:
    return f"[NOSHOW_AUTOMATION_RELEASED:{meeting_id}]"


def build_task_dedup_key(meeting_id: str) -> str:
    return f"noshow-automation:{meeting_id}"


def build_note_html(*, title: str, body_lines: list[str]) -> str:
    lines = [f"<p>{html.escape(title)}</p>"]
    for line in body_lines:
        lines.append(f"<p>{html.escape(line)}</p>")
    return "<body>" + "".join(lines) + "</body>"


class NoShowService:
    MEETING_FIELDS = (
        "id,title,status,outcome_id,starts_at,ends_at,date_updated,user_id,"
        "lead_id,attendees,conference_links,attached_call_ids"
    )
    OUTCOME_FIELDS = "id,title,starts_at,ends_at,date_updated,user_id,lead_id,attendees,outcome_id"

    def __init__(
        self,
        *,
        settings: Settings,
        session: Session,
        close_client: CloseClient,
        gcal_client: GoogleCalendarClient,
    ) -> None:
        self.settings = settings
        self.session = session
        self.close_client = close_client
        self.gcal_client = gcal_client

    def sync(self, *, dry_run: bool = False, limit: int | None = None) -> dict[str, Any]:
        detect = self.detect(dry_run=dry_run, limit=limit)
        release = self.release(dry_run=dry_run)
        return {"detect": detect, "release": release}

    def detect(self, *, dry_run: bool = False, limit: int | None = None) -> dict[str, Any]:
        users = self.close_client.list_users()
        summary = {
            "scanned": 0,
            "task_created": 0,
            "imported_existing": 0,
            "duplicates_closed": 0,
            "skipped": 0,
            "failed": 0,
        }
        seen: set[str] = set()
        for event in self._iter_detection_events():
            if event.meeting_id in seen:
                continue
            seen.add(event.meeting_id)
            if limit is not None and summary["scanned"] >= limit:
                break
            summary["scanned"] += 1
            try:
                lead = self.close_client.get_lead(event.lead_id)
                record = self._get_or_create_record(event)
                imported, duplicates_closed = self._adopt_existing_tasks(
                    record=record,
                    lead=lead,
                    dry_run=dry_run,
                )
                summary["imported_existing"] += int(imported)
                summary["duplicates_closed"] += duplicates_closed
                if record.automation_task_id:
                    self._update_record_fields(record, event, lead=lead)
                    self.session.add(record)
                    self.session.commit()
                    summary["skipped"] += 1
                    continue

                context = self._build_context(event=event, lead=lead, users=users)
                self._update_record_fields(record, event, lead=lead, context=context)

                if dry_run:
                    summary["task_created"] += 1
                    continue

                if context["should_set_lead_owner"]:
                    self.close_client.update_lead_custom_field(
                        event.lead_id,
                        self.settings.close_no_show_lead_owner_cf_id,
                        context["owner_user_id"],
                    )
                task = self.close_client.create_task(
                    lead_id=event.lead_id,
                    text=context["automation_task_text"],
                    assigned_to=context["task_assigned_to"],
                    deduplication_key=build_task_dedup_key(event.meeting_id),
                )
                record.automation_task_id = str(task.get("id") or "")
                if not record.created_note_saved:
                    self.close_client.add_note_html(event.lead_id, context["created_note_html"])
                    record.created_note_saved = True
                self.session.add(record)
                self.session.commit()
                summary["task_created"] += 1
            except Exception as exc:  # noqa: BLE001
                logger.exception("No-show detect failed for meeting %s", event.meeting_id)
                record = self.session.exec(
                    select(NoShowRecord).where(NoShowRecord.meeting_id == event.meeting_id)
                ).first()
                if record:
                    record.status = NoShowStatus.FAILED
                    record.skip_reason = str(exc)
                    record.last_evaluated_at = datetime.now(UTC)
                    record.updated_at = datetime.now(UTC)
                    self.session.add(record)
                    self.session.commit()
                summary["failed"] += 1
        return summary

    def release(self, *, dry_run: bool = False) -> dict[str, Any]:
        users = self.close_client.list_users()
        summary = {"queued": 0, "released": 0, "waiting": 0, "failed": 0}
        records = self.session.exec(
            select(NoShowRecord).where(NoShowRecord.status == NoShowStatus.PENDING_RELEASE)
        ).all()
        for record in records:
            if not record.automation_task_id:
                continue
            summary["queued"] += 1
            try:
                task = self.close_client.get_task(record.automation_task_id)
                if not self._is_release_ready_automation_task(task=task, record=record):
                    summary["waiting"] += 1
                    continue
                lead = self.close_client.get_lead(record.lead_id)
                context = self._build_context(
                    event=NoShowEvent(
                        meeting_id=record.meeting_id,
                        lead_id=record.lead_id,
                        title=record.title or "Meeting",
                        user_id=record.user_id,
                        user_name=record.user_name,
                        calendar_id=record.calendar_id,
                        starts_at=record.starts_at,
                        ends_at=record.ends_at,
                        trigger_reason=record.trigger_reason or "",
                        reason=record.reason or "",
                        source=record.source or "imported",
                    ),
                    lead=lead,
                    users=users,
                    task_assigned_to=str(task.get("assigned_to") or "") or None,
                )
                if dry_run:
                    summary["released"] += 1
                    continue

                self.close_client.update_meeting_outcome(
                    record.meeting_id,
                    self.settings.close_no_show_outcome_id,
                )

                if not record.release_task_id:
                    release_task = self.close_client.create_task(
                        lead_id=record.lead_id,
                        text=self.settings.close_no_show_release_task_text,
                        assigned_to=context["task_assigned_to"],
                    )
                    record.release_task_id = str(release_task.get("id") or "")

                active_subs = self.close_client.list_sequence_subscriptions(
                    lead_id=record.lead_id,
                    sequence_id=self.settings.close_no_show_sequence_id,
                )
                recent_emails = self.close_client.list_recent_emails(record.lead_id)
                if self._should_start_sequence(
                    lead=lead,
                    record=record,
                    active_subs=active_subs,
                    recent_emails=recent_emails,
                    context=context,
                ):
                    self.close_client.start_sequence(
                        contact_id=context["contact_id"],
                        sequence_id=self.settings.close_no_show_sequence_id,
                        contact_email=context["contact_email"],
                        sender_name=context["sender_name"],
                        sender_email=context["sender_email"],
                        sender_account_id=context["sender_account_id"],
                    )

                if not record.release_note_saved:
                    self.close_client.add_note_html(
                        record.lead_id,
                        build_note_html(
                            title="NoShow Automation freigegeben.",
                            body_lines=[
                                f"Meeting: {record.meeting_id}",
                                f"Marker: {build_release_marker(record.meeting_id)}",
                            ],
                        ),
                    )
                    record.release_note_saved = True

                record.owner_user_id = context["owner_user_id"]
                record.owner_name = context["owner_name"]
                record.sender_name = context["sender_name"]
                record.sender_email = context["sender_email"]
                record.sender_account_id = context["sender_account_id"]
                record.contact_id = context["contact_id"]
                record.contact_email = context["contact_email"]
                record.contact_phone = context["contact_phone"]
                record.status = NoShowStatus.RELEASED
                record.released_at = datetime.now(UTC)
                record.last_evaluated_at = datetime.now(UTC)
                record.updated_at = datetime.now(UTC)
                self.session.add(record)
                self.session.commit()
                summary["released"] += 1
            except Exception as exc:  # noqa: BLE001
                logger.exception("No-show release failed for meeting %s", record.meeting_id)
                record.status = NoShowStatus.FAILED
                record.skip_reason = str(exc)
                record.last_evaluated_at = datetime.now(UTC)
                record.updated_at = datetime.now(UTC)
                self.session.add(record)
                self.session.commit()
                summary["failed"] += 1
        return summary

    def _is_release_ready_automation_task(
        self,
        *,
        task: dict[str, Any],
        record: NoShowRecord,
    ) -> bool:
        if task.get("is_complete") is not True:
            return False
        title, meta = parse_task_text(task.get("text") or "")
        if title != "NoShow Automation":
            logger.warning(
                "Blocking no-show release for meeting %s because completed task %s is %r",
                record.meeting_id,
                task.get("id"),
                title,
            )
            return False
        if meta.get("meeting_id") != record.meeting_id:
            logger.warning(
                "Blocking no-show release for meeting %s because task %s belongs to %s",
                record.meeting_id,
                task.get("id"),
                meta.get("meeting_id"),
            )
            return False
        return True

    def cleanup_duplicates(self, *, lead_id: str, dry_run: bool = False) -> dict[str, Any]:
        users = self.close_client.list_users()
        lead = self.close_client.get_lead(lead_id)
        tasks = list(lead.get("tasks") or []) or self.close_client.list_tasks(lead_id)
        groups: dict[str, list[dict[str, Any]]] = {}
        for task in tasks:
            title, meta = parse_task_text(task.get("text") or "")
            meeting_id = meta.get("meeting_id")
            if title != "NoShow Automation" or not meeting_id:
                continue
            groups.setdefault(meeting_id, []).append(task)

        summary = {"meetings": 0, "kept": 0, "closed_duplicates": 0, "imported": 0}
        for meeting_id, grouped_tasks in groups.items():
            summary["meetings"] += 1
            ordered = sorted(
                grouped_tasks,
                key=lambda task: parse_datetime(task.get("date_created")) or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )
            keep = ordered[0]
            duplicates = [task for task in ordered[1:] if task.get("is_complete") is not True]
            title, meta = parse_task_text(keep.get("text") or "")
            event = NoShowEvent(
                meeting_id=meeting_id,
                lead_id=lead_id,
                title=title or "Meeting",
                user_id=None,
                user_name=None,
                calendar_id=None,
                starts_at=parse_datetime(meta.get("starts_at")),
                ends_at=parse_datetime(meta.get("ends_at")),
                trigger_reason=meta.get("trigger_reason") or "imported_existing_task",
                reason=meta.get("reason") or "Importiert aus bestehendem Close-Task",
                source="cleanup",
            )
            record = self._get_or_create_record(event)
            context = self._build_context(event=event, lead=lead, users=users, task_assigned_to=keep.get("assigned_to"))
            self._update_record_fields(record, event, lead=lead, context=context)
            record.automation_task_id = str(keep.get("id") or "")
            self.session.add(record)
            if not dry_run:
                self.session.commit()
            summary["kept"] += 1
            summary["imported"] += 1
            for duplicate in duplicates:
                if dry_run:
                    summary["closed_duplicates"] += 1
                    continue
                self.close_client.update_task(str(duplicate.get("id") or ""), {"is_complete": True})
                summary["closed_duplicates"] += 1
        if not dry_run:
            self.session.commit()
        return summary

    def _iter_detection_events(self) -> list[NoShowEvent]:
        events: dict[str, NoShowEvent] = {}
        for event in self._iter_open_meeting_events():
            events.setdefault(event.meeting_id, event)
        for event in self._iter_existing_outcome_events():
            events.setdefault(event.meeting_id, event)
        return list(events.values())

    def _iter_open_meeting_events(self) -> list[NoShowEvent]:
        results: list[NoShowEvent] = []
        local_today = datetime.now(ZoneInfo(self.settings.timezone)).date().isoformat()
        for user_id, cfg in self.settings.setter_map.items():
            for page in range(self.settings.close_no_show_fetch_max_pages):
                skip = page * self.settings.close_no_show_fetch_page_size
                meetings = self.close_client.list_meetings(
                    user_id=user_id,
                    skip=skip,
                    limit=self.settings.close_no_show_fetch_page_size,
                    order_by="-starts_at",
                    fields=self.MEETING_FIELDS,
                )
                if not meetings:
                    break
                for meeting in meetings:
                    if meeting.get("outcome_id"):
                        continue
                    lead_id = str(meeting.get("lead_id") or "")
                    if not lead_id:
                        continue
                    ends_at = parse_datetime(meeting.get("ends_at"))
                    if not ends_at or ends_at.astimezone(ZoneInfo(self.settings.timezone)).date().isoformat() != local_today:
                        continue
                    external_attendees = [a for a in (meeting.get("attendees") or []) if not a.get("user_id")]
                    if not external_attendees:
                        continue
                    event = self._match_calendar_no_show(meeting=meeting, calendar_id=str(cfg.get("calendar_id") or ""))
                    if event:
                        results.append(
                            NoShowEvent(
                                meeting_id=str(meeting.get("id") or ""),
                                lead_id=lead_id,
                                title=str(meeting.get("title") or "Meeting"),
                                user_id=str(meeting.get("user_id") or "") or None,
                                user_name=str(cfg.get("name") or "") or None,
                                calendar_id=str(cfg.get("calendar_id") or "") or None,
                                starts_at=parse_datetime(meeting.get("starts_at")),
                                ends_at=ends_at,
                                trigger_reason=event["trigger_reason"],
                                reason=event["reason"],
                                source="calendar",
                            )
                        )
                if len(meetings) < self.settings.close_no_show_fetch_page_size:
                    break
        return results

    def _iter_existing_outcome_events(self) -> list[NoShowEvent]:
        results: list[NoShowEvent] = []
        local_today = datetime.now(ZoneInfo(self.settings.timezone)).date().isoformat()
        now = datetime.now(UTC)
        for user_id, cfg in self.settings.setter_map.items():
            for page in range(self.settings.close_no_show_fetch_max_pages):
                skip = page * self.settings.close_no_show_fetch_page_size
                meetings = self.close_client.list_meetings(
                    user_id=user_id,
                    skip=skip,
                    limit=self.settings.close_no_show_fetch_page_size,
                    order_by="-date_updated",
                    fields=self.OUTCOME_FIELDS,
                    outcome_id=self.settings.close_no_show_outcome_id,
                )
                if not meetings:
                    break
                for meeting in meetings:
                    lead_id = str(meeting.get("lead_id") or "")
                    ends_at = parse_datetime(meeting.get("ends_at"))
                    if not lead_id or not ends_at or ends_at > now:
                        continue
                    if ends_at.astimezone(ZoneInfo(self.settings.timezone)).date().isoformat() != local_today:
                        continue
                    external_attendees = [a for a in (meeting.get("attendees") or []) if not a.get("user_id") and a.get("email")]
                    if not external_attendees:
                        continue
                    results.append(
                        NoShowEvent(
                            meeting_id=str(meeting.get("id") or ""),
                            lead_id=lead_id,
                            title=str(meeting.get("title") or "Meeting"),
                            user_id=str(meeting.get("user_id") or "") or None,
                            user_name=str(cfg.get("name") or "") or None,
                            calendar_id=str(cfg.get("calendar_id") or "") or None,
                            starts_at=parse_datetime(meeting.get("starts_at")),
                            ends_at=ends_at,
                            trigger_reason="meeting_outcome_no_show_scan",
                            reason="Outcome No Show vorhanden",
                            source="outcome",
                        )
                    )
                if len(meetings) < self.settings.close_no_show_fetch_page_size:
                    break
        return results

    def _match_calendar_no_show(self, *, meeting: dict[str, Any], calendar_id: str) -> dict[str, str] | None:
        starts_at = parse_datetime(meeting.get("starts_at"))
        ends_at = parse_datetime(meeting.get("ends_at"))
        if not starts_at or not ends_at or not calendar_id:
            return None
        external_emails = {
            str(attendee.get("email") or "").strip().lower()
            for attendee in (meeting.get("attendees") or [])
            if not attendee.get("user_id") and attendee.get("email")
        }
        if not external_emails:
            return None
        meet_url = None
        for link in meeting.get("conference_links") or []:
            if link.get("type") == "GOOGLE_MEET" and link.get("url"):
                meet_url = str(link.get("url"))
                break
        window = timedelta(minutes=self.settings.close_no_show_calendar_window_minutes)
        events = self.gcal_client.list_events(
            calendar_id=calendar_id,
            time_min=(starts_at - window).isoformat(),
            time_max=(ends_at + window).isoformat(),
        )
        best: dict[str, Any] | None = None
        for event in events:
            status = str(event.get("status") or "").lower()
            organizer = normalize_email((event.get("organizer") or {}).get("email"))
            if organizer and organizer != normalize_email(calendar_id):
                continue
            ev_start = parse_datetime((event.get("start") or {}).get("dateTime") or (event.get("start") or {}).get("date"))
            ev_end = parse_datetime((event.get("end") or {}).get("dateTime") or (event.get("end") or {}).get("date"))
            if not ev_start:
                continue
            if not ev_end:
                ev_end = ev_start + timedelta(minutes=30)
            overlap = min(ends_at, ev_end) - max(starts_at, ev_start)
            overlap_seconds = overlap.total_seconds()
            start_diff_minutes = abs((ev_start - starts_at).total_seconds()) / 60
            attendees = event.get("attendees") or []
            matching = [
                attendee
                for attendee in attendees
                if normalize_email(attendee.get("email")) in external_emails
            ]
            link_match = bool(meet_url and event.get("hangoutLink") and meet_url == event.get("hangoutLink"))
            if not link_match and not matching:
                continue
            if status != "cancelled" and overlap_seconds < 5 * 60:
                continue
            if start_diff_minutes > 180 and not link_match:
                continue
            declined = next(
                (
                    attendee
                    for attendee in matching
                    if str(attendee.get("responseStatus") or "").lower() == "declined"
                ),
                None,
            )
            score = (200 if link_match else 0) + len(matching) * 50 - start_diff_minutes + max(overlap_seconds / 60, 0)
            candidate = {
                "score": score,
                "status": status or "confirmed",
                "declined_email": declined.get("email") if declined else None,
            }
            if best is None or candidate["score"] > best["score"]:
                best = candidate
        if not best:
            return None
        if best["status"] == "cancelled":
            return {
                "trigger_reason": "calendar_cancelled_no_show",
                "reason": "Google Kalender: Termin wurde abgesagt",
            }
        if best["declined_email"]:
            return {
                "trigger_reason": "calendar_declined_no_show",
                "reason": f"Google Kalender: Teilnehmer hat abgesagt ({best['declined_email']})",
            }
        return None

    def _build_context(
        self,
        *,
        event: NoShowEvent,
        lead: dict[str, Any],
        users: list[dict[str, Any]],
        task_assigned_to: str | None = None,
    ) -> dict[str, Any]:
        lead_owner_id = (lead.get("custom") or {}).get(self.settings.close_no_show_lead_owner_cf_id) or None
        fallback_owner = self._find_user_by_email(users, self.settings.close_no_show_fallback_owner_email)
        resolved_owner = (
            self._find_user_by_id(users, lead_owner_id)
            or self._find_user_by_id(users, task_assigned_to or event.user_id)
            or self._find_user_by_id(users, lead.get("created_by"))
            or fallback_owner
        )
        owner_email = normalize_email((resolved_owner or {}).get("email")) or self.settings.close_no_show_fallback_owner_email
        owner_cfg = self._owner_cfg(owner_email)

        contact = self._pick_primary_contact(lead.get("contacts") or [])
        contact_id = str(contact.get("id") or "") or None
        contact_email = self._pick_email(contact)
        contact_phone = self._pick_phone(contact)
        resolved_owner_id = str((resolved_owner or {}).get("id") or "") or None

        task_lines = [
            "NoShow Automation",
            f"meeting_id={event.meeting_id}",
            f"trigger_reason={event.trigger_reason}",
            f"reason={event.reason}",
            f"starts_at={(event.starts_at.isoformat() if event.starts_at else '')}",
            f"ends_at={(event.ends_at.isoformat() if event.ends_at else '')}",
        ]
        return {
            "owner_user_id": resolved_owner_id,
            "owner_name": owner_cfg.display_name,
            "sender_name": owner_cfg.sender_name,
            "sender_email": owner_cfg.sender_email,
            "sender_account_id": owner_cfg.sender_account_id,
            "task_assigned_to": resolved_owner_id,
            "contact_id": contact_id,
            "contact_email": contact_email,
            "contact_phone": contact_phone,
            "should_set_lead_owner": bool(not lead_owner_id and resolved_owner_id),
            "automation_task_text": "\n".join(task_lines),
            "created_note_html": build_note_html(
                title="NoShow Automation Task erstellt.",
                body_lines=[
                    f"Meeting: {event.title or '-'}",
                    f"Grund: {event.reason}",
                    f"Marker: {build_marker(event.meeting_id)}",
                ],
            ),
        }

    def _should_start_sequence(
        self,
        *,
        lead: dict[str, Any],
        record: NoShowRecord,
        active_subs: list[dict[str, Any]],
        recent_emails: list[dict[str, Any]],
        context: dict[str, Any],
    ) -> bool:
        if active_subs:
            return False
        if not context["contact_id"] or not context["contact_email"]:
            return False
        if not context["sender_account_id"]:
            return False
        meeting_start = record.starts_at
        cutoff = datetime.now(UTC) - timedelta(hours=self.settings.close_no_show_recent_email_window_hours)
        for email in recent_emails:
            if str(email.get("direction") or "").lower() != "outgoing":
                continue
            sent_at = parse_datetime(email.get("date_sent") or email.get("date_created") or email.get("date_updated"))
            if not sent_at or sent_at < cutoff:
                continue
            if meeting_start and sent_at < meeting_start:
                continue
            return False
        return True

    def _adopt_existing_tasks(
        self,
        *,
        record: NoShowRecord,
        lead: dict[str, Any] | None = None,
        dry_run: bool,
    ) -> tuple[bool, int]:
        tasks = list((lead or {}).get("tasks") or []) or self.close_client.list_tasks(record.lead_id)
        matching = self._matching_automation_tasks(tasks, record.meeting_id)
        if not matching:
            return False, 0
        duplicates_closed = 0
        keep = matching[0]
        for duplicate in matching[1:]:
            if duplicate.get("is_complete") is True:
                continue
            duplicates_closed += 1
            if not dry_run:
                self.close_client.update_task(str(duplicate.get("id") or ""), {"is_complete": True})
        record.automation_task_id = str(keep.get("id") or "")
        record.status = NoShowStatus.PENDING_RELEASE
        record.last_evaluated_at = datetime.now(UTC)
        record.updated_at = datetime.now(UTC)
        return True, duplicates_closed

    def _matching_automation_tasks(
        self,
        tasks: list[dict[str, Any]],
        meeting_id: str,
    ) -> list[dict[str, Any]]:
        matching = []
        for task in tasks:
            title, meta = parse_task_text(task.get("text") or "")
            if title != "NoShow Automation":
                continue
            if meta.get("meeting_id") != meeting_id:
                continue
            matching.append(task)
        return sorted(
            matching,
            key=lambda task: parse_datetime(task.get("date_created")) or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )

    def _update_record_fields(
        self,
        record: NoShowRecord,
        event: NoShowEvent,
        *,
        lead: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> None:
        record.lead_id = event.lead_id
        record.lead_name = str((lead or {}).get("display_name") or record.lead_name or "") or None
        record.title = event.title
        record.user_id = event.user_id
        record.user_name = event.user_name
        record.calendar_id = event.calendar_id
        record.starts_at = event.starts_at
        record.ends_at = event.ends_at
        record.trigger_reason = event.trigger_reason
        record.reason = event.reason
        record.source = event.source
        record.last_evaluated_at = datetime.now(UTC)
        record.updated_at = datetime.now(UTC)
        if context:
            record.owner_user_id = context["owner_user_id"]
            record.owner_name = context["owner_name"]
            record.sender_name = context["sender_name"]
            record.sender_email = context["sender_email"]
            record.sender_account_id = context["sender_account_id"]
            record.contact_id = context["contact_id"]
            record.contact_email = context["contact_email"]
            record.contact_phone = context["contact_phone"]
        record.meta = {
            "trigger_reason": event.trigger_reason,
            "reason": event.reason,
            "source": event.source,
        }

    def _get_or_create_record(self, event: NoShowEvent) -> NoShowRecord:
        record = self.session.exec(
            select(NoShowRecord).where(NoShowRecord.meeting_id == event.meeting_id)
        ).first()
        if record:
            return record
        record = NoShowRecord(
            meeting_id=event.meeting_id,
            lead_id=event.lead_id,
            lead_name=None,
        )
        self.session.add(record)
        self.session.flush()
        return record

    def _pick_primary_contact(self, contacts: list[dict[str, Any]]) -> dict[str, Any]:
        if not contacts:
            return {}
        for contact in contacts:
            emails = contact.get("emails") or []
            if any(entry.get("email") for entry in emails):
                return contact
        return contacts[0]

    def _pick_email(self, contact: dict[str, Any]) -> str | None:
        for entry in contact.get("emails") or []:
            if str(entry.get("type") or "").lower() == "office" and entry.get("email"):
                return normalize_email(entry.get("email"))
        for entry in contact.get("emails") or []:
            if entry.get("email"):
                return normalize_email(entry.get("email"))
        return None

    def _pick_phone(self, contact: dict[str, Any]) -> str | None:
        for entry in contact.get("phones") or []:
            if str(entry.get("type") or "").lower() == "mobile":
                return normalize_phone(entry.get("phone") or entry.get("phone_formatted"))
        for entry in contact.get("phones") or []:
            phone = normalize_phone(entry.get("phone") or entry.get("phone_formatted"))
            if phone:
                return phone
        return None

    def _find_user_by_id(self, users: list[dict[str, Any]], user_id: str | None) -> dict[str, Any] | None:
        if not user_id:
            return None
        return next((user for user in users if user.get("id") == user_id), None)

    def _find_user_by_email(self, users: list[dict[str, Any]], email: str | None) -> dict[str, Any] | None:
        normalized = normalize_email(email)
        if not normalized:
            return None
        return next((user for user in users if normalize_email(user.get("email")) == normalized), None)

    def _owner_cfg(self, owner_email: str) -> OwnerConfig:
        fallback_email = normalize_email(self.settings.close_no_show_fallback_owner_email) or ""
        payload = self.settings.owner_map.get(owner_email) or self.settings.owner_map.get(fallback_email) or {}
        return OwnerConfig(
            display_name=str(payload.get("display_name") or "Taylor Admin"),
            sender_name=str(payload.get("close_sender_name") or "Taylor Admin"),
            sender_email=str(payload.get("close_sender_email") or fallback_email),
            sender_account_id=str(payload.get("close_sender_account_id") or ""),
        )
