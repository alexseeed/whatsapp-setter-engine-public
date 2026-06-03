from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine

from whatsapp_setter_engine.api.dashboard import _analytics_payload
from whatsapp_setter_engine.models import (
    AppointmentRecord,
    BrowserConversation,
    BrowserConversationMessage,
    BrowserPlatform,
    ConversationMessage,
    Lead,
    MessageDirection,
    ThreadState,
)


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _lead(
    session: Session,
    *,
    close_lead_id: str,
    name: str,
    owner_email: str,
    raw_snapshot: dict | None = None,
    updated_at: datetime | None = None,
) -> Lead:
    lead = Lead(
        close_lead_id=close_lead_id,
        display_name=name,
        owner_email=owner_email,
        in_scope=True,
        raw_snapshot=raw_snapshot or {},
        updated_at=updated_at or datetime.now().replace(microsecond=0),
    )
    session.add(lead)
    session.flush()
    return lead


def _thread(
    session: Session,
    *,
    lead_id: int,
    handed_off: bool = False,
    updated_at: datetime | None = None,
    extra_state: dict | None = None,
) -> ThreadState:
    thread = ThreadState(
        lead_id=lead_id,
        handed_off=handed_off,
        updated_at=updated_at or datetime.now().replace(microsecond=0),
        extra_state=extra_state or {},
    )
    session.add(thread)
    session.flush()
    return thread


def _message(
    session: Session,
    *,
    lead_id: int,
    direction: str,
    sender_identity: str | None = None,
    created_at: datetime,
    text: str = "msg",
    meta: dict | None = None,
) -> ConversationMessage:
    message = ConversationMessage(
        lead_id=lead_id,
        direction=direction,
        sender_identity=sender_identity,
        text=text,
        normalized_text=text.lower(),
        message_parts=[text],
        meta=meta or {},
        created_at=created_at,
    )
    session.add(message)
    session.flush()
    return message


def _appointment(
    session: Session,
    *,
    lead_id: int,
    setter_email: str,
    created_at: datetime,
    status: str = "booked",
) -> AppointmentRecord:
    appointment = AppointmentRecord(
        lead_id=lead_id,
        setter_email=setter_email,
        status=status,
        created_at=created_at,
        updated_at=created_at,
    )
    session.add(appointment)
    session.flush()
    return appointment


def _browser_conversation(
    session: Session,
    *,
    platform: BrowserPlatform,
    thread_key: str,
    updated_at: datetime,
    extra_state: dict | None = None,
    booked: bool = False,
) -> BrowserConversation:
    conversation = BrowserConversation(
        platform=platform,
        thread_key=thread_key,
        display_name=thread_key,
        booked=booked,
        extra_state=extra_state or {},
        updated_at=updated_at,
    )
    session.add(conversation)
    session.flush()
    return conversation


def _browser_message(
    session: Session,
    *,
    conversation_id: int,
    direction: MessageDirection,
    text: str,
    created_at: datetime,
) -> BrowserConversationMessage:
    message = BrowserConversationMessage(
        conversation_id=conversation_id,
        direction=direction,
        text=text,
        normalized_text=text.lower(),
        message_parts=[text],
        created_at=created_at,
    )
    session.add(message)
    session.flush()
    return message


