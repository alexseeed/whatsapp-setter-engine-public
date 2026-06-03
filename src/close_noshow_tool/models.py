from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Optional

from sqlalchemy import Column
from sqlalchemy.dialects.sqlite import JSON
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class NoShowStatus(StrEnum):
    PENDING_RELEASE = "pending_release"
    RELEASED = "released"
    SKIPPED = "skipped"
    FAILED = "failed"


class NoShowRecord(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    meeting_id: str = Field(index=True, unique=True)
    lead_id: str = Field(index=True)
    lead_name: Optional[str] = None
    title: Optional[str] = None
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    calendar_id: Optional[str] = None
    starts_at: Optional[datetime] = Field(default=None, index=True)
    ends_at: Optional[datetime] = Field(default=None, index=True)
    trigger_reason: Optional[str] = None
    reason: Optional[str] = None
    source: Optional[str] = None
    owner_user_id: Optional[str] = None
    owner_name: Optional[str] = None
    sender_name: Optional[str] = None
    sender_email: Optional[str] = None
    sender_account_id: Optional[str] = None
    contact_id: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    automation_task_id: Optional[str] = Field(default=None, index=True)
    release_task_id: Optional[str] = Field(default=None, index=True)
    status: NoShowStatus = Field(default=NoShowStatus.PENDING_RELEASE, index=True)
    skip_reason: Optional[str] = None
    created_note_saved: bool = False
    release_note_saved: bool = False
    detected_at: datetime = Field(default_factory=utcnow, index=True)
    released_at: Optional[datetime] = None
    last_evaluated_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))

