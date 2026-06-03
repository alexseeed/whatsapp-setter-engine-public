from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Optional

from sqlalchemy import Column
from sqlalchemy.dialects.sqlite import JSON
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class MessageDirection(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class MessageIntent(StrEnum):
    OPENER = "opener"
    FOLLOW_UP = "follow_up"
    BOOKING = "booking"
    STOP = "stop"
    HANDOFF = "handoff"
    VALUE_DROP = "value_drop"
    DIRECT_REPLY = "direct_reply"


class ScheduledMessageStatus(StrEnum):
    PENDING = "pending"
    SENDING = "sending"
    SENT = "sent"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    FAILED = "failed"


class InboundReplyJobStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class SmartViewCandidateStatus(StrEnum):
    PENDING = "pending"
    IMPORTED = "imported"
    REJECTED = "rejected"


class BrowserPlatform(StrEnum):
    LINKEDIN = "linkedin"
    SKOOL = "skool"


class Lead(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    close_lead_id: str = Field(index=True, unique=True)
    display_name: str
    primary_email: Optional[str] = None
    primary_phone: Optional[str] = Field(default=None, index=True)
    owner_email: str = Field(default="primary@example.com", index=True)
    status_label: Optional[str] = None
    in_scope: bool = Field(default=False, index=True)
    raw_snapshot: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class ThreadState(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    lead_id: int = Field(foreign_key="lead.id", unique=True, index=True)
    stopped: bool = False
    handed_off: bool = False
    booked: bool = False
    last_stage: Optional[str] = None
    pending_followup_step: Optional[str] = None
    pending_selected_slot: Optional[str] = None
    booking_email: Optional[str] = None
    conversation_lane: Optional[str] = None
    recent_outbound_texts: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    last_message_text: Optional[str] = None
    last_inbound_at: Optional[datetime] = None
    last_outbound_at: Optional[datetime] = None
    last_close_activity_at: Optional[datetime] = None
    touchpoints_count: int = 0
    extra_state: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    updated_at: datetime = Field(default_factory=utcnow)


class ConversationMessage(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    lead_id: int = Field(foreign_key="lead.id", index=True)
    external_message_id: Optional[str] = Field(default=None, index=True)
    direction: MessageDirection
    intent: Optional[MessageIntent] = None
    stage: Optional[str] = None
    sender_identity: Optional[str] = None
    text: str
    normalized_text: str
    message_parts: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow, index=True)


class BrowserConversation(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    platform: BrowserPlatform = Field(index=True)
    thread_key: str = Field(index=True, unique=True)
    display_name: str
    thread_url: Optional[str] = None
    profile_url: Optional[str] = None
    sender_identity: Optional[str] = None
    autosend_enabled: bool = True
    followups_enabled: bool = True
    stopped: bool = False
    handed_off: bool = False
    booked: bool = False
    archived: bool = False
    can_send: bool = True
    last_stage: Optional[str] = None
    last_message_text: Optional[str] = None
    last_inbound_at: Optional[datetime] = None
    last_outbound_at: Optional[datetime] = None
    last_synced_at: Optional[datetime] = None
    touchpoints_count: int = 0
    recent_outbound_texts: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    extra_state: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class BrowserConversationMessage(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    conversation_id: int = Field(foreign_key="browserconversation.id", index=True)
    external_message_id: Optional[str] = Field(default=None, index=True)
    direction: MessageDirection
    intent: Optional[MessageIntent] = None
    stage: Optional[str] = None
    sender_identity: Optional[str] = None
    text: str
    normalized_text: str
    message_parts: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ResourceAsset(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    key: str = Field(unique=True, index=True)
    kind: str
    title: str
    url: str
    summary: str
    tags: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    active: bool = True


class CaseStudy(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    key: str = Field(unique=True, index=True)
    title: str
    summary: str
    url: Optional[str] = None
    niche: Optional[str] = None
    service_line: Optional[str] = None
    metrics: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    active: bool = True


class ExternalEvent(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    source: str = Field(index=True)
    event_type: str = Field(index=True)
    dedupe_key: str = Field(unique=True, index=True)
    lead_id: Optional[int] = Field(default=None, foreign_key="lead.id", index=True)
    payload: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow, index=True)


class ScheduledMessage(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    lead_id: int = Field(foreign_key="lead.id", index=True)
    intent: MessageIntent
    stage: str
    sender_identity: str
    message_text: str
    message_parts: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    due_at: datetime = Field(index=True)
    status: ScheduledMessageStatus = Field(default=ScheduledMessageStatus.PENDING, index=True)
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    sent_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=utcnow)


class MessageFeedback(SQLModel, table=True):
    """Logs edits, splits, and regenerations for prompt improvement."""
    id: Optional[int] = Field(default=None, primary_key=True)
    scheduled_message_id: Optional[int] = Field(default=None, index=True)
    lead_id: Optional[int] = Field(default=None, foreign_key="lead.id", index=True)
    action: str  # "edit", "split", "regenerate", "cancel"
    original_text: str
    new_text: Optional[str] = None
    new_parts: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    context_snapshot: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)


class AppointmentRecord(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    lead_id: int = Field(foreign_key="lead.id", index=True)
    setter_email: str
    calendly_event_type_uri: Optional[str] = None
    selected_slot_start_at: Optional[datetime] = None
    invitee_email: Optional[str] = None
    calendly_invitee_uri: Optional[str] = None
    status: str = Field(default="pending", index=True)
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class SystemState(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    key: str = Field(unique=True, index=True)
    state: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    updated_at: datetime = Field(default_factory=utcnow)


class InboundReplyJob(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    lead_id: int = Field(foreign_key="lead.id", index=True)
    chat_id: Optional[str] = None
    latest_event_dedupe_key: Optional[str] = Field(default=None, index=True)
    available_after: datetime = Field(default_factory=utcnow, index=True)
    status: InboundReplyJobStatus = Field(default=InboundReplyJobStatus.PENDING, index=True)
    attempts: int = 0
    locked_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    error: Optional[str] = None
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class SmartViewCandidate(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    smart_view_id: Optional[str] = Field(default=None, index=True)
    close_lead_id: str = Field(index=True, unique=True)
    display_name: str
    primary_email: Optional[str] = None
    primary_phone: Optional[str] = Field(default=None, index=True)
    status_label: Optional[str] = None
    html_url: Optional[str] = None
    suggested_sender_email: Optional[str] = None
    selected_sender_email: Optional[str] = None
    imported_lead_id: Optional[int] = Field(default=None, foreign_key="lead.id", index=True)
    status: SmartViewCandidateStatus = Field(default=SmartViewCandidateStatus.PENDING, index=True)
    last_error: Optional[str] = None
    raw_snapshot: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    fetched_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)