def test_analytics_payload_counts_direct_and_indirect_bookings_with_original_sender_attribution(session: Session):
    now = datetime.now().replace(microsecond=0)

    lead_direct = _lead(
        session,
        close_lead_id="lead_direct",
        name="Lead Direct",
        owner_email="primary@example.com",
        updated_at=now - timedelta(days=4),
    )
    _thread(session, lead_id=lead_direct.id or 0, updated_at=now - timedelta(days=4))
    _message(
        session,
        lead_id=lead_direct.id or 0,
        direction="outbound",
        sender_identity="primary@example.com",
        created_at=now - timedelta(days=6),
        text="Opener",
    )
    _message(
        session,
        lead_id=lead_direct.id or 0,
        direction="inbound",
        created_at=now - timedelta(days=5),
        text="Reply",
    )
    _appointment(
        session,
        lead_id=lead_direct.id or 0,
        setter_email="setter-3@example.com",
        created_at=now - timedelta(days=4),
    )

    lead_indirect = _lead(
        session,
        close_lead_id="lead_indirect",
        name="Lead Indirect",
        owner_email="setter-1@example.com",
        raw_snapshot={"num_upcoming_meetings": 1},
        updated_at=now - timedelta(days=1),
    )
    _thread(
        session,
        lead_id=lead_indirect.id or 0,
        handed_off=True,
        updated_at=now - timedelta(days=1),
    )
    _message(
        session,
        lead_id=lead_indirect.id or 0,
        direction="outbound",
        sender_identity="setter-1@example.com",
        created_at=now - timedelta(days=3),
        text="Opener",
    )
    _message(
        session,
        lead_id=lead_indirect.id or 0,
        direction="inbound",
        created_at=now - timedelta(days=2),
        text="Reply",
    )
    _message(
        session,
        lead_id=lead_indirect.id or 0,
        direction="outbound",
        sender_identity="setter-1@example.com",
        created_at=now - timedelta(days=1),
        text="Manual follow-up",
        meta={"source": "manual_timelines"},
    )

    lead_not_indirect = _lead(
        session,
        close_lead_id="lead_not_indirect",
        name="Lead No Signal",
        owner_email="admin@example.com",
        updated_at=now - timedelta(days=1),
    )
    _thread(
        session,
        lead_id=lead_not_indirect.id or 0,
        handed_off=True,
        updated_at=now - timedelta(days=1),
    )
    _message(
        session,
        lead_id=lead_not_indirect.id or 0,
        direction="outbound",
        sender_identity="admin@example.com",
        created_at=now - timedelta(days=2),
        text="Opener",
    )

    lead_direct_over_indirect = _lead(
        session,
        close_lead_id="lead_direct_over_indirect",
        name="Lead Direct Wins",
        owner_email="setter-2@example.com",
        raw_snapshot={"num_upcoming_meetings": 1},
        updated_at=now - timedelta(hours=6),
    )
    _thread(
        session,
        lead_id=lead_direct_over_indirect.id or 0,
        handed_off=True,
        updated_at=now - timedelta(hours=6),
    )
    _message(
        session,
        lead_id=lead_direct_over_indirect.id or 0,
        direction="outbound",
        sender_identity="setter-2@example.com",
        created_at=now - timedelta(days=2),
        text="Opener",
    )
    _message(
        session,
        lead_id=lead_direct_over_indirect.id or 0,
        direction="outbound",
        sender_identity="setter-2@example.com",
        created_at=now - timedelta(hours=8),
        text="Manual handoff",
        meta={"source": "manual_timelines"},
    )
    _appointment(
        session,
        lead_id=lead_direct_over_indirect.id or 0,
        setter_email="setter-4@example.com",
        created_at=now - timedelta(hours=6),
    )

    session.commit()

    payload = _analytics_payload(session, window="30d")

    assert payload["window"] == "30d"
    assert payload["summary"]["direct_booked"] == 2
    assert payload["summary"]["indirect_booked"] == 1
    assert payload["summary"]["total_booked"] == 3
    assert payload["summary"]["contacted_leads"] == 4
    assert payload["summary"]["replied_leads"] == 2
    assert payload["summary"]["reply_rate"] == 50

    per_email = {row["sender_email"]: row for row in payload["per_account"]}
    assert per_email["primary@example.com"]["direct_booked"] == 1
    assert per_email["primary@example.com"]["indirect_booked"] == 0
    assert per_email["primary@example.com"]["booking_rate_contacted"] == 100
    assert per_email["setter-1@example.com"]["direct_booked"] == 0
    assert per_email["setter-1@example.com"]["indirect_booked"] == 1
    assert per_email["setter-1@example.com"]["booking_rate_replied"] == 100
    assert per_email["admin@example.com"]["indirect_booked"] == 0
    assert per_email["setter-2@example.com"]["direct_booked"] == 1
    assert per_email["setter-2@example.com"]["indirect_booked"] == 0

    direct_by_setter = {row["setter_email"]: row["direct_booked"] for row in payload["direct_by_setter"]}
    assert direct_by_setter["setter-3@example.com"] == 1
    assert direct_by_setter["setter-4@example.com"] == 1


def test_analytics_payload_respects_time_window_for_direct_bookings(session: Session):
    now = datetime.now().replace(microsecond=0)
    lead = _lead(
        session,
        close_lead_id="lead_old_booking",
        name="Old Booking",
        owner_email="primary@example.com",
        updated_at=now - timedelta(days=35),
    )
    _thread(session, lead_id=lead.id or 0, updated_at=now - timedelta(days=35))
    _message(
        session,
        lead_id=lead.id or 0,
        direction="outbound",
        sender_identity="primary@example.com",
        created_at=now - timedelta(days=40),
        text="Opener",
    )
    _appointment(
        session,
        lead_id=lead.id or 0,
        setter_email="setter-3@example.com",
        created_at=now - timedelta(days=35),
    )
    session.commit()

    payload_30d = _analytics_payload(session, window="30d")
    payload_total = _analytics_payload(session, window="total")

    assert payload_30d["summary"]["direct_booked"] == 0
    assert payload_30d["summary"]["contacted_leads"] == 0
    assert payload_total["summary"]["direct_booked"] == 1
    assert payload_total["summary"]["contacted_leads"] == 1
    assert payload_total["direct_by_setter"][0]["setter_email"] == "setter-3@example.com"


