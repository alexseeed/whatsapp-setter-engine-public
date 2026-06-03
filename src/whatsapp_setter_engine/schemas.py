from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, Field

from .models import MessageIntent


class ManagerDecision(BaseModel):
    route: str = Field(pattern="^(opener|follow_up|booking)$")
    objective: str
    intent: MessageIntent
    stage: str
    use_resource_nudge: bool = False
    case_study_key: Optional[str] = None
    resource_key: Optional[str] = None
    suggested_part_count: int = Field(default=1, ge=1, le=3)


class SpecialistDraft(BaseModel):
    reply_text: str
    intent: MessageIntent
    stage: str
    message_parts: list[str] = Field(default_factory=list)
    offered_slots: list[str] = Field(default_factory=list)
    selected_slot_start_time: Optional[str] = None
    booking_email: Optional[str] = None
    used_resource_key: Optional[str] = None
    handoff_reason: Optional[str] = None
    snooze_until: Optional[str] = None
    snooze_reason: Optional[str] = None


class ReviewDecision(BaseModel):
    approve: bool
    final_text: str
    final_parts: list[str] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)


class TimelineIncomingPayload(BaseModel):
    message_uid: Optional[str] = None
    phone: Optional[str] = None
    text: str = ""
    chat_id: Optional[str] = None
    from_me: bool = False
    payload: dict[str, Any] = Field(default_factory=dict)


class OutboundRunResult(BaseModel):
    scanned_leads: int
    queued_messages: int
    skipped_leads: int
    reasons: list[str] = Field(default_factory=list)


class DispatchResult(BaseModel):
    attempted: int
    sent: int
    blocked: int
    failed: int


class MessageContext(BaseModel):
    lead_id: int
    close_lead_id: str
    lead_name: str
    channel: str = "whatsapp"
    primary_phone: Optional[str] = None
    primary_email: Optional[str] = None
    sender_email: str
    external_context_blurb: str = ""
    close_story_context: Optional[str] = None
    resource_nudge_context: Optional[str] = None
    recent_messages: list[str] = Field(default_factory=list)
    recent_outbound_texts: list[str] = Field(default_factory=list)
    touchpoints_count: int = 0
    booked: bool = False
    stopped: bool = False
    handoff: bool = False
    has_upcoming_meeting: bool = False
    close_hints: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PreSendDecision(BaseModel):
    allow_send: bool
    reason: str
    has_fresh_sales_activity: bool = False
    has_upcoming_meeting: bool = False


class BookingDecision(BaseModel):
    allow_booking: bool
    reason: str
    selected_slot_start_time: Optional[datetime] = None
    invitee_email: Optional[str] = None


class BrowserThreadMessagePayload(BaseModel):
    external_message_id: Optional[str] = None
    direction: str
    text: str
    created_at: Optional[datetime] = None
    author_name: Optional[str] = None
    meta: dict[str, Any] = Field(default_factory=dict)


class BrowserThreadSnapshot(BaseModel):
    platform: str = Field(pattern="^(linkedin|skool)$")
    thread_key: str
    display_name: str
    thread_url: Optional[str] = None
    profile_url: Optional[str] = None
    unread: bool = False
    can_send: bool = True
    messages: list[BrowserThreadMessagePayload] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)


class BrowserCopilotPlatformUpdate(BaseModel):
    enabled: Optional[bool] = None
    autosend: Optional[bool] = None
    followups_enabled: Optional[bool] = None
    reply_only: Optional[bool] = None
    daily_limit: Optional[int] = Field(default=None, ge=1, le=500)
    allow_new_connection_openers: Optional[bool] = None


class BrowserCopilotSettingsUpdate(BaseModel):
    poll_seconds: Optional[int] = Field(default=None, ge=15, le=3600)
    platforms: dict[str, BrowserCopilotPlatformUpdate] = Field(default_factory=dict)


class BrowserCopilotRunResult(BaseModel):
    platform: str
    synced_threads: int = 0
    new_messages: int = 0
    sent_messages: int = 0
    skipped_threads: int = 0
    reasons: list[str] = Field(default_factory=list)
