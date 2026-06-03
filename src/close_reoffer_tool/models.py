from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Optional

from sqlalchemy import Column
from sqlalchemy.dialects.sqlite import JSON
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ReofferStatus(StrEnum):
    SKIPPED = "skipped"
    BUILT = "built"
    SENT = "sent"
    FAILED = "failed"


class ReofferRecord(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    marker_key: str = Field(index=True, unique=True)
    close_lead_id: str = Field(index=True)
    lead_name: Optional[str] = None
    close_url: Optional[str] = None
    contact_id: Optional[str] = None
    contact_name: Optional[str] = None
    contact_email: Optional[str] = None
    contact_phone: Optional[str] = None
    closing_activity_id: Optional[str] = Field(default=None, index=True)
    closing_date: Optional[datetime] = Field(default=None, index=True)
    owner_user_id: Optional[str] = None
    owner_name: Optional[str] = None
    sender_name: Optional[str] = None
    sender_email: Optional[str] = None
    email_account_id: Optional[str] = None
    task_dedup_key: str = Field(index=True, unique=True)
    draft_id: Optional[str] = Field(default=None, index=True)
    task_id: Optional[str] = Field(default=None, index=True)
    status: ReofferStatus = Field(default=ReofferStatus.SKIPPED, index=True)
    skip_reason: Optional[str] = None
    created_note_saved: bool = False
    sent_note_saved: bool = False
    built_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    last_evaluated_at: datetime = Field(default_factory=utcnow, index=True)
    updated_at: datetime = Field(default_factory=utcnow)
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