def test_analytics_payload_returns_stable_empty_shape(session: Session):
    payload = _analytics_payload(session, window="30d")

    assert payload["window"] == "30d"
    assert payload["summary"] == {
        "direct_booked": 0,
        "indirect_booked": 0,
        "total_booked": 0,
        "contacted_leads": 0,
        "replied_leads": 0,
        "reply_rate": None,
    }
    assert payload["per_account"] == []
    assert payload["direct_by_setter"] == []
    assert len(payload["definition_notes"]) == 4


def test_analytics_payload_does_not_count_old_handoff_from_recent_lead_sync(session: Session):
    now = datetime.now().replace(microsecond=0)
    lead = _lead(
        session,
        close_lead_id="lead_old_handoff",
        name="Old Handoff",
        owner_email="setter-1@example.com",
        raw_snapshot={"num_upcoming_meetings": 1},
        updated_at=now - timedelta(hours=2),
    )
    _thread(
        session,
        lead_id=lead.id or 0,
        handed_off=True,
        updated_at=now - timedelta(days=90),
        extra_state={"manual_handoff_at": (now - timedelta(days=90)).isoformat()},
    )
    _message(
        session,
        lead_id=lead.id or 0,
        direction="outbound",
        sender_identity="setter-1@example.com",
        created_at=now - timedelta(days=120),
        text="Old opener",
    )
    session.commit()

    payload_30d = _analytics_payload(session, window="30d")
    payload_total = _analytics_payload(session, window="total")

    assert payload_30d["summary"]["indirect_booked"] == 0
    assert payload_total["summary"]["indirect_booked"] == 1


def test_analytics_payload_requires_actual_future_meeting_for_indirect_booking(session: Session):
    now = datetime.now().replace(microsecond=0)
    lead = _lead(
        session,
        close_lead_id="lead_manual_but_not_booked",
        name="Manual But Not Booked",
        owner_email="setter-1@example.com",
        raw_snapshot={"status_label": "Erstgespräch vereinbart", "num_upcoming_meetings": 0, "opportunities": [{"id": "opp_1"}]},
        updated_at=now - timedelta(hours=1),
    )
    _thread(
        session,
        lead_id=lead.id or 0,
        handed_off=True,
        updated_at=now - timedelta(hours=1),
        extra_state={"manual_handoff_at": (now - timedelta(hours=1)).isoformat()},
    )
    _message(
        session,
        lead_id=lead.id or 0,
        direction="outbound",
        sender_identity="setter-1@example.com",
        created_at=now - timedelta(days=1),
        text="Manual opener",
    )
    _message(
        session,
        lead_id=lead.id or 0,
        direction="outbound",
        sender_identity="setter-1@example.com",
        created_at=now - timedelta(hours=1),
        text="Manual handoff",
        meta={"source": "manual_timelines"},
    )
    session.commit()

    payload = _analytics_payload(session, window="30d")

    assert payload["summary"]["indirect_booked"] == 0


def test_analytics_payload_counts_linkedin_and_skool_browser_channels(session: Session):
    now = datetime.now().replace(microsecond=0)
    linkedin = _browser_conversation(
        session,
        platform=BrowserPlatform.LINKEDIN,
        thread_key="linkedin:lead-1",
        updated_at=now - timedelta(days=1),
        extra_state={"booking": {"step": "await_slot_pick"}},
    )
    _browser_message(
        session,
        conversation_id=linkedin.id or 0,
        direction=MessageDirection.OUTBOUND,
        text="Wollen wir kurz sprechen?",
        created_at=now - timedelta(days=3),
    )
    _browser_message(
        session,
        conversation_id=linkedin.id or 0,
        direction=MessageDirection.INBOUND,
        text="Ja, lass uns einen Termin machen.",
        created_at=now - timedelta(days=2),
    )

    skool = _browser_conversation(
        session,
        platform=BrowserPlatform.SKOOL,
        thread_key="skool:lead-2",
        updated_at=now - timedelta(days=1),
        booked=True,
    )
    _browser_message(
        session,
        conversation_id=skool.id or 0,
        direction=MessageDirection.OUTBOUND,
        text="Ich schicke dir den Calendly-Link.",
        created_at=now - timedelta(days=2),
    )

    old_linkedin = _browser_conversation(
        session,
        platform=BrowserPlatform.LINKEDIN,
        thread_key="linkedin:old",
        updated_at=now - timedelta(days=40),
    )
    _browser_message(
        session,
        conversation_id=old_linkedin.id or 0,
        direction=MessageDirection.OUTBOUND,
        text="Alter Outbound",
        created_at=now - timedelta(days=40),
    )

    payload = _analytics_payload(session, window="30d")
    rows = {row["platform"]: row for row in payload["browser_channels"]}

    assert rows["linkedin"]["contacted"] == 1
    assert rows["linkedin"]["continued"] == 1
    assert rows["linkedin"]["booking_phase"] == 1
    assert rows["linkedin"]["booked"] == 0
    assert rows["skool"]["contacted"] == 1
    assert rows["skool"]["continued"] == 0
    assert rows["skool"]["booked"] == 1


def test_analytics_payload_prefers_live_close_meeting_signal_over_stored_snapshot(session: Session):
    now = datetime.now().replace(microsecond=0)
    lead = _lead(
        session,
        close_lead_id="lead_live_close",
        name="Live Close Lead",
        owner_email="setter-1@example.com",
        raw_snapshot={"num_upcoming_meetings": 0},
        updated_at=now - timedelta(hours=1),
    )
    _thread(
        session,
        lead_id=lead.id or 0,
        handed_off=True,
        updated_at=now - timedelta(hours=1),
        extra_state={"manual_handoff_at": (now - timedelta(hours=1)).isoformat()},
    )
    _message(
        session,
        lead_id=lead.id or 0,
        direction="outbound",
        sender_identity="setter-1@example.com",
        created_at=now - timedelta(days=1),
        text="Opener",
    )
    session.commit()

    payload = _analytics_payload(
        session,
        window="30d",
        close_snapshot_overrides={lead.id or 0: {"num_upcoming_meetings": 1}},
    )

    assert payload["summary"]["indirect_booked"] == 1


def test_analytics_payload_counts_past_close_call_after_manual_signal(session: Session):
    now = datetime.now().replace(microsecond=0)
    lead = _lead(
        session,
        close_lead_id="lead_past_call",
        name="Past Call Lead",
        owner_email="setter-1@example.com",
        raw_snapshot={"num_upcoming_meetings": 0},
        updated_at=now - timedelta(days=7),
    )
    _thread(
        session,
        lead_id=lead.id or 0,
        handed_off=True,
        updated_at=now - timedelta(days=7),
        extra_state={"manual_handoff_at": (now - timedelta(days=7)).isoformat()},
    )
    _message(
        session,
        lead_id=lead.id or 0,
        direction="outbound",
        sender_identity="setter-1@example.com",
        created_at=now - timedelta(days=14),
        text="Opener",
    )
    _message(
        session,
        lead_id=lead.id or 0,
        direction="outbound",
        sender_identity="setter-1@example.com",
        created_at=now - timedelta(days=7),
        text="Manual handoff",
        meta={"source": "manual_timelines"},
    )
    session.commit()

    payload = _analytics_payload(
        session,
        window="30d",
        close_snapshot_overrides={lead.id or 0: {"num_upcoming_meetings": 0}},
        close_activity_overrides={
            lead.id or 0: [
                {
                    "_type": "Call",
                    "date_created": (now - timedelta(days=6)).isoformat(),
                    "text": "Erstgespräch durchgeführt",
                }
            ]
        },
    )

    assert payload["summary"]["indirect_booked"] == 1


def test_analytics_payload_ignores_past_close_call_before_manual_signal(session: Session):
    now = datetime.now().replace(microsecond=0)
    lead = _lead(
        session,
        close_lead_id="lead_old_call",
        name="Old Call Lead",
        owner_email="setter-1@example.com",
        raw_snapshot={"num_upcoming_meetings": 0},
        updated_at=now - timedelta(days=7),
    )
    _thread(
        session,
        lead_id=lead.id or 0,
        handed_off=True,
        updated_at=now - timedelta(days=7),
        extra_state={"manual_handoff_at": (now - timedelta(days=7)).isoformat()},
    )
    _message(
        session,
        lead_id=lead.id or 0,
        direction="outbound",
        sender_identity="setter-1@example.com",
        created_at=now - timedelta(days=14),
        text="Opener",
    )
    session.commit()

    payload = _analytics_payload(
        session,
        window="30d",
        close_snapshot_overrides={lead.id or 0: {"num_upcoming_meetings": 0}},
        close_activity_overrides={
            lead.id or 0: [
                {
                    "_type": "Call",
                    "date_created": (now - timedelta(days=10)).isoformat(),
                    "text": "Alter Call",
                }
            ]
        },
    )

    assert payload["summary"]["indirect_booked"] == 0
