from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import Session, SQLModel, create_engine, select

import whatsapp_setter_engine.api.dashboard as dashboard_api
from whatsapp_setter_engine.api.dashboard import (
    GenerateRequest,
    _wa_accounts_payload,
    _build_live_chat_messages,
    _build_messages,
    _import_close_lead,
    cancel_queued_message,
    _is_chat_paused,
    _smart_view_capacity,
    generate_message,
    pull_smart_view_candidates_into_stage,
    reject_smart_view_candidate,
    run_auto_smart_view_outbound,
    resume_chat,
    send_now,
    generate_timelines_reconnect_qr,
    send_warmup_group_ping,
    timelines_reconnect_accounts,
    update_warmup_group,
    warmup_send_chat,
    WarmupGroupPingRequest,
    WarmupGroupUpdate,
    TimelinesQrRequest,
)
from whatsapp_setter_engine.config import Settings
from whatsapp_setter_engine.models import (
    AppointmentRecord,
    BrowserConversation,
    BrowserConversationMessage,
    BrowserPlatform,
    ConversationMessage,
    ExternalEvent,
    InboundReplyJob,
    InboundReplyJobStatus,
    Lead,
    MessageDirection,
    MessageFeedback,
    MessageIntent,
    ScheduledMessage,
    ScheduledMessageStatus,
    SmartViewCandidate,
    SmartViewCandidateStatus,
    ThreadState,
)
from whatsapp_setter_engine.schemas import (
    ManagerDecision,
    MessageContext,
    PreSendDecision,
    ReviewDecision,
    SpecialistDraft,
    TimelineIncomingPayload,
)
from whatsapp_setter_engine.adapters.calendly import CalendlyClient
from whatsapp_setter_engine.adapters.timelines import TimelinesClient
from whatsapp_setter_engine.services.orchestrator import SetterOrchestrator
from whatsapp_setter_engine.services.system_state import (
    get_bot_settings,
    get_warmup_accounts,
    get_warmup_group_settings,
    is_system_paused,
    set_system_pause,
    set_warmup_account_active,
    update_bot_settings,
)


class _DummyCloseClient:
    async def get_lead(self, *_args, **_kwargs):
        return {}

    async def get_recent_activities(self, *_args, **_kwargs):
        return []

    async def add_note(self, *_args, **_kwargs):
        return {}

    async def search_saved_view(self, *_args, **_kwargs):
        return []

    async def lead_in_saved_view(self, *_args, **_kwargs):
        return False


class _DummyTimelinesClient:
    def __init__(self):
        self.group_sends: list[dict[str, str]] = []

    async def workspace_teammates(self):
        return [
            {
                "email": "primary@example.com",
                "name": "Avery",
                "user_id": 11,
                "whatsapp_accounts": [
                    {"phone": "+15550001001", "status": "active", "id": "wa_melina"},
                ],
            },
            {
                "email": "setter-1@example.com",
                "name": "Casey",
                "user_id": 42,
                "whatsapp_accounts": [
                    {"phone": "+15550001003", "status": "active", "id": "wa_1"},
                ],
            }
        ]

    async def send_message_to_jid(self, *, jid: str, text: str, owner_email: str):
        self.group_sends.append({"jid": jid, "text": text, "owner_email": owner_email})
        return {"status": "ok", "data": {"message_uid": "msg_group"}}

    async def send_message_to_chat_name(self, *, chat_name: str, text: str, owner_email: str):
        self.group_sends.append({"chat_name": chat_name, "text": text, "owner_email": owner_email})
        return {"status": "ok", "data": {"message_uid": "msg_group"}}


class _DummyCalendlyClient:
    def __init__(self, slots: list[dict[str, str]] | None = None):
        self.slots = slots or []
        self.invitees: list[dict[str, str]] = []

    async def list_event_type_available_times(self, *_args, **_kwargs):
        return self.slots

    async def create_invitee(
        self,
        *,
        event_type_uri: str,
        start_time: str,
        invitee_email: str,
        invitee_name: str,
        invitee_timezone: str = "Europe/Berlin",
    ):
        invitee = {
            "resource": {
                "uri": f"{event_type_uri}:{start_time}:{invitee_email}",
            },
            "invitee": {
                "email": invitee_email,
                "name": invitee_name,
                "timezone": invitee_timezone,
            },
        }
        self.invitees.append(invitee)
        return invitee


class _FailingCalendlyClient(_DummyCalendlyClient):
    def __init__(self, slots: list[dict[str, str]] | None = None, error: Exception | None = None):
        super().__init__(slots=slots)
        self.error = error or RuntimeError("Calendly invitee creation failed")
        self.create_calls = 0

    async def create_invitee(
        self,
        *,
        event_type_uri: str,
        start_time: str,
        invitee_email: str,
        invitee_name: str,
        invitee_timezone: str = "Europe/Berlin",
    ):
        self.create_calls += 1
        raise self.error


class _DummyAgentic:
    async def manager(self, _context):
        return ManagerDecision(
            route="follow_up",
            objective="Antworten",
            intent=MessageIntent.FOLLOW_UP,
            stage="follow_up_value",
        )

    async def specialist(self, _route, _context, manager):
        return SpecialistDraft(
            reply_text="Kurze Antwort",
            intent=manager.intent,
            stage=manager.stage,
            message_parts=["Kurze Antwort"],
        )

    async def reviewer(self, _context, _manager, specialist):
        return ReviewDecision(
            approve=True,
            final_text=specialist.reply_text,
            final_parts=specialist.message_parts,
        )


class _FailingAgentic:
    async def manager(self, _context):
        raise RuntimeError("skip main outbound path for nudge test")


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _build_orchestrator(session: Session) -> SetterOrchestrator:
    return SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )


class _MixedTimelinesClient:
    async def workspace_teammates(self):
        return [
            {
                "email": "setter-1@example.com",
                "name": "Casey",
                "whatsapp_accounts": [
                    {"phone": "+15550001003", "status": "active", "id": "wa_demo_1"},
                ],
            },
            {
                "email": "warmup-2@example.com",
                "name": "Quinn Setter",
                "whatsapp_accounts": [
                    {"phone": "+15550001008", "status": "active", "id": "wa_ben"},
                ],
            },
        ]


@pytest.mark.asyncio
async def test_wa_accounts_payload_uses_shared_account_health_limit(session: Session):
    for idx in range(3):
        lead = Lead(
            close_lead_id=f"lead_accounts_{idx}",
            display_name=f"Casey Accounts {idx}",
            primary_phone=f"+49170000000{idx}",
            in_scope=True,
        )
        session.add(lead)
        session.flush()
        session.add(ThreadState(lead_id=lead.id or 0, extra_state={"wa_account_name": "Casey"}))
        session.add(
            ConversationMessage(
                lead_id=lead.id or 0,
                direction="OUTBOUND",
                sender_identity="setter-1@example.com",
                text=f"Outbound {idx}",
                normalized_text=f"outbound {idx}",
                message_parts=[f"Outbound {idx}"],
            )
        )
        if idx < 2:
            session.add(
                ConversationMessage(
                    lead_id=lead.id or 0,
                    direction="INBOUND",
                    text=f"Inbound {idx}",
                    normalized_text=f"inbound {idx}",
                    message_parts=[f"Inbound {idx}"],
                )
            )

    ben_lead = Lead(
        close_lead_id="lead_accounts_ben",
        display_name="Quinn Accounts",
        primary_phone="+4915777777777",
        in_scope=True,
    )
    session.add(ben_lead)
    session.flush()
    session.add(ThreadState(lead_id=ben_lead.id or 0, extra_state={"wa_account_name": "Quinn Setter"}))
    session.add(
        ConversationMessage(
            lead_id=ben_lead.id or 0,
            direction="OUTBOUND",
            sender_identity="warmup-2@example.com",
            text="Warmup outbound",
            normalized_text="warmup outbound",
            message_parts=["Warmup outbound"],
        )
    )
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=_MixedTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    accounts = await _wa_accounts_payload(orchestrator, session)
    david = next(account for account in accounts if account["email"] == "setter-1@example.com")
    ben = next(account for account in accounts if account["email"] == "warmup-2@example.com")

    assert david["limit"] == 20
    assert david["is_new_whatsapp_account"] is False
    assert ben["limit"] == 2
    assert ben["is_new_whatsapp_account"] is True


@pytest.mark.asyncio
async def test_wa_accounts_payload_includes_today_openers_and_replies(session: Session):
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    lead = Lead(
        close_lead_id="lead_accounts_today",
        display_name="Casey Accounts Today",
        primary_phone="+4917999999999",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    session.add(ThreadState(lead_id=lead.id or 0, extra_state={"wa_account_name": "Casey"}))
    session.add(
        ScheduledMessage(
            lead_id=lead.id or 0,
            intent="opener",
            stage="opener",
            sender_identity="setter-1@example.com",
            message_text="Heute opener",
            message_parts=["Heute opener"],
            due_at=now_utc,
            status=ScheduledMessageStatus.SENT,
            sent_at=now_utc,
        )
    )
    session.add(
        ConversationMessage(
            lead_id=lead.id or 0,
            direction="INBOUND",
            text="Heute reply",
            normalized_text="heute reply",
            message_parts=["Heute reply"],
            created_at=now_utc,
        )
    )
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    accounts = await _wa_accounts_payload(orchestrator, session)
    david = next(account for account in accounts if account["email"] == "setter-1@example.com")

    assert david["openers_today"] == 1
    assert david["replies_today"] == 1
    assert david["sent_today"] == 1


def test_orchestrator_remembers_pending_booking_confirmation_state(session: Session):
    lead = Lead(
        close_lead_id="lead_booking_state",
        display_name="Booking Lead",
        primary_email="booking@example.com",
        primary_phone="+491700001111",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, extra_state={})
    session.add(thread)
    session.commit()

    orchestrator = _build_orchestrator(session)
    draft = SpecialistDraft(
        reply_text="Ich schick die Einladung an booking@example.com raus – oder nutzt du gerade eine andere Adresse?",
        intent=MessageIntent.BOOKING,
        stage="appointment_setup",
        message_parts=["Ich schick die Einladung an booking@example.com raus – oder nutzt du gerade eine andere Adresse?"],
        selected_slot_start_time="2026-04-15T15:30:00+00:00",
    )
    review = ReviewDecision(
        approve=True,
        final_text=draft.reply_text,
        final_parts=draft.message_parts,
    )

    changed = orchestrator._remember_booking_confirmation_state(
        thread_state=thread,
        lead=lead,
        draft=draft,
        reviewed=review,
    )

    assert changed is True
    assert thread.pending_selected_slot == "2026-04-15T15:30:00+00:00"
    assert thread.extra_state["booking"]["step"] == "await_email"
    assert thread.extra_state["booking"]["selected_slot"] == "2026-04-15T15:30:00+00:00"
    assert thread.extra_state["booking"]["crm_email"] == "booking@example.com"


def test_orchestrator_resolves_booking_target_to_available_setter_calendar(session: Session):
    settings = Settings(
        app_env="development",
        default_sender_email="setter-1@example.com",
        calendly_event_type_map_json='{"setter-3@example.com":"evt_lars"}',
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    sender, event_type_uri = orchestrator._resolve_booking_target("setter-1@example.com")

    assert sender == "setter-3@example.com"
    assert event_type_uri == "evt_lars"


def test_orchestrator_routes_melina_bookings_into_setter_pool(session: Session):
    settings = Settings(
        app_env="development",
        default_sender_email="primary@example.com",
        calendly_event_type_map_json=(
            '{"setter-3@example.com":"https://api.calendly.com/event_types/da9e159a-bc38-460a-b470-79147ca90123",'
            '"setter-4@example.com":"https://api.calendly.com/event_types/a0b88225-d53f-4ff5-9330-0d28ffe43854",'
            '"setter-2@example.com":"https://api.calendly.com/event_types/2a98bb71-63e0-4058-8152-c025ca734b9b"}'
        ),
        calendly_booking_link_map_json=(
            '{"setter-3@example.com":"https://calendly.com/example-setter-3/demo-call",'
            '"setter-4@example.com":"https://calendly.com/example-setter-4/demo-call",'
            '"setter-2@example.com":"https://calendly.com/example-setter-2/demo-call"}'
        ),
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    sender, event_type_uri = orchestrator._resolve_booking_target("primary@example.com")

    assert sender == "setter-3@example.com"
    assert event_type_uri == "https://api.calendly.com/event_types/da9e159a-bc38-460a-b470-79147ca90123"


def test_orchestrator_routes_next_melina_booking_to_next_setter_when_lars_is_booked(session: Session):
    settings = Settings(
        app_env="development",
        default_sender_email="primary@example.com",
        calendly_event_type_map_json=(
            '{"setter-3@example.com":"https://api.calendly.com/event_types/da9e159a-bc38-460a-b470-79147ca90123",'
            '"setter-4@example.com":"https://api.calendly.com/event_types/a0b88225-d53f-4ff5-9330-0d28ffe43854",'
            '"setter-2@example.com":"https://api.calendly.com/event_types/2a98bb71-63e0-4058-8152-c025ca734b9b"}'
        ),
        calendly_booking_link_map_json=(
            '{"setter-3@example.com":"https://calendly.com/example-setter-3/demo-call",'
            '"setter-4@example.com":"https://calendly.com/example-setter-4/demo-call",'
            '"setter-2@example.com":"https://calendly.com/example-setter-2/demo-call"}'
        ),
    )
    session.add(
        AppointmentRecord(
            lead_id=999,
            setter_email="setter-3@example.com",
            status="booked",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    )
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    sender, event_type_uri = orchestrator._resolve_booking_target("primary@example.com")

    assert sender == "setter-4@example.com"
    assert event_type_uri == "https://api.calendly.com/event_types/a0b88225-d53f-4ff5-9330-0d28ffe43854"


def test_orchestrator_routes_melina_gcal_fallback_to_mika(session: Session):
    settings = Settings(
        app_env="development",
        default_sender_email="primary@example.com",
        calendly_event_type_map_json="{}",
        calendly_booking_link_map_json="{}",
        gcal_default_calendar="setter-3@example.com",
        gcal_calendar_map_json=(
            '{"setter-3@example.com":"setter-3@example.com",'
            '"setter-4@example.com":"setter-4@example.com",'
            '"setter-2@example.com":"setter-2@example.com"}'
        ),
        gcal_client_id="dummy-client",
        gcal_client_secret="dummy-secret",
        gcal_refresh_token="dummy-refresh",
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    sender, event_type_uri = orchestrator._resolve_booking_target("primary@example.com")

    assert sender == "setter-4@example.com"
    assert event_type_uri is None


def test_orchestrator_keeps_melina_gcal_fallback_on_mika_even_when_lars_is_booked(session: Session):
    settings = Settings(
        app_env="development",
        default_sender_email="primary@example.com",
        calendly_event_type_map_json="{}",
        calendly_booking_link_map_json="{}",
        gcal_default_calendar="setter-3@example.com",
        gcal_calendar_map_json=(
            '{"setter-3@example.com":"setter-3@example.com",'
            '"setter-4@example.com":"setter-4@example.com",'
            '"setter-2@example.com":"setter-2@example.com"}'
        ),
        gcal_client_id="dummy-client",
        gcal_client_secret="dummy-secret",
        gcal_refresh_token="dummy-refresh",
    )
    session.add(
        AppointmentRecord(
            lead_id=1000,
            setter_email="setter-3@example.com",
            status="booked",
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
    )
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    sender, event_type_uri = orchestrator._resolve_booking_target("primary@example.com")

    assert sender == "setter-4@example.com"
    assert event_type_uri is None


@pytest.mark.asyncio
async def test_prepare_booking_offer_review_asks_for_daypart_without_event_type(session: Session):
    settings = Settings(
        app_env="development",
        default_sender_email="setter-1@example.com",
        calendly_booking_link_map_json='{"setter-3@example.com":"https://calendly.com/example-setter-3/demo-call"}',
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    review, next_state = await orchestrator._prepare_booking_offer_review(
        incoming_text="gerne am freitag",
        booking_state={},
        sender_email="setter-1@example.com",
        event_type_uri=None,
    )

    assert review is not None
    assert "Freitag" in review.final_text
    assert "vormittags oder nachmittags" in review.final_text
    assert next_state is not None
    assert next_state["step"] == "await_slot_preference"
    assert next_state["preferred_weekday_label"] == "Freitag"


@pytest.mark.asyncio
async def test_prepare_booking_offer_review_offers_matching_friday_slots(session: Session):
    settings = Settings(
        app_env="development",
        default_sender_email="setter-1@example.com",
        calendly_event_type_map_json='{"setter-3@example.com":"evt_lars"}',
        calendly_booking_link_map_json='{"setter-3@example.com":"https://calendly.com/example-setter-3/demo-call"}',
        n8n_gcal_booking_webhook_url="",
    )
    calendly_client = _DummyCalendlyClient(
        slots=[
            {"start_time": "2026-04-16T09:00:00Z", "status": "available"},
            {"start_time": "2026-04-17T08:30:00Z", "status": "available"},
            {"start_time": "2026-04-17T13:00:00Z", "status": "available"},
        ]
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=calendly_client,
        agentic=object(),
    )

    review, next_state = await orchestrator._prepare_booking_offer_review(
        incoming_text="gerne am freitag",
        booking_state={},
        sender_email="setter-3@example.com",
        event_type_uri="evt_lars",
    )

    assert review is not None
    assert "Ich habe am Freitag diese Slots frei" in review.final_text
    assert "Freitag" in review.final_text
    assert "Donnerstag" not in review.final_text
    assert next_state is not None
    assert next_state["step"] == "await_slot_pick"
    assert next_state["booking_sender"] == "setter-3@example.com"
    assert len(next_state["offered_slots"]) == 2


@pytest.mark.asyncio
async def test_resolve_selected_time_from_request_matches_concrete_slot_preference(session: Session):
    settings = Settings(
        app_env="development",
        default_sender_email="setter-1@example.com",
        calendly_event_type_map_json='{"setter-3@example.com":"evt_lars"}',
    )
    calendly_client = _DummyCalendlyClient(
        slots=[
            {"start_time": "2026-04-14T07:30:00Z", "status": "available"},
            {"start_time": "2026-04-14T08:30:00Z", "status": "available"},
            {"start_time": "2026-04-14T11:00:00Z", "status": "available"},
        ]
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=calendly_client,
        agentic=object(),
    )

    selected_time, matched_slots = await orchestrator._resolve_selected_time_from_request(
        incoming_text="Dienstag vormittag ab 10:00 passt gut",
        booking_state={},
        event_type_uri="evt_lars",
    )

    assert selected_time == "2026-04-14T08:30:00Z"
    assert matched_slots == [{"start_time": "2026-04-14T08:30:00Z", "status": "available"}]


@pytest.mark.asyncio
async def test_handle_selected_booking_slot_books_via_calendly(session: Session):
    lead = Lead(
        close_lead_id="lead_booking_direct",
        display_name="Direct Booking Lead",
        primary_email="direct@example.com",
        primary_phone="+491700001113",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, extra_state={})
    session.add(thread)
    session.commit()

    calendly_client = _DummyCalendlyClient(
        slots=[{"start_time": "2026-04-14T09:00:00Z", "status": "available"}]
    )
    settings = Settings(
        app_env="development",
        default_sender_email="setter-1@example.com",
        calendly_event_type_map_json='{"setter-3@example.com":"evt_lars"}',
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=calendly_client,
        agentic=object(),
    )

    review = await orchestrator._handle_selected_booking_slot(
        lead=lead,
        thread_state=thread,
        close_lead_id=lead.close_lead_id,
        sender="setter-3@example.com",
        event_type_uri="evt_lars",
        selected_time="2026-04-14T09:00:00Z",
        booking_email="direct@example.com",
    )
    session.commit()

    appointment = session.exec(select(AppointmentRecord).where(AppointmentRecord.lead_id == (lead.id or 0))).first()

    assert review is not None
    assert review.final_text == "Top, Einladung geht an direct@example.com raus."
    assert thread.booked is True
    assert appointment is not None
    assert appointment.setter_email == "setter-3@example.com"
    assert appointment.invitee_email == "direct@example.com"
    assert len(calendly_client.invitees) == 1


@pytest.mark.asyncio
async def test_handle_selected_booking_slot_notifies_sales_channel_when_booked(session: Session):
    lead = Lead(
        close_lead_id="lead_booking_chat_notify",
        display_name="Chat Notify Booking",
        primary_email="notify@example.com",
        primary_phone="+491700001118",
        in_scope=True,
        raw_snapshot={"html_url": "https://app.close.com/lead/lead_booking_chat_notify/"},
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, extra_state={})
    session.add(thread)
    session.commit()

    calendly_client = _DummyCalendlyClient(
        slots=[{"start_time": "2026-04-14T09:00:00Z", "status": "available"}]
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(
            app_env="development",
            google_chat_sales_webhook_url="https://chat.googleapis.example/webhook",
        ),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=calendly_client,
        agentic=object(),
    )
    posted: list[str] = []

    async def _record_google_chat_post(text: str) -> bool:
        posted.append(text)
        return True

    orchestrator._post_google_chat_text = _record_google_chat_post

    review = await orchestrator._handle_selected_booking_slot(
        lead=lead,
        thread_state=thread,
        close_lead_id=lead.close_lead_id,
        sender="setter-3@example.com",
        event_type_uri="evt_lars",
        selected_time="2026-04-14T09:00:00Z",
        booking_email="notify@example.com",
    )
    session.commit()

    assert review is not None
    assert len(posted) == 1
    assert "Termin gebucht" in posted[0]
    assert "Chat Notify Booking" in posted[0]
    assert "https://app.close.com/lead/lead_booking_chat_notify/" in posted[0]
    assert "Setter: setter-3@example.com" in posted[0]
    assert thread.extra_state["last_sales_channel_booking_confirmed_key"]


@pytest.mark.asyncio
async def test_handle_selected_booking_slot_offers_real_alternative_slots_when_requested_slot_is_gone(session: Session):
    lead = Lead(
        close_lead_id="lead_booking_alt_slots",
        display_name="Alternative Slots Lead",
        primary_email="alt@example.com",
        primary_phone="+491700001114",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, extra_state={})
    session.add(thread)
    session.commit()

    calendly_client = _DummyCalendlyClient(
        slots=[
            {"start_time": "2026-04-14T10:00:00Z", "status": "available"},
            {"start_time": "2026-04-14T14:00:00Z", "status": "available"},
        ]
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(
            app_env="development",
            default_sender_email="setter-1@example.com",
            timezone="Europe/Berlin",
            calendly_event_type_map_json='{"setter-3@example.com":"evt_lars"}',
        ),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=calendly_client,
        agentic=object(),
    )

    review = await orchestrator._handle_selected_booking_slot(
        lead=lead,
        thread_state=thread,
        close_lead_id=lead.close_lead_id,
        sender="setter-3@example.com",
        event_type_uri="evt_lars",
        selected_time="2026-04-14T09:00:00Z",
        booking_email="alt@example.com",
    )

    appointment = session.exec(select(AppointmentRecord).where(AppointmentRecord.lead_id == (lead.id or 0))).first()

    assert review is not None
    assert "gerade nicht mehr frei" in review.final_text
    assert "14.04." in review.final_text
    assert "Welcher passt dir am besten?" in review.final_text
    assert thread.booked is False
    assert thread.extra_state["booking"]["step"] == "await_slot_pick"
    assert len(thread.extra_state["booking"]["offered_slots"]) == 2
    assert len(calendly_client.invitees) == 0
    assert appointment is None


@pytest.mark.asyncio
async def test_handle_selected_booking_slot_uses_safe_link_fallback_when_booking_backends_fail(session: Session):
    lead = Lead(
        close_lead_id="lead_booking_link_fallback",
        display_name="Fallback Booking Lead",
        primary_email="fallback@example.com",
        primary_phone="+491700001115",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, extra_state={})
    session.add(thread)
    session.commit()

    calendly_client = _FailingCalendlyClient(
        slots=[{"start_time": "2026-04-14T09:00:00Z", "status": "available"}],
        error=RuntimeError('Calendly invitee creation failed: HTTP 400: {"title":"Bad Request"}'),
    )
    settings = Settings(
        app_env="development",
        default_sender_email="setter-1@example.com",
        calendly_event_type_map_json='{"setter-3@example.com":"evt_lars"}',
        calendly_booking_link_map_json='{"setter-3@example.com":"https://calendly.com/example-setter-3/demo-call"}',
    )
    settings.n8n_gcal_booking_webhook_url = ""
    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=calendly_client,
        agentic=object(),
    )

    review = await orchestrator._handle_selected_booking_slot(
        lead=lead,
        thread_state=thread,
        close_lead_id=lead.close_lead_id,
        sender="setter-3@example.com",
        event_type_uri="evt_lars",
        selected_time="2026-04-14T09:00:00Z",
        booking_email="fallback@example.com",
    )

    appointment = session.exec(select(AppointmentRecord).where(AppointmentRecord.lead_id == (lead.id or 0))).first()

    assert review is not None
    assert "technisch nicht sauber bestätigt" in review.final_text
    assert "https://calendly.com/example-setter-3/demo-call" in review.final_text
    assert "Einladung geht" not in review.final_text
    assert thread.booked is False
    assert calendly_client.create_calls == 1
    assert appointment is None


@pytest.mark.asyncio
async def test_book_selected_slot_uses_clean_google_calendar_event_shape(session: Session, monkeypatch):
    lead = Lead(
        close_lead_id="lead_booking_gcal_shape",
        display_name="Nikolay Dimitrov",
        primary_email="nikolay@dimitrov-visuals.com",
        primary_phone="+491700001116",
        in_scope=True,
    )
    session.add(lead)
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(
            app_env="development",
            default_sender_email="primary@example.com",
            gcal_calendar_map_json='{"setter-4@example.com":"setter-4@example.com"}',
            gcal_client_id="dummy-client",
            gcal_client_secret="dummy-secret",
            gcal_refresh_token="dummy-refresh",
        ),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    captured: dict[str, str] = {}

    async def fake_create_google_calendar_event(**kwargs):
        captured.update(kwargs)
        return {"id": "evt_google_123", "hangoutLink": "https://meet.google.com/test-link"}

    monkeypatch.setattr(orchestrator, "_create_google_calendar_event", fake_create_google_calendar_event)

    booking_kind, booking_result = await orchestrator._book_selected_slot(
        lead=lead,
        sender="setter-4@example.com",
        event_type_uri=None,
        selected_time="2026-04-17T08:00:00+02:00",
        booking_email="nikolay@dimitrov-visuals.com",
    )

    assert booking_kind == "gcal"
    assert booking_result["id"] == "evt_google_123"
    assert captured["summary"] == "Nikolay Dimitrov und Team Example Agency"
    assert captured["description"] == (
        "Ereignisname: Skalierungs-Call\n\n"
        "Wir sprechen gemeinsam über deine aktuellen Herausforderungen & Ziele, "
        "um Lösungen & konkrete Handlungsanforderungen für dich zu definieren."
    )
    assert captured["calendar_email"] == "setter-4@example.com"


@pytest.mark.asyncio
async def test_create_google_calendar_event_prefers_n8n_webhook(session: Session, monkeypatch):
    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(
            app_env="development",
            n8n_gcal_booking_webhook_url="https://n8n.example/webhook/google-booking",
        ),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    calls = {}

    class _FakeResponse:
        status_code = 200

        @staticmethod
        def json():
            return {"id": "evt_n8n_123", "htmlLink": "https://calendar.google.test/event"}

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            calls["init"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json):
            calls["url"] = url
            calls["json"] = json
            return _FakeResponse()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)

    result = await orchestrator._create_google_calendar_event(
        summary="Skalierungs-Call: Test",
        description="Kontakt: test@example.com / +491234",
        start_time_iso="2026-04-16T09:00:00+02:00",
        duration_minutes=30,
        attendee_email="test@example.com",
        attendee_name="Test Lead",
        calendar_email="setter-3@example.com",
    )

    assert result["id"] == "evt_n8n_123"
    assert calls["url"] == "https://n8n.example/webhook/google-booking"
    assert calls["json"]["calendarEmail"] == "setter-3@example.com"
    assert calls["json"]["attendeeEmail"] == "test@example.com"


@pytest.mark.asyncio
async def test_timelines_send_message_falls_back_to_phone_when_chat_send_is_forbidden(monkeypatch):
    client = TimelinesClient("https://example.test", "token")
    calls = []

    async def fake_list_chats(_phone):
        return [{"id": "52536868", "whatsapp_account_id": "wa_old"}]

    async def fake_resolve_phone(_owner_email):
        return "+15550001001"

    async def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if path == "/chats/52536868/messages":
            request = httpx.Request(method, "https://example.test" + path)
            response = httpx.Response(403, request=request)
            raise httpx.HTTPStatusError("forbidden", request=request, response=response)
        return {"ok": True, "path": path, "payload": kwargs.get("json")}

    monkeypatch.setattr(client, "list_chats_by_phone", fake_list_chats)
    monkeypatch.setattr(client, "resolve_whatsapp_account_phone", fake_resolve_phone)
    monkeypatch.setattr(client, "request", fake_request)

    result = await client.send_message(
        phone="+4915204234689",
        text="Fallback message",
        owner_email="primary@example.com",
        chat_id="52536868",
    )

    paths = [call[1] for call in calls]
    assert "/chats/52536868/messages" in paths
    assert "/messages" in paths
    messages_call = next(call for call in calls if call[1] == "/messages")
    assert messages_call[2]["json"]["whatsapp_account_phone"] == "+15550001001"
    assert result["path"] == "/messages"


@pytest.mark.asyncio
async def test_calendly_create_invitee_surfaces_response_body(monkeypatch):
    client = CalendlyClient("https://example.test", "token")

    async def fake_request(_method, _path, **_kwargs):
        request = httpx.Request("POST", "https://example.test/invitees")
        response = httpx.Response(
            400,
            request=request,
            json={"title": "Bad Request", "message": "selected slot unavailable"},
        )
        raise httpx.HTTPStatusError("bad request", request=request, response=response)

    monkeypatch.setattr(client, "request", fake_request)

    with pytest.raises(RuntimeError) as exc_info:
        await client.create_invitee(
            event_type_uri="evt_lars",
            start_time="2026-04-14T09:00:00Z",
            invitee_email="test@example.com",
            invitee_name="Test Lead",
        )

    assert "HTTP 400" in str(exc_info.value)
    assert "selected slot unavailable" in str(exc_info.value)


@pytest.mark.asyncio
async def test_timelines_send_message_surfaces_response_body_when_all_send_paths_fail(monkeypatch):
    client = TimelinesClient("https://example.test", "token")

    async def fake_list_chats(_phone):
        return [{"id": "52536907", "whatsapp_account_id": "wa_old"}]

    async def fake_resolve_phone(_owner_email):
        return "+15550001001"

    async def fake_request(method, path, **kwargs):
        request = httpx.Request(method, "https://example.test" + path)
        if path == "/chats/52536907/messages":
            response = httpx.Response(
                403,
                request=request,
                json={"message": "chat write forbidden", "code": "chat_locked"},
            )
            raise httpx.HTTPStatusError("forbidden", request=request, response=response)
        if path == "/messages":
            response = httpx.Response(
                403,
                request=request,
                json={"message": "workspace seat blocked", "code": "seat_restricted"},
            )
            raise httpx.HTTPStatusError("forbidden", request=request, response=response)
        return {"ok": True}

    monkeypatch.setattr(client, "list_chats_by_phone", fake_list_chats)
    monkeypatch.setattr(client, "resolve_whatsapp_account_phone", fake_resolve_phone)
    monkeypatch.setattr(client, "request", fake_request)

    with pytest.raises(RuntimeError) as exc_info:
        await client.send_message(
            phone="+4917632959056",
            text="Woher kennen wir uns?",
            owner_email="primary@example.com",
            chat_id="52536907",
        )

    message = str(exc_info.value)
    assert "/chats/52536907/messages -> HTTP 403" in message
    assert "chat write forbidden" in message
    assert "/messages -> HTTP 403" in message
    assert "workspace seat blocked" in message


@pytest.mark.asyncio
async def test_timelines_send_message_blocks_disconnected_sender(monkeypatch):
    client = TimelinesClient("https://example.test", "token")

    async def fake_workspace_teammates():
        return [
            {
                "email": "warmup-14@example.com",
                "whatsapp_accounts": [
                    {
                        "phone": "+491630052908",
                        "status": "disconnected",
                        "id": "491630052908@s.whatsapp.net",
                    }
                ],
            }
        ]

    async def fail_list_chats(_phone):
        raise AssertionError("disconnected sender must be blocked before chat lookup")

    monkeypatch.setattr(client, "workspace_teammates", fake_workspace_teammates)
    monkeypatch.setattr(client, "list_chats_by_phone", fail_list_chats)

    with pytest.raises(RuntimeError) as exc_info:
        await client.send_message(
            phone="+4915111111111",
            text="Test",
            owner_email="warmup-14@example.com",
        )

    assert "warmup-14@example.com is disconnected" in str(exc_info.value)


@pytest.mark.asyncio
async def test_send_now_persists_detailed_timelines_error(session: Session, monkeypatch):
    lead = Lead(
        close_lead_id="lead_send_now_error",
        display_name="Bastien",
        primary_phone="+4917632959056",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    msg = ScheduledMessage(
        lead_id=lead.id or 0,
        intent=MessageIntent.FOLLOW_UP,
        stage="follow_up_value",
        sender_identity="primary@example.com",
        message_text="Kurzer Ping",
        message_parts=["Kurzer Ping"],
        due_at=datetime.now(timezone.utc).replace(tzinfo=None),
        status=ScheduledMessageStatus.PENDING,
        meta={"chat_id": "52536907"},
    )
    session.add(msg)
    session.commit()

    class _ClaimingOrchestrator:
        @staticmethod
        def _claim_scheduled_message_for_delivery(*_args, **_kwargs):
            return True

    async def fake_send_message(self, **_kwargs):
        raise RuntimeError(
            'Timelines rejected send for +4917632959056: /messages -> HTTP 403: {"message":"workspace seat blocked","code":"seat_restricted"}'
        )

    async def fake_list_chats(self, _phone):
        return []

    monkeypatch.setattr("whatsapp_setter_engine.adapters.timelines.TimelinesClient.send_message", fake_send_message)
    monkeypatch.setattr("whatsapp_setter_engine.adapters.timelines.TimelinesClient.list_chats_by_phone", fake_list_chats)
    monkeypatch.setattr(
        "whatsapp_setter_engine.config.get_settings",
        lambda: Settings(
            app_env="development",
            timelines_api_base="https://example.test",
            timelines_api_key="token",
        ),
    )

    result = await send_now(msg.id or 0, orchestrator=_ClaimingOrchestrator(), session=session)
    session.refresh(msg)

    assert "workspace seat blocked" in result["error"]
    assert msg.status == ScheduledMessageStatus.FAILED
    assert "workspace seat blocked" in msg.meta["send_error"]
    assert msg.meta["send_error_type"] == "RuntimeError"


@pytest.mark.asyncio
async def test_prepare_booking_offer_review_uses_setter_link_after_daypart_without_event_type(session: Session):
    settings = Settings(
        app_env="development",
        default_sender_email="setter-1@example.com",
        calendly_booking_link_map_json='{"setter-3@example.com":"https://calendly.com/example-setter-3/demo-call"}',
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=settings,
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    review, next_state = await orchestrator._prepare_booking_offer_review(
        incoming_text="eher vormittags",
        booking_state={
            "step": "await_slot_preference",
            "preferred_weekday": 4,
            "preferred_weekday_label": "Freitag",
        },
        sender_email="setter-3@example.com",
        event_type_uri=None,
    )

    assert review is not None
    assert "Freitag-Slot vormittags" in review.final_text
    assert "https://calendly.com/example-setter-3/demo-call" in review.final_text
    assert next_state is None


@pytest.mark.asyncio
async def test_book_selected_slot_uses_google_webhook_without_oauth_credentials(session: Session, monkeypatch):
    lead = Lead(
        close_lead_id="lead_booking_gcal_webhook_only",
        display_name="Webhook Only Lead",
        primary_email="webhook@example.com",
        primary_phone="+491700001117",
        in_scope=True,
    )
    session.add(lead)
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(
            app_env="development",
            default_sender_email="primary@example.com",
            n8n_gcal_booking_webhook_url="https://n8n.example/webhook/google-booking",
            gcal_calendar_map_json='{"setter-4@example.com":"setter-4@example.com"}',
        ),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=_DummyCalendlyClient(),
        agentic=object(),
    )

    captured: dict[str, str] = {}

    async def fake_create_google_calendar_event(**kwargs):
        captured.update(kwargs)
        return {"id": "evt_n8n_webhook_only"}

    monkeypatch.setattr(orchestrator, "_create_google_calendar_event", fake_create_google_calendar_event)

    booking_kind, booking_result = await orchestrator._book_selected_slot(
        lead=lead,
        sender="setter-4@example.com",
        event_type_uri=None,
        selected_time="2026-04-17T08:00:00+02:00",
        booking_email="webhook@example.com",
    )

    assert booking_kind == "gcal"
    assert booking_result["id"] == "evt_n8n_webhook_only"
    assert captured["calendar_email"] == "setter-4@example.com"


def test_orchestrator_rejects_vague_month_window_as_selected_slot(session: Session):
    orchestrator = _build_orchestrator(session)

    assert orchestrator._looks_like_vague_booking_window("Dann am besten Mitte/ende Mai") is True
    assert (
        orchestrator._should_accept_specialist_selected_slot(
            incoming_text="Dann am besten Mitte/ende Mai",
            selected_slot_start_time="2026-05-20T10:00:00+02:00",
        )
        is False
    )


def test_orchestrator_suppresses_generic_follow_up_after_booking_confirmation_ack(session: Session):
    lead = Lead(
        close_lead_id="lead_booking_ack",
        display_name="Booking Ack Lead",
        primary_phone="+491700001112",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, extra_state={})
    session.add(thread)
    session.commit()

    orchestrator = _build_orchestrator(session)
    context = MessageContext(
        lead_id=lead.id or 0,
        close_lead_id=lead.close_lead_id,
        lead_name=lead.display_name,
        sender_email="setter-1@example.com",
        recent_messages=["super"],
        recent_outbound_texts=["Ich schick die Einladung an booking@example.com raus – oder nutzt du gerade eine andere Adresse?"],
        touchpoints_count=4,
    )

    assert orchestrator._should_suppress_post_booking_confirmation_follow_up(
        context=context,
        thread_state=thread,
    ) is True


def test_slot_time_preference_handles_simple_uhr_without_minutes(session: Session):
    orchestrator = _build_orchestrator(session)

    parsed = orchestrator._slot_time_preference_from_text("Do 10 Uhr passt")

    assert parsed == {"mode": "exact", "hour": 10, "minute": None}


@pytest.mark.asyncio
async def test_sales_channel_booking_proposal_notification_posts_once(session: Session):
    lead = Lead(
        close_lead_id="lead_google_chat_notify",
        display_name="Google Chat Lead",
        primary_phone="+4915112345000",
        in_scope=True,
        raw_snapshot={"html_url": "https://app.close.com/lead/lead_google_chat_notify/"},
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0)
    session.add(thread)
    session.flush()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(
            app_env="development",
            google_chat_sales_webhook_url="https://chat.googleapis.example/webhook",
        ),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )
    posted: list[str] = []

    async def _record_google_chat_post(text: str) -> bool:
        posted.append(text)
        return True

    orchestrator._post_google_chat_text = _record_google_chat_post
    job = InboundReplyJob(
        lead_id=lead.id or 0,
        latest_event_dedupe_key="timelines:event-1",
    )
    context = MessageContext(
        lead_id=lead.id or 0,
        close_lead_id=lead.close_lead_id,
        lead_name=lead.display_name,
        sender_email="setter-1@example.com",
    )

    first = await orchestrator._notify_sales_channel_booking_proposal(
        lead=lead,
        thread_state=thread,
        incoming_text="Morgen um 15 Uhr passt bei mir.",
        job=job,
        context=context,
    )
    second = await orchestrator._notify_sales_channel_booking_proposal(
        lead=lead,
        thread_state=thread,
        incoming_text="Morgen um 15 Uhr passt bei mir.",
        job=job,
        context=context,
    )

    assert first is True
    assert second is False
    assert len(posted) == 1
    assert "Termin-Vorschlag vom Lead" in posted[0]
    assert "Google Chat Lead" in posted[0]
    assert "Morgen um 15 Uhr passt bei mir." in posted[0]
    assert thread.extra_state["last_sales_channel_booking_proposal_key"]


@pytest.mark.asyncio
async def test_sales_channel_booking_slots_offered_notification_posts_once(session: Session):
    lead = Lead(
        close_lead_id="lead_google_chat_slots",
        display_name="Slots Lead",
        primary_phone="+4915112345002",
        in_scope=True,
        raw_snapshot={"html_url": "https://app.close.com/lead/lead_google_chat_slots/"},
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0)
    session.add(thread)
    session.flush()

    orchestrator = _build_orchestrator(session)
    posted: list[str] = []

    async def _record_google_chat_post(text: str) -> bool:
        posted.append(text)
        return True

    orchestrator._post_google_chat_text = _record_google_chat_post
    offered_slots = [
        {"start_time": "2026-04-17T08:30:00Z", "status": "available"},
        {"start_time": "2026-04-17T13:00:00Z", "status": "available"},
    ]
    message = (
        "Hier sind ein paar freie Termine:\n\n"
        f"{orchestrator._format_slots_for_chat(offered_slots)}\n\n"
        "Welcher passt dir am besten?"
    )

    first = await orchestrator._notify_sales_channel_booking_slots_offered(
        lead=lead,
        thread_state=thread,
        sender="setter-3@example.com",
        message_text=message,
        offered_slots=offered_slots,
        scheduled_for=datetime(2026, 4, 16, 8, 0, tzinfo=timezone.utc),
    )
    second = await orchestrator._notify_sales_channel_booking_slots_offered(
        lead=lead,
        thread_state=thread,
        sender="setter-3@example.com",
        message_text=message,
        offered_slots=offered_slots,
        scheduled_for=datetime(2026, 4, 16, 8, 0, tzinfo=timezone.utc),
    )

    assert first is True
    assert second is False
    assert len(posted) == 1
    assert "Terminvorschläge an Lead vorbereitet" in posted[0]
    assert "Slots Lead" in posted[0]
    assert "Freitag, 17.04." in posted[0]
    assert "Welcher passt dir am besten?" in posted[0]
    assert thread.extra_state["last_sales_channel_booking_slots_offered_key"]


@pytest.mark.asyncio
async def test_sales_channel_booking_proposal_notification_is_noop_without_webhook(session: Session):
    lead = Lead(
        close_lead_id="lead_google_chat_noop",
        display_name="Noop Lead",
        primary_phone="+4915112345001",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0)
    session.add(thread)
    session.flush()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development", google_chat_sales_webhook_url=""),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )
    job = InboundReplyJob(lead_id=lead.id or 0, latest_event_dedupe_key="timelines:event-2")
    context = MessageContext(
        lead_id=lead.id or 0,
        close_lead_id=lead.close_lead_id,
        lead_name=lead.display_name,
        sender_email="setter-1@example.com",
    )

    sent = await orchestrator._notify_sales_channel_booking_proposal(
        lead=lead,
        thread_state=thread,
        incoming_text="Morgen um 15 Uhr passt bei mir.",
        job=job,
        context=context,
    )

    assert sent is False
    assert "last_sales_channel_booking_proposal_key" not in thread.extra_state


def test_privacy_request_detection_handles_dsgvo_and_deletion_language(session: Session):
    orchestrator = _build_orchestrator(session)

    assert orchestrator._is_privacy_request(
        "Bitte mir gemäß der DSGVO Auskunft über meine Daten geben und den Datensatz löschen."
    )
    assert orchestrator._is_privacy_request(
        "Hiermit setze ich eine Frist, sonst leite ich rechtliche Schritte ein."
    )
    assert not orchestrator._is_privacy_request("Kannst du mir kurz eine Auskunft zum Angebot geben?")


@pytest.mark.asyncio
async def test_sales_channel_privacy_request_notification_posts_once(session: Session):
    lead = Lead(
        close_lead_id="lead_privacy_notify",
        display_name="Privacy Lead",
        primary_phone="+4915901080266",
        in_scope=True,
        raw_snapshot={"html_url": "https://app.close.com/lead/lead_privacy_notify/"},
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(
        lead_id=lead.id or 0,
        extra_state={"preferred_sender": "warmup-2@example.com"},
    )
    session.add(thread)
    session.flush()

    orchestrator = _build_orchestrator(session)
    posted: list[str] = []

    async def _record_google_chat_post(text: str) -> bool:
        posted.append(text)
        return True

    orchestrator._post_google_chat_text = _record_google_chat_post
    text = (
        "Ich warte immer noch auf das DSGVO-Auskunftsersuchen. "
        "Bitte an info@4611-communication.de senden. Frist ist der 1.06.26."
    )

    first = await orchestrator._notify_sales_channel_privacy_request(
        lead=lead,
        thread_state=thread,
        incoming_text=text,
        phone=lead.primary_phone,
        dedupe_key="timelines:privacy-1",
    )
    second = await orchestrator._notify_sales_channel_privacy_request(
        lead=lead,
        thread_state=thread,
        incoming_text=text,
        phone=lead.primary_phone,
        dedupe_key="timelines:privacy-1",
    )

    assert first is True
    assert second is False
    assert len(posted) == 1
    assert "DSGVO / Datenschutz-Anfrage" in posted[0]
    assert "Privacy Lead" in posted[0]
    assert "info@4611-communication.de" in posted[0]
    assert "01.06.2026" in posted[0]
    assert thread.extra_state["privacy_request_open"] is True
    assert thread.extra_state["last_sales_channel_privacy_request_key"]


@pytest.mark.asyncio
async def test_timelines_privacy_request_notifies_sales_channel_and_skips_reply_job(session: Session):
    lead = Lead(
        close_lead_id="lead_privacy_webhook",
        display_name="DSGVO Lead",
        primary_phone="+4915901080266",
        in_scope=True,
        owner_email="warmup-2@example.com",
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(
        lead_id=lead.id or 0,
        extra_state={"preferred_sender": "warmup-2@example.com"},
    )
    session.add(thread)
    session.commit()

    orchestrator = _build_orchestrator(session)
    posted: list[str] = []

    async def _record_google_chat_post(text: str) -> bool:
        posted.append(text)
        return True

    orchestrator._post_google_chat_text = _record_google_chat_post
    payload = TimelineIncomingPayload(
        message_uid="privacy_msg_1",
        phone=lead.primary_phone,
        text="Bitte mir gemäß DSGVO Auskunft über meine Daten geben und meinen Datensatz löschen.",
        chat_id="chat_privacy",
        from_me=False,
    )

    result = await orchestrator.process_timelines_incoming(payload)
    session.refresh(thread)
    jobs = session.exec(select(InboundReplyJob)).all()
    events = session.exec(select(ExternalEvent)).all()

    assert result["status"] == "privacy_request_notified"
    assert posted and "DSGVO / Datenschutz-Anfrage" in posted[0]
    assert jobs == []
    assert thread.handed_off is True
    assert thread.last_stage == "privacy_request"
    assert thread.extra_state["privacy_request_open"] is True
    assert any(event.event_type == "inbound_message" for event in events)


def test_system_state_persists_bot_settings_and_warmup(session: Session):
    settings = Settings(app_env="development", close_saved_search_id="saved_search_default")

    update_bot_settings(
        session,
        smart_view_id="saved_search_custom",
        outbound_pct=65,
        enabled_accounts=["setter-1@example.com"],
        auto_smart_view_enabled=True,
        auto_smart_view_id="saved_search_auto",
        auto_reply_rate_threshold=33,
        auto_last_run_at="2026-04-23T08:00:00+00:00",
        auto_last_result={"status": "ok", "imported": 2},
    )
    set_warmup_account_active(session, "warmup-1@example.com", active=True)

    persisted = get_bot_settings(session, settings)
    warmup_accounts = get_warmup_accounts(session)

    assert persisted["smart_view_id"] == "saved_search_custom"
    assert persisted["outbound_pct"] == 65
    assert persisted["enabled_accounts"] == ["setter-1@example.com"]
    assert persisted["auto_smart_view_enabled"] is True
    assert persisted["auto_smart_view_id"] == "saved_search_auto"
    assert persisted["auto_reply_rate_threshold"] == 33
    assert persisted["auto_last_run_at"] == "2026-04-23T08:00:00+00:00"
    assert persisted["auto_last_result"] == {"status": "ok", "imported": 2}
    assert "warmup-1@example.com" in warmup_accounts


def test_warmup_group_settings_persist(session: Session):
    update_warmup_group(
        WarmupGroupUpdate(
            enabled=True,
            jid="1234567890@g.us",
            chat_name="Setter Accounts",
            max_daily_per_account=1,
        ),
        session=session,
    )

    persisted = get_warmup_group_settings(session)

    assert persisted["enabled"] is True
    assert persisted["jid"] == "1234567890@g.us"
    assert persisted["chat_name"] == "Setter Accounts"
    assert persisted["max_daily_per_account"] == 1


@pytest.mark.asyncio
async def test_warmup_send_chat_is_disabled_after_disconnect_incident(session: Session):
    set_warmup_account_active(session, "warmup-1@example.com", active=True)
    session.commit()

    result = await warmup_send_chat(session=session)

    assert result["status"] == "disabled"
    assert result["sent"] == 0


@pytest.mark.asyncio
async def test_warmup_group_ping_sends_once_per_sender_per_day(session: Session):
    timelines = _DummyTimelinesClient()
    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=timelines,
        calendly_client=object(),
        agentic=object(),
    )
    update_warmup_group(
        WarmupGroupUpdate(enabled=True, jid="1234567890@g.us", max_daily_per_account=1),
        session=session,
    )

    first = await send_warmup_group_ping(
        WarmupGroupPingRequest(sender_email="setter-1@example.com"),
        orchestrator=orchestrator,
        session=session,
    )
    second = await send_warmup_group_ping(
        WarmupGroupPingRequest(sender_email="setter-1@example.com"),
        orchestrator=orchestrator,
        session=session,
    )

    assert first["status"] == "sent"
    assert first["sent"] == 1
    assert second["status"] == "rate_limited"
    assert len(timelines.group_sends) == 1
    assert timelines.group_sends[0]["jid"] == "1234567890@g.us"


@pytest.mark.asyncio
async def test_timelines_reconnect_accounts_marks_partner_config(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        dashboard_api,
        "get_settings",
        lambda: Settings(
            app_env="development",
            timelines_partner_id="partner_1",
            timelines_partner_jwt_secret="secret",
            timelines_partner_workspace_id="workspace_1",
        ),
    )
    orchestrator = SetterOrchestrator(
        session=None,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    payload = await timelines_reconnect_accounts(orchestrator=orchestrator)

    assert payload["configured"] is True
    assert any(account["email"] == "setter-1@example.com" for account in payload["accounts"])


@pytest.mark.asyncio
async def test_timelines_qr_generation_blocks_active_without_force(monkeypatch: pytest.MonkeyPatch):
    class _Partner:
        configured = True

        async def generate_user_qr(self, *, workspace_id: str, user_id: int, expires_in_hours: int):
            return {
                "workspace_id": workspace_id,
                "user_id": user_id,
                "qr_link": "https://qr.example.test/connect",
                "expires_at": "2026-05-20T12:00:00Z",
                "whatsapp_disconnected": False,
                "previous_qr_revoked": False,
            }

    monkeypatch.setattr(dashboard_api, "_partner_workspace_id", lambda _settings=None: "workspace_1")
    monkeypatch.setattr(dashboard_api, "_partner_client", lambda _settings=None: _Partner())
    monkeypatch.setattr(dashboard_api, "get_settings", lambda: Settings(app_env="development"))
    orchestrator = SetterOrchestrator(
        session=None,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    with pytest.raises(Exception):
        await generate_timelines_reconnect_qr(
            TimelinesQrRequest(email="setter-1@example.com", force=False),
            orchestrator=orchestrator,
        )
    qr = await generate_timelines_reconnect_qr(
        TimelinesQrRequest(email="setter-1@example.com", force=True),
        orchestrator=orchestrator,
    )

    assert qr["qr_link_embed"] == "https://qr.example.test/connect?display_mode=embedding"


def test_smart_view_capacity_respects_slider_and_existing_pending():
    accounts = [
        {"email": "setter-1@example.com", "status": "active", "remaining": 8},
        {"email": "setter-2@example.com", "status": "active", "remaining": 2},
        {"email": "setter-3@example.com", "status": "disconnected", "remaining": 9},
    ]

    capacity = _smart_view_capacity(
        accounts,
        {"enabled_accounts": ["setter-1@example.com", "setter-2@example.com"], "outbound_pct": 70},
        pending_candidates=4,
    )

    assert capacity["adjusted_capacity"] == 7
    assert capacity["available_slots"] == 3
    assert [item["email"] for item in capacity["selected_accounts"]] == [
        "setter-1@example.com",
        "setter-2@example.com",
    ]


@pytest.mark.asyncio
async def test_auto_smart_view_run_keeps_sending_until_daily_limit_when_rate_drops(session: Session, monkeypatch: pytest.MonkeyPatch):
    for idx in range(13):
        lead = Lead(
            close_lead_id=f"lead_auto_hist_{idx}",
            display_name=f"Historie {idx}",
            primary_phone=f"+4915200000{idx:02d}",
            in_scope=True,
        )
        session.add(lead)
        session.flush()
        session.add(ThreadState(lead_id=lead.id or 0, extra_state={"wa_account_name": "Casey"}))
        session.add(
            ConversationMessage(
                lead_id=lead.id or 0,
                direction="OUTBOUND",
                sender_identity="setter-1@example.com",
                text=f"Outbound {idx}",
                normalized_text=f"outbound {idx}",
                message_parts=[f"Outbound {idx}"],
            )
        )
        if idx < 4:
            session.add(
                ConversationMessage(
                    lead_id=lead.id or 0,
                    direction="INBOUND",
                    text=f"Inbound {idx}",
                    normalized_text=f"inbound {idx}",
                    message_parts=[f"Inbound {idx}"],
                )
            )
    session.commit()

    class _AutoCloseClient(_DummyCloseClient):
        def __init__(self):
            self.rows = {
                "lead_auto_1": {
                    "id": "lead_auto_1",
                    "display_name": "Auto Lead 1",
                    "status_label": "Qualifizierung",
                    "contacts": [{"phones": [{"phone": "+49 151 20000001"}], "emails": [{"email": "lead1@example.com"}]}],
                },
                "lead_auto_2": {
                    "id": "lead_auto_2",
                    "display_name": "Auto Lead 2",
                    "status_label": "Qualifizierung",
                    "contacts": [{"phones": [{"phone": "+49 151 20000002"}], "emails": [{"email": "lead2@example.com"}]}],
                },
            }

        async def search_saved_view(self, *_args, **_kwargs):
            return list(self.rows.values())

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return self.rows[lead_id]

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_AutoCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=30,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    imported = session.exec(select(Lead).where(Lead.close_lead_id.in_(["lead_auto_1", "lead_auto_2"]))).all()
    assert result["status"] == "ok"
    assert result["loaded"] == 2
    assert result["imported"] == 2
    assert result["sent_by_account"]["setter-1@example.com"] == 2
    assert result["skipped"].get("no_sender_capacity") is None
    assert len(imported) == 2
    assert session.exec(select(SmartViewCandidate)).all() == []


@pytest.mark.asyncio
async def test_auto_smart_view_run_scans_past_first_hundred_blocked_rows(session: Session, monkeypatch: pytest.MonkeyPatch):
    rows = []
    for idx in range(100):
        close_lead_id = f"lead_deep_existing_{idx}"
        rows.append(
            {
                "id": close_lead_id,
                "display_name": f"Existing Deep {idx}",
                "status_label": "Qualifizierung",
                "contacts": [{"phones": [{"phone": f"+49 151 3000{idx:04d}"}]}],
            }
        )
        session.add(
            Lead(
                close_lead_id=close_lead_id,
                display_name=f"Existing Deep {idx}",
                primary_phone=f"+491513000{idx:04d}",
                in_scope=True,
            )
        )
    rows.append(
        {
            "id": "lead_deep_eligible",
            "display_name": "Eligible Deep",
            "status_label": "Qualifizierung",
            "contacts": [{"phones": [{"phone": "+49 151 39999999"}], "emails": [{"email": "deep@example.com"}]}],
        }
    )
    session.commit()

    class _DeepScanCloseClient(_DummyCloseClient):
        def __init__(self):
            self.requested_limits: list[int] = []

        async def search_saved_view(self, *_args, **kwargs):
            requested_limit = int(kwargs.get("limit") or 0)
            self.requested_limits.append(requested_limit)
            return rows[:requested_limit]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return next(row for row in rows if row["id"] == lead_id)

    close_client = _DeepScanCloseClient()

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=close_client,
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert close_client.requested_limits == [dashboard_api.AUTO_SMART_VIEW_SCAN_LIMIT]
    assert result["loaded"] == 101
    assert result["skipped"]["existing_lead"] == 100
    assert result["imported"] == 1
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_deep_eligible")).first() is not None


@pytest.mark.asyncio
async def test_auto_smart_view_run_skips_excluded_saved_view_leads(session: Session, monkeypatch: pytest.MonkeyPatch):
    class _AutoCloseClient(_DummyCloseClient):
        def __init__(self):
            self.rows = {
                "lead_auto_excluded": {
                    "id": "lead_auto_excluded",
                    "display_name": "Auto Excluded",
                    "status_label": "Qualifizierung",
                    "contacts": [{"phones": [{"phone": "+49 151 40000001"}]}],
                },
                "lead_auto_allowed": {
                    "id": "lead_auto_allowed",
                    "display_name": "Auto Allowed",
                    "status_label": "Qualifizierung",
                    "contacts": [{"phones": [{"phone": "+49 151 40000002"}]}],
                },
            }

        async def search_saved_view(self, *_args, **_kwargs):
            return list(self.rows.values())

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return self.rows[lead_id]

        async def lead_in_saved_view(self, _saved_search_id, lead_id, *_args, **_kwargs):
            return lead_id == "lead_auto_excluded"

    async def _noop_auto_generate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_AutoCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )

    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["loaded"] == 2
    assert result["imported"] == 1
    assert result["skipped"]["excluded_smart_view"] == 1
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_auto_excluded")).first() is None
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_auto_allowed")).first() is not None


@pytest.mark.asyncio
async def test_auto_smart_view_run_imports_pending_sync_candidate(session: Session, monkeypatch: pytest.MonkeyPatch):
    class _PendingCandidateCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_pending_sync",
                "display_name": "Pending Sync",
                "status_label": "Qualifizierung",
                "contacts": [{"phones": [{"phone": "+49 151 40000003"}], "emails": [{"email": "pending@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)
    session.add(
        SmartViewCandidate(
            smart_view_id="save_auto_prod",
            close_lead_id="lead_pending_sync",
            display_name="Pending Sync",
            primary_phone="+49 151 40000003",
            status_label="Qualifizierung",
            suggested_sender_email="setter-1@example.com",
            status=SmartViewCandidateStatus.PENDING,
        )
    )

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_PendingCandidateCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    candidate = session.exec(select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == "lead_pending_sync")).one()
    imported = session.exec(select(Lead).where(Lead.close_lead_id == "lead_pending_sync")).one()
    assert result["imported"] == 1
    assert result["skipped"].get("pending_manual_candidate") is None
    assert candidate.status == SmartViewCandidateStatus.IMPORTED
    assert candidate.imported_lead_id == imported.id
    assert candidate.selected_sender_email == "setter-1@example.com"


@pytest.mark.asyncio
async def test_auto_smart_view_run_rejects_open_opportunity_candidate(session: Session, monkeypatch: pytest.MonkeyPatch):
    class _ActiveSalesCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_active_sales",
                "display_name": "Aktive Terminierung",
                "status_label": "Terminierung",
                "opportunities": [{"id": "opp_active", "status_type": "active"}],
                "contacts": [{"phones": [{"phone": "+49 151 40000004"}], "emails": [{"email": "active@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)
    session.add(
        SmartViewCandidate(
            smart_view_id="save_auto_prod",
            close_lead_id="lead_active_sales",
            display_name="Aktive Terminierung",
            primary_phone="+49 151 40000004",
            status_label="Terminierung",
            raw_snapshot={"opportunities": [{"id": "opp_active", "status_type": "active"}]},
            suggested_sender_email="setter-1@example.com",
            status=SmartViewCandidateStatus.PENDING,
        )
    )

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_ActiveSalesCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    candidate = session.exec(select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == "lead_active_sales")).one()
    assert result["imported"] == 0
    assert result["skipped"]["active_sales_process"] == 1
    assert candidate.status == SmartViewCandidateStatus.REJECTED
    assert candidate.last_error == "active_sales_process"
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_active_sales")).first() is None


@pytest.mark.asyncio
async def test_auto_smart_view_run_allows_old_closed_sales_activity(session: Session, monkeypatch: pytest.MonkeyPatch):
    old_activity_at = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()

    class _OldActivityCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_old_sales_activity",
                "display_name": "Old Sales Activity",
                "status_label": "Terminierung",
                "opportunities": [{"id": "opp_lost", "status_type": "lost"}],
                "tasks": [],
                "contacts": [{"phones": [{"phone": "+49 151 40000104"}], "emails": [{"email": "old-sales@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

        async def get_recent_activities(self, *_args, **_kwargs):
            return [{"_type": "Meeting", "date_created": old_activity_at, "text": "Alter Skalierungs-Call"}]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)
    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_OldActivityCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["imported"] == 1
    assert result["skipped"].get("active_sales_process") is None
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_old_sales_activity")).first() is not None


@pytest.mark.asyncio
async def test_auto_smart_view_run_rejects_recent_sales_activity(session: Session, monkeypatch: pytest.MonkeyPatch):
    recent_activity_at = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()

    class _RecentActivityCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_recent_sales_activity",
                "display_name": "Recent Sales Activity",
                "status_label": "Terminierung",
                "opportunities": [{"id": "opp_lost", "status_type": "lost"}],
                "tasks": [],
                "contacts": [{"phones": [{"phone": "+49 151 40000105"}], "emails": [{"email": "recent-sales@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

        async def get_recent_activities(self, *_args, **_kwargs):
            return [{"_type": "Meeting", "date_created": recent_activity_at, "text": "Aktueller Skalierungs-Call"}]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)
    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_RecentActivityCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["imported"] == 0
    assert result["skipped"]["active_sales_process"] == 1
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_recent_sales_activity")).first() is None


@pytest.mark.asyncio
async def test_auto_smart_view_run_allows_status_label_without_sales_signals(session: Session, monkeypatch: pytest.MonkeyPatch):
    class _StatusOnlyCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_status_only",
                "display_name": "Status Only",
                "status_label": "Terminierung",
                "opportunities": [],
                "tasks": [],
                "contacts": [{"phones": [{"phone": "+49 151 40000005"}], "emails": [{"email": "status@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)
    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_StatusOnlyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["imported"] == 1
    assert result["skipped"].get("active_sales_process") is None
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_status_only")).first() is not None


@pytest.mark.asyncio
async def test_auto_smart_view_run_reevaluates_old_active_sales_reject(session: Session, monkeypatch: pytest.MonkeyPatch):
    class _ReevaluatedCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_old_status_reject",
                "display_name": "Old Status Reject",
                "status_label": "Abschluss",
                "opportunities": [],
                "tasks": [],
                "contacts": [{"phones": [{"phone": "+49 151 40000006"}], "emails": [{"email": "old-reject@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None

    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)
    session.add(
        SmartViewCandidate(
            smart_view_id="save_auto_prod",
            close_lead_id="lead_old_status_reject",
            display_name="Old Status Reject",
            primary_phone="+49 151 40000006",
            status_label="Abschluss",
            status=SmartViewCandidateStatus.REJECTED,
            last_error="active_sales_process",
        )
    )
    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_ReevaluatedCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    candidate = session.exec(select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == "lead_old_status_reject")).one()
    assert result["imported"] == 1
    assert result["skipped"].get("rejected_cooldown") is None
    assert candidate.status == SmartViewCandidateStatus.IMPORTED
    assert candidate.last_error is None


@pytest.mark.asyncio
async def test_auto_smart_view_run_keeps_baseline_capacity_below_threshold(session: Session, monkeypatch: pytest.MonkeyPatch):
    for idx in range(10):
        lead = Lead(
            close_lead_id=f"lead_low_hist_{idx}",
            display_name=f"Niedrig {idx}",
            primary_phone=f"+4915300000{idx:02d}",
            in_scope=True,
        )
        session.add(lead)
        session.flush()
        session.add(ThreadState(lead_id=lead.id or 0, extra_state={"wa_account_name": "Casey"}))
        session.add(
            ConversationMessage(
                lead_id=lead.id or 0,
                direction="OUTBOUND",
                sender_identity="setter-1@example.com",
                text=f"Outbound {idx}",
                normalized_text=f"outbound-low {idx}",
                message_parts=[f"Outbound {idx}"],
            )
        )
        if idx < 2:
            session.add(
                ConversationMessage(
                    lead_id=lead.id or 0,
                    direction="INBOUND",
                    text=f"Inbound {idx}",
                    normalized_text=f"inbound-low {idx}",
                    message_parts=[f"Inbound {idx}"],
                )
            )
    session.commit()

    class _LowRateCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_low_auto",
                "display_name": "Low Auto",
                "status_label": "Qualifizierung",
                "contacts": [{"phones": [{"phone": "+49 151 29999999"}], "emails": [{"email": "low@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_LowRateCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=30,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["imported"] == 1
    assert result["skipped"].get("no_sender_capacity") is None
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_low_auto")).first() is not None


@pytest.mark.asyncio
async def test_auto_smart_view_run_distributes_across_multiple_accounts(session: Session, monkeypatch: pytest.MonkeyPatch):
    for owner_email, account_name in (
        ("setter-1@example.com", "Casey"),
        ("setter-2@example.com", "Jordan"),
    ):
        for idx in range(6):
            lead = Lead(
                close_lead_id=f"{owner_email}-lead-{idx}",
                display_name=f"{account_name} {idx}",
                primary_phone=f"+49154000{idx}{0 if owner_email.startswith('david') else 1}",
                in_scope=True,
            )
            session.add(lead)
            session.flush()
            session.add(ThreadState(lead_id=lead.id or 0, extra_state={"wa_account_name": account_name}))
            session.add(
                ConversationMessage(
                    lead_id=lead.id or 0,
                    direction="OUTBOUND",
                    sender_identity=owner_email,
                    text=f"Outbound {account_name} {idx}",
                    normalized_text=f"outbound {account_name.lower()} {idx}",
                    message_parts=[f"Outbound {account_name} {idx}"],
                )
            )
            if idx < 3:
                session.add(
                    ConversationMessage(
                        lead_id=lead.id or 0,
                        direction="INBOUND",
                        text=f"Inbound {account_name} {idx}",
                        normalized_text=f"inbound {account_name.lower()} {idx}",
                        message_parts=[f"Inbound {account_name} {idx}"],
                    )
                )
    session.commit()

    class _MultiAutoCloseClient(_DummyCloseClient):
        def __init__(self):
            self.rows = {
                f"lead_multi_{idx}": {
                    "id": f"lead_multi_{idx}",
                    "display_name": f"Lead Multi {idx}",
                    "status_label": "Qualifizierung",
                    "contacts": [{"phones": [{"phone": f"+49 151 3100000{idx}"}], "emails": [{"email": f"multi{idx}@example.com"}]}],
                }
                for idx in range(3)
            }

        async def search_saved_view(self, *_args, **_kwargs):
            return list(self.rows.values())

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return self.rows[lead_id]

    class _DavidRouvenTimelinesClient:
        async def workspace_teammates(self):
            return [
                {"email": "setter-1@example.com", "name": "Casey", "whatsapp_accounts": [{"phone": "+15550001003", "status": "active", "id": "wa_demo_1"}]},
                {"email": "setter-2@example.com", "name": "Jordan", "whatsapp_accounts": [{"phone": "+15550001002", "status": "active", "id": "wa_demo_2"}]},
            ]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_MultiAutoCloseClient(),
        timelines_client=_DavidRouvenTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=30,
        enabled_accounts=["setter-1@example.com", "setter-2@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["imported"] == 3
    assert result["sent_by_account"]["setter-1@example.com"] == 2
    assert result["sent_by_account"]["setter-2@example.com"] == 1


@pytest.mark.asyncio
async def test_auto_smart_view_run_respects_daily_limit(session: Session, monkeypatch: pytest.MonkeyPatch):
    for idx in range(20):
        lead = Lead(
            close_lead_id=f"lead_daylimit_hist_{idx}",
            display_name=f"Daylimit {idx}",
            primary_phone=f"+4915600000{idx:02d}",
            in_scope=True,
        )
        session.add(lead)
        session.flush()
        session.add(ThreadState(lead_id=lead.id or 0, extra_state={"wa_account_name": "Casey"}))
        session.add(
            ConversationMessage(
                lead_id=lead.id or 0,
                direction="OUTBOUND",
                sender_identity="setter-1@example.com",
                text=f"Outbound {idx}",
                normalized_text=f"daylimit outbound {idx}",
                message_parts=[f"Outbound {idx}"],
            )
        )
        if idx < 15:
            session.add(
                ConversationMessage(
                    lead_id=lead.id or 0,
                    direction="INBOUND",
                    text=f"Inbound {idx}",
                    normalized_text=f"daylimit inbound {idx}",
                    message_parts=[f"Inbound {idx}"],
                )
            )
        sent = ScheduledMessage(
            lead_id=lead.id or 0,
            intent=MessageIntent.OPENER,
            stage="opener",
            sender_identity="setter-1@example.com",
            message_text="Schon gesendet",
            message_parts=["Schon gesendet"],
            status=ScheduledMessageStatus.SENT,
            sent_at=datetime.now(timezone.utc).replace(tzinfo=None),
            due_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        session.add(sent)
    session.commit()

    class _DailyLimitCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_daily_limit_auto",
                "display_name": "Daily Limit Auto",
                "status_label": "Qualifizierung",
                "contacts": [{"phones": [{"phone": "+49 151 45555555"}], "emails": [{"email": "limit@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DailyLimitCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=30,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["imported"] == 0
    assert result["skipped"]["no_sender_capacity"] == 1


@pytest.mark.asyncio
async def test_auto_smart_view_run_respects_reserved_pending_openers_today(session: Session, monkeypatch: pytest.MonkeyPatch):
    for idx in range(20):
        lead = Lead(
            close_lead_id=f"lead_pending_limit_hist_{idx}",
            display_name=f"Pending Limit {idx}",
            primary_phone=f"+4915700000{idx:02d}",
            in_scope=True,
        )
        session.add(lead)
        session.flush()
        session.add(ThreadState(lead_id=lead.id or 0, extra_state={"wa_account_name": "Casey"}))
        session.add(
            ConversationMessage(
                lead_id=lead.id or 0,
                direction="OUTBOUND",
                sender_identity="setter-1@example.com",
                text=f"Outbound {idx}",
                normalized_text=f"pending-limit outbound {idx}",
                message_parts=[f"Outbound {idx}"],
            )
        )
        if idx < 15:
            session.add(
                ConversationMessage(
                    lead_id=lead.id or 0,
                    direction="INBOUND",
                    text=f"Inbound {idx}",
                    normalized_text=f"pending-limit inbound {idx}",
                    message_parts=[f"Inbound {idx}"],
                )
            )
        pending = ScheduledMessage(
            lead_id=lead.id or 0,
            intent=MessageIntent.OPENER,
            stage="opener",
            sender_identity="setter-1@example.com",
            message_text="Schon in Queue",
            message_parts=["Schon in Queue"],
            status=ScheduledMessageStatus.PENDING,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            due_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        session.add(pending)
    session.commit()

    class _PendingLimitCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_pending_limit_auto",
                "display_name": "Pending Limit Auto",
                "status_label": "Qualifizierung",
                "contacts": [{"phones": [{"phone": "+49 151 46666666"}], "emails": [{"email": "pending-limit@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_PendingLimitCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=30,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["imported"] == 0
    assert result["skipped"]["no_sender_capacity"] == 1
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_pending_limit_auto")).first() is None


@pytest.mark.asyncio
async def test_auto_smart_view_run_stops_when_system_is_paused(session: Session, monkeypatch: pytest.MonkeyPatch):
    class _PausedAutoCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_paused_auto",
                "display_name": "Paused Auto",
                "status_label": "Qualifizierung",
                "contacts": [{"phones": [{"phone": "+49 151 47777770"}], "emails": [{"email": "paused-auto@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_PausedAutoCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    set_system_pause(session, paused=True, pause_until=datetime.now(timezone.utc) + timedelta(hours=2))
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["status"] == "system_paused"
    assert result["imported"] == 0
    assert result["pause_until"]
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_paused_auto")).first() is None


@pytest.mark.asyncio
async def test_auto_smart_view_run_allows_cold_resource_signup_despite_sales_activity(session: Session, monkeypatch: pytest.MonkeyPatch):
    class _ColdResourceCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_cold_resource",
                "display_name": "SwissFlyForward",
                "status_label": "Qualifizierung",
                "description": "Lead Funnel Vorlage",
                "contacts": [{"phones": [{"phone": "+49 151 47777777"}], "emails": [{"email": "info@swissflyforward.de"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

        async def get_recent_activities(self, *_args, **_kwargs):
            return [
                {"_type": "Note", "note": "Lead Funnel Vorlage eingetragen"},
                {"_type": "Call", "note": "Keiner erreicht"},
            ]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_ColdResourceCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    imported = session.exec(select(Lead).where(Lead.close_lead_id == "lead_cold_resource")).first()
    assert result["imported"] == 1
    assert imported is not None
    thread = session.exec(select(ThreadState).where(ThreadState.lead_id == imported.id)).one()
    assert thread.extra_state["smart_view_auto_imported"] is True


@pytest.mark.asyncio
async def test_auto_smart_view_run_blocks_real_manual_context(session: Session, monkeypatch: pytest.MonkeyPatch):
    class _ManualContextCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_manual_context",
                "display_name": "Manuell",
                "status_label": "Qualifizierung",
                "contacts": [{"phones": [{"phone": "+49 151 48888888"}], "emails": [{"email": "manual@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

        async def get_recent_activities(self, *_args, **_kwargs):
            return [{
                "_type": "Note",
                "note": "Casey hat heute manuell qualifiziert",
                "date_created": datetime.now(timezone.utc).isoformat(),
            }]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_ManualContextCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert result["imported"] == 0
    assert result["skipped"]["fresh_sales_activity"] == 1
    assert session.exec(select(Lead).where(Lead.close_lead_id == "lead_manual_context")).first() is None


@pytest.mark.asyncio
async def test_auto_smart_view_run_is_idempotent_same_day(session: Session, monkeypatch: pytest.MonkeyPatch):
    class _IdempotentCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [{
                "id": "lead_auto_once",
                "display_name": "Auto Once",
                "status_label": "Qualifizierung",
                "contacts": [{"phones": [{"phone": "+49 151 49999999"}], "emails": [{"email": "once@example.com"}]}],
            }]

        async def get_lead(self, lead_id, *_args, **_kwargs):
            return (await self.search_saved_view())[0]

    async def _noop_auto_generate(*_args, **_kwargs):
        return None
    monkeypatch.setattr(dashboard_api, "_auto_generate_opener", _noop_auto_generate)

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_IdempotentCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )
    update_bot_settings(
        session,
        auto_smart_view_enabled=True,
        auto_smart_view_id="save_auto_prod",
        auto_reply_rate_threshold=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    first = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)
    second = await run_auto_smart_view_outbound(orchestrator=orchestrator, session=session)

    assert first["imported"] == 1
    assert second["imported"] == 0
    assert second["skipped"]["existing_lead"] == 1


@pytest.mark.asyncio
async def test_pull_smart_view_candidates_stages_only_pending_candidates(session: Session):
    class _SmartViewCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [
                {
                    "id": "lead_stage_1",
                    "display_name": "Neue Chance",
                    "status_label": "Qualifizierung",
                    "html_url": "https://app.close.com/lead/lead_stage_1",
                    "contacts": [
                        {
                            "phones": [{"phone": "+49 151 23456789"}],
                            "emails": [{"email": "neu@example.com"}],
                        }
                    ],
                }
            ]

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_SmartViewCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    update_bot_settings(
        session,
        smart_view_id="save_real_prod",
        outbound_pct=100,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await pull_smart_view_candidates_into_stage(
        orchestrator=orchestrator,
        session=session,
    )

    staged = session.exec(select(SmartViewCandidate)).all()

    assert result["status"] == "staged"
    assert result["staged"] == 1
    assert session.exec(select(Lead)).all() == []
    assert len(staged) == 1
    assert staged[0].status == SmartViewCandidateStatus.PENDING
    assert staged[0].suggested_sender_email == "setter-1@example.com"


@pytest.mark.asyncio
async def test_pull_smart_view_candidates_skips_excluded_saved_view_leads(session: Session):
    class _SmartViewCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [
                {
                    "id": "lead_excluded_stage",
                    "display_name": "Schon im Vertrieb",
                    "status_label": "Qualifizierung",
                    "contacts": [{"phones": [{"phone": "+49 151 99900001"}]}],
                },
                {
                    "id": "lead_allowed_stage",
                    "display_name": "Neue Chance",
                    "status_label": "Qualifizierung",
                    "contacts": [{"phones": [{"phone": "+49 151 99900002"}]}],
                },
            ]

        async def lead_in_saved_view(self, _saved_search_id, lead_id, *_args, **_kwargs):
            return lead_id == "lead_excluded_stage"

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_SmartViewCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    update_bot_settings(
        session,
        smart_view_id="save_real_prod",
        outbound_pct=100,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await pull_smart_view_candidates_into_stage(
        orchestrator=orchestrator,
        session=session,
    )

    staged = session.exec(select(SmartViewCandidate)).all()
    assert result["staged"] == 1
    assert result["skipped_excluded_smart_view"] == 1
    assert [candidate.close_lead_id for candidate in staged] == ["lead_allowed_stage"]


@pytest.mark.asyncio
async def test_import_close_lead_blocks_excluded_saved_view_lead(session: Session):
    class _ImportCloseClient(_DummyCloseClient):
        async def lead_in_saved_view(self, _saved_search_id, lead_id, *_args, **_kwargs):
            return lead_id == "lead_excluded_import"

        async def get_lead(self, *_args, **_kwargs):
            raise AssertionError("Excluded leads must be blocked before get_lead")

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_ImportCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    result = await _import_close_lead(
        close_lead_id="lead_excluded_import",
        sender_email="setter-1@example.com",
        orchestrator=orchestrator,
        session=session,
        import_source="manual_import",
    )

    assert result["blocked_reason"] == "excluded_smart_view"
    assert session.exec(select(Lead)).all() == []


@pytest.mark.asyncio
async def test_wa_accounts_payload_prefers_timelines_owner_name(session: Session):
    class _NamedTimelinesClient:
        async def workspace_teammates(self):
            return [
                {
                    "email": "warmup-4@example.com",
                    "whatsapp_accounts": [
                        {
                            "id": "wa_4",
                            "phone": "+491631073870",
                            "status": "active",
                            "owner_name": "Casey Setter 4",
                            "account_name": "Casey Setter",
                        }
                    ],
                }
            ]

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=_NamedTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    payload = await _wa_accounts_payload(orchestrator, session)

    assert payload[0]["name"] == "Casey Setter 4"


@pytest.mark.asyncio
async def test_pull_smart_view_candidates_skips_recently_rejected_candidates(session: Session):
    class _SmartViewCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [
                {
                    "id": "lead_reject_1",
                    "display_name": "Abgelehnter Lead",
                    "status_label": "Qualifizierung",
                    "html_url": "https://app.close.com/lead/lead_reject_1",
                    "contacts": [
                        {
                            "phones": [{"phone": "+49 151 11111111"}],
                            "emails": [{"email": "reject@example.com"}],
                        }
                    ],
                }
            ]

    session.add(
        SmartViewCandidate(
            smart_view_id="save_real_prod",
            close_lead_id="lead_reject_1",
            display_name="Abgelehnter Lead",
            primary_phone="+4915111111111",
            primary_email="reject@example.com",
            status=SmartViewCandidateStatus.REJECTED,
            updated_at=datetime.now(timezone.utc),
        )
    )
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_SmartViewCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    update_bot_settings(
        session,
        smart_view_id="save_real_prod",
        outbound_pct=100,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await pull_smart_view_candidates_into_stage(
        orchestrator=orchestrator,
        session=session,
    )

    candidate = session.exec(select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == "lead_reject_1")).one()

    assert result["staged"] == 0
    assert result["skipped_rejected_cooldown"] == 1
    assert candidate.status == SmartViewCandidateStatus.REJECTED


@pytest.mark.asyncio
async def test_reject_smart_view_candidate_stages_replacement(session: Session):
    class _SmartViewCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [
                {
                    "id": "lead_reject_a",
                    "display_name": "Lead A",
                    "status_label": "Qualifizierung",
                    "html_url": "https://app.close.com/lead/lead_reject_a",
                    "contacts": [
                        {
                            "phones": [{"phone": "+49 151 20000001"}],
                            "emails": [{"email": "a@example.com"}],
                        }
                    ],
                },
                {
                    "id": "lead_reject_b",
                    "display_name": "Lead B",
                    "status_label": "Qualifizierung",
                    "html_url": "https://app.close.com/lead/lead_reject_b",
                    "contacts": [
                        {
                            "phones": [{"phone": "+49 151 20000002"}],
                            "emails": [{"email": "b@example.com"}],
                        }
                    ],
                },
            ]

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_SmartViewCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    update_bot_settings(
        session,
        smart_view_id="save_real_prod",
        outbound_pct=100,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    first_pull = await pull_smart_view_candidates_into_stage(
        orchestrator=orchestrator,
        session=session,
        max_stage=1,
    )
    assert first_pull["staged"] == 1

    candidate_a = session.exec(
        select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == "lead_reject_a")
    ).one()

    result = await reject_smart_view_candidate(
        candidate_id=candidate_a.id or 0,
        orchestrator=orchestrator,
        session=session,
    )

    rejected = session.get(SmartViewCandidate, candidate_a.id)
    replacement = session.exec(
        select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == "lead_reject_b")
    ).one()

    assert result["status"] == "rejected"
    assert result["replacement_staged"] == 1
    assert rejected.status == SmartViewCandidateStatus.REJECTED
    assert replacement.status == SmartViewCandidateStatus.PENDING


@pytest.mark.asyncio
async def test_reject_smart_view_candidate_persists_even_without_refill_capacity(session: Session):
    class _SmartViewCloseClient(_DummyCloseClient):
        async def search_saved_view(self, *_args, **_kwargs):
            return [
                {
                    "id": "lead_reject_capacity",
                    "display_name": "Lead Capacity",
                    "status_label": "Qualifizierung",
                    "html_url": "https://app.close.com/lead/lead_reject_capacity",
                    "contacts": [
                        {
                            "phones": [{"phone": "+49 151 20000003"}],
                            "emails": [{"email": "capacity@example.com"}],
                        }
                    ],
                }
            ]

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_SmartViewCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    update_bot_settings(
        session,
        smart_view_id="save_real_prod",
        outbound_pct=100,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    first_pull = await pull_smart_view_candidates_into_stage(
        orchestrator=orchestrator,
        session=session,
        max_stage=1,
    )
    assert first_pull["staged"] == 1

    candidate = session.exec(
        select(SmartViewCandidate).where(SmartViewCandidate.close_lead_id == "lead_reject_capacity")
    ).one()

    update_bot_settings(
        session,
        smart_view_id="save_real_prod",
        outbound_pct=0,
        enabled_accounts=["setter-1@example.com"],
    )
    session.commit()

    result = await reject_smart_view_candidate(
        candidate_id=candidate.id or 0,
        orchestrator=orchestrator,
        session=session,
    )

    rejected = session.get(SmartViewCandidate, candidate.id)

    assert result["status"] == "rejected"
    assert result["replacement_staged"] == 0
    assert rejected.status == SmartViewCandidateStatus.REJECTED


def test_system_pause_auto_resumes_after_expiry(session: Session):
    expired = datetime.now(timezone.utc) - timedelta(minutes=1)
    set_system_pause(session, paused=True, pause_until=expired)

    paused, pause_until = is_system_paused(session)

    assert paused is False
    assert pause_until is None


def test_inbound_job_queue_coalesces_multiple_messages_for_same_lead(session: Session):
    lead = Lead(
        close_lead_id="lead_1",
        display_name="Max Beispiel",
        primary_phone="+49123456789",
        in_scope=True,
    )
    session.add(lead)
    session.flush()

    orchestrator = _build_orchestrator(session)
    first = orchestrator._queue_or_refresh_inbound_reply_job(
        lead_id=lead.id or 0,
        chat_id="chat_1",
        dedupe_key="event_a",
    )
    second = orchestrator._queue_or_refresh_inbound_reply_job(
        lead_id=lead.id or 0,
        chat_id="chat_1",
        dedupe_key="event_b",
    )
    session.flush()

    jobs = session.exec(select(InboundReplyJob)).all()

    assert first.id == second.id
    assert len(jobs) == 1
    assert jobs[0].latest_event_dedupe_key == "event_b"
    assert jobs[0].meta["coalesced_count"] == 1


def test_chat_pause_handles_naive_iso_timestamp_without_comparison_error():
    thread = ThreadState(
        lead_id=1,
        extra_state={"chat_paused_until": (datetime.now() + timedelta(hours=1)).isoformat()},
    )

    assert _is_chat_paused(thread) is True


def test_has_upcoming_meeting_ignores_scheduling_todo_tasks(session: Session):
    orchestrator = _build_orchestrator(session)

    assert orchestrator._has_upcoming_meeting(
        {
            "tasks": [
                {
                    "text": "Skalierungscall terminieren",
                    "is_complete": False,
                    "due_date": "2026-02-04",
                }
            ]
        }
    ) is False


def test_has_upcoming_meeting_accepts_real_future_meeting_task(session: Session):
    orchestrator = _build_orchestrator(session)
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).date().isoformat()

    assert orchestrator._has_upcoming_meeting(
        {
            "tasks": [
                {
                    "text": "Strategie Call mit Lead",
                    "is_complete": False,
                    "due_date": tomorrow,
                }
            ]
        }
    ) is True


@pytest.mark.asyncio
async def test_manual_timelines_outbound_sets_handoff_and_resume_clears_it(session: Session):
    lead = Lead(
        close_lead_id="lead_manual",
        display_name="Riley Beispiel",
        primary_phone="+49111222333",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0)
    session.add(thread)
    session.commit()

    orchestrator = _build_orchestrator(session)
    payload = TimelineIncomingPayload(
        message_uid="msg_manual_1",
        phone=lead.primary_phone,
        text="Ich übernehme hier kurz.",
        chat_id="chat_manual",
        from_me=True,
        payload={
            "chat": {
                "responsible_email": "setter-1@example.com",
                "responsible_name": "Casey",
            }
        },
    )

    result = await orchestrator.process_timelines_incoming(payload)
    session.refresh(thread)

    assert result["status"] == "tracked_outbound"
    assert thread.handed_off is True
    assert thread.extra_state["manual_handoff_name"] == "Casey"

    outbound = session.exec(select(ConversationMessage).where(ConversationMessage.lead_id == lead.id)).all()
    assert len(outbound) == 1
    assert outbound[0].external_message_id == "msg_manual_1"
    assert outbound[0].sender_identity == "setter-1@example.com"
    assert outbound[0].meta["source"] == "manual_timelines"

    resume_chat(lead.id or 0, session=session)
    session.flush()
    session.refresh(thread)
    assert thread.handed_off is False
    assert "manual_handoff_name" not in thread.extra_state


@pytest.mark.asyncio
async def test_manual_timelines_webhook_reconciles_recent_send_now_log(session: Session):
    lead = Lead(
        close_lead_id="lead_reconcile",
        display_name="Jakob Beispiel",
        primary_phone="+4366475101412",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(
        lead_id=lead.id or 0,
        touchpoints_count=1,
    )
    session.add(thread)
    session.add(
        ConversationMessage(
            lead_id=lead.id or 0,
            direction="outbound",
            sender_identity="setter-1@example.com",
            text="Das hoert sich solide an.",
            normalized_text="das hoert sich solide an.",
            message_parts=["Das hoert sich solide an."],
            meta={"manually_sent": True},
        )
    )
    session.commit()

    orchestrator = _build_orchestrator(session)
    payload = TimelineIncomingPayload(
        message_uid="msg_confirm_1",
        phone=lead.primary_phone,
        text="Das hoert sich solide an.",
        chat_id="chat_manual",
        from_me=True,
        payload={
            "chat": {
                "responsible_email": "setter-1@example.com",
                "responsible_name": "Casey",
            }
        },
    )

    result = await orchestrator.process_timelines_incoming(payload)
    outbound = session.exec(select(ConversationMessage).where(ConversationMessage.lead_id == lead.id)).all()
    session.refresh(thread)

    assert result["status"] == "tracked_outbound"
    assert result["handed_off"] is False
    assert len(outbound) == 1
    assert outbound[0].external_message_id == "msg_confirm_1"
    assert outbound[0].meta["source"] == "manual_timelines"
    assert thread.handed_off is False
    assert thread.touchpoints_count == 1


def test_build_messages_collapses_send_now_plus_webhook_duplicate():
    first = ConversationMessage(
        id=1,
        lead_id=1,
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Das hoert sich solide an.",
        normalized_text="das hoert sich solide an.",
        message_parts=["Das hoert sich solide an."],
        meta={"manually_sent": True},
        created_at=datetime(2026, 4, 1, 9, 54, 39),
    )
    second = ConversationMessage(
        id=2,
        lead_id=1,
        external_message_id="uid_1",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Das hoert sich solide an.",
        normalized_text="das hoert sich solide an.",
        message_parts=["Das hoert sich solide an."],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 9, 54, 41),
    )

    payloads = _build_messages([second, first])

    assert len(payloads) == 1
    assert payloads[0]["external_message_id"] == "uid_1"


def test_build_messages_collapses_split_manual_send_when_timeline_parts_exist():
    webhook_first = ConversationMessage(
        id=1,
        lead_id=1,
        external_message_id="uid_part_1",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Guter Plan. Meistens hakt es am Ende ja daran, dass man zwar Leute hat, aber die Prozesse trotzdem noch deine taegliche Steuerung brauchen",
        normalized_text="guter plan. meistens hakt es am ende ja daran, dass man zwar leute hat, aber die prozesse trotzdem noch deine taegliche steuerung brauchen",
        message_parts=["Guter Plan. Meistens hakt es am Ende ja daran, dass man zwar Leute hat, aber die Prozesse trotzdem noch deine taegliche Steuerung brauchen"],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 10, 51, 12),
    )
    aggregate = ConversationMessage(
        id=2,
        lead_id=1,
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Guter Plan. Meistens hakt es am Ende ja daran, dass man zwar Leute hat, aber die Prozesse trotzdem noch deine taegliche Steuerung brauchen\nBaut ihr gerade eher interne Strukturen auf oder soll die Kundengewinnung ohne dein Zutun funktionieren?",
        normalized_text="guter plan. meistens hakt es am ende ja daran, dass man zwar leute hat, aber die prozesse trotzdem noch deine taegliche steuerung brauchen baut ihr gerade eher interne strukturen auf oder soll die kundengewinnung ohne dein zutun funktionieren?",
        message_parts=[
            "Guter Plan. Meistens hakt es am Ende ja daran, dass man zwar Leute hat, aber die Prozesse trotzdem noch deine taegliche Steuerung brauchen",
            "Baut ihr gerade eher interne Strukturen auf oder soll die Kundengewinnung ohne dein Zutun funktionieren?",
        ],
        meta={"manually_sent": True},
        created_at=datetime(2026, 4, 1, 10, 51, 13),
    )
    webhook_second = ConversationMessage(
        id=3,
        lead_id=1,
        external_message_id="uid_part_2",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Baut ihr gerade eher interne Strukturen auf oder soll die Kundengewinnung ohne dein Zutun funktionieren?",
        normalized_text="baut ihr gerade eher interne strukturen auf oder soll die kundengewinnung ohne dein zutun funktionieren?",
        message_parts=["Baut ihr gerade eher interne Strukturen auf oder soll die Kundengewinnung ohne dein Zutun funktionieren?"],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 10, 51, 16),
    )

    payloads = _build_messages([webhook_second, aggregate, webhook_first])

    assert len(payloads) == 2
    assert [item["external_message_id"] for item in payloads] == ["uid_part_1", "uid_part_2"]
    assert [item["text"] for item in payloads] == [
        "Guter Plan. Meistens hakt es am Ende ja daran, dass man zwar Leute hat, aber die Prozesse trotzdem noch deine taegliche Steuerung brauchen",
        "Baut ihr gerade eher interne Strukturen auf oder soll die Kundengewinnung ohne dein Zutun funktionieren?",
    ]


def test_build_messages_collapses_split_scheduled_send_when_timeline_parts_exist():
    webhook_first = ConversationMessage(
        id=1,
        lead_id=1,
        external_message_id="uid_sched_part_1",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Meistens ist das ja der Punkt, an dem man die Prozesse so glattzieht, dass sie auch ohne dich funktionieren.",
        normalized_text="meistens ist das ja der punkt, an dem man die prozesse so glattzieht, dass sie auch ohne dich funktionieren.",
        message_parts=["Meistens ist das ja der Punkt, an dem man die Prozesse so glattzieht, dass sie auch ohne dich funktionieren."],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 14, 0, 9),
    )
    aggregate = ConversationMessage(
        id=2,
        lead_id=1,
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Meistens ist das ja der Punkt, an dem man die Prozesse so glattzieht, dass sie auch ohne dich funktionieren.\nSollen die neuen Strukturen auch direkt die Akquise systematisieren oder konzentrierst du dich erst mal rein auf die Abwicklung?",
        normalized_text="meistens ist das ja der punkt, an dem man die prozesse so glattzieht, dass sie auch ohne dich funktionieren. sollen die neuen strukturen auch direkt die akquise systematisieren oder konzentrierst du dich erst mal rein auf die abwicklung?",
        message_parts=[
            "Meistens ist das ja der Punkt, an dem man die Prozesse so glattzieht, dass sie auch ohne dich funktionieren.",
            "Sollen die neuen Strukturen auch direkt die Akquise systematisieren oder konzentrierst du dich erst mal rein auf die Abwicklung?",
        ],
        meta={"chat_id": "52083524", "delay_mode": "hot_conversation", "delay_minutes": 1, "manager_route": "follow_up"},
        created_at=datetime(2026, 4, 1, 14, 0, 11),
    )
    webhook_second = ConversationMessage(
        id=3,
        lead_id=1,
        external_message_id="uid_sched_part_2",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Sollen die neuen Strukturen auch direkt die Akquise systematisieren oder konzentrierst du dich erst mal rein auf die Abwicklung?",
        normalized_text="sollen die neuen strukturen auch direkt die akquise systematisieren oder konzentrierst du dich erst mal rein auf die abwicklung?",
        message_parts=["Sollen die neuen Strukturen auch direkt die Akquise systematisieren oder konzentrierst du dich erst mal rein auf die Abwicklung?"],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 14, 0, 13),
    )

    payloads = _build_messages([webhook_second, aggregate, webhook_first])

    assert len(payloads) == 2
    assert [item["external_message_id"] for item in payloads] == ["uid_sched_part_1", "uid_sched_part_2"]
    assert [item["text"] for item in payloads] == [
        "Meistens ist das ja der Punkt, an dem man die Prozesse so glattzieht, dass sie auch ohne dich funktionieren.",
        "Sollen die neuen Strukturen auch direkt die Akquise systematisieren oder konzentrierst du dich erst mal rein auf die Abwicklung?",
    ]


def test_build_messages_collapses_scheduled_send_log_plus_webhook_duplicate():
    local_log = ConversationMessage(
        id=1,
        lead_id=1,
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Verstehe, also Themen wie Positionierung oder das Angebot an sich. In welche Richtung geht die Neustrukturierung bei dir gerade - eher das Angebot schärfen oder eine neue Zielgruppe?",
        normalized_text="verstehe, also themen wie positionierung oder das angebot an sich. in welche richtung geht die neustrukturierung bei dir gerade - eher das angebot schärfen oder eine neue zielgruppe?",
        message_parts=[
            "Verstehe, also Themen wie Positionierung oder das Angebot an sich. In welche Richtung geht die Neustrukturierung bei dir gerade - eher das Angebot schärfen oder eine neue Zielgruppe?"
        ],
        meta={"chat_id": "52083524", "delay_mode": "hot_conversation", "delay_minutes": 1, "manager_route": "follow_up", "inbound_job_id": 13},
        created_at=datetime(2026, 4, 1, 15, 26, 5),
    )
    webhook = ConversationMessage(
        id=2,
        lead_id=1,
        external_message_id="uid_sched_single_1",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Verstehe, also Themen wie Positionierung oder das Angebot an sich. In welche Richtung geht die Neustrukturierung bei dir gerade - eher das Angebot schärfen oder eine neue Zielgruppe?",
        normalized_text="verstehe, also themen wie positionierung oder das angebot an sich. in welche richtung geht die neustrukturierung bei dir gerade - eher das angebot schärfen oder eine neue zielgruppe?",
        message_parts=[
            "Verstehe, also Themen wie Positionierung oder das Angebot an sich. In welche Richtung geht die Neustrukturierung bei dir gerade - eher das Angebot schärfen oder eine neue Zielgruppe?"
        ],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 15, 26, 8),
    )

    payloads = _build_messages([webhook, local_log])

    assert len(payloads) == 1
    assert payloads[0]["external_message_id"] == "uid_sched_single_1"
    assert payloads[0]["text"] == webhook.text


def test_build_messages_drops_multiple_local_logs_for_same_webhook_send_cluster():
    local_first = ConversationMessage(
        id=1,
        lead_id=1,
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Stark, dann ist die Quote natürlich eine andere. Trotzdem: Je schneller du die 15 Kunden im Sack hast, desto früher kannst du dich voll auf dein eigentliches Projekt stürzen.",
        normalized_text="stark, dann ist die quote natürlich eine andere. trotzdem: je schneller du die 15 kunden im sack hast, desto früher kannst du dich voll auf dein eigentliches projekt stürzen.",
        message_parts=["Stark, dann ist die Quote natürlich eine andere. Trotzdem: Je schneller du die 15 Kunden im Sack hast, desto früher kannst du dich voll auf dein eigentliches Projekt stürzen."],
        meta={"manually_sent": True},
        created_at=datetime(2026, 4, 1, 10, 2, 3),
    )
    local_second = ConversationMessage(
        id=2,
        lead_id=1,
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Stark, dann ist die Quote natürlich eine andere. Trotzdem: Je schneller du die 15 Kunden im Sack hast, desto früher kannst du dich voll auf dein eigentliches Projekt stürzen.",
        normalized_text="stark, dann ist die quote natürlich eine andere. trotzdem: je schneller du die 15 kunden im sack hast, desto früher kannst du dich voll auf dein eigentliches projekt stürzen.",
        message_parts=["Stark, dann ist die Quote natürlich eine andere. Trotzdem: Je schneller du die 15 Kunden im Sack hast, desto früher kannst du dich voll auf dein eigentliches Projekt stürzen."],
        meta={"manually_generated": True},
        created_at=datetime(2026, 4, 1, 10, 2, 4),
    )
    webhook_first = ConversationMessage(
        id=3,
        lead_id=1,
        external_message_id="uid_cluster_1",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Stark, dann ist die Quote natürlich eine andere. Trotzdem: Je schneller du die 15 Kunden im Sack hast, desto früher kannst du dich voll auf dein eigentliches Projekt stürzen.",
        normalized_text="stark, dann ist die quote natürlich eine andere. trotzdem: je schneller du die 15 kunden im sack hast, desto früher kannst du dich voll auf dein eigentliches projekt stürzen.",
        message_parts=["Stark, dann ist die Quote natürlich eine andere. Trotzdem: Je schneller du die 15 Kunden im Sack hast, desto früher kannst du dich voll auf dein eigentliches Projekt stürzen."],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 10, 2, 5),
    )
    webhook_second = ConversationMessage(
        id=4,
        lead_id=1,
        external_message_id="uid_cluster_2",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Stark, dann ist die Quote natürlich eine andere. Trotzdem: Je schneller du die 15 Kunden im Sack hast, desto früher kannst du dich voll auf dein eigentliches Projekt stürzen.",
        normalized_text="stark, dann ist die quote natürlich eine andere. trotzdem: je schneller du die 15 kunden im sack hast, desto früher kannst du dich voll auf dein eigentliches projekt stürzen.",
        message_parts=["Stark, dann ist die Quote natürlich eine andere. Trotzdem: Je schneller du die 15 Kunden im Sack hast, desto früher kannst du dich voll auf dein eigentliches Projekt stürzen."],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 10, 2, 12),
    )

    payloads = _build_messages([webhook_second, webhook_first, local_second, local_first])

    assert len(payloads) == 2
    assert [item["external_message_id"] for item in payloads] == ["uid_cluster_1", "uid_cluster_2"]


@pytest.mark.asyncio
async def test_manual_timelines_webhook_for_split_send_now_does_not_trigger_handoff(session: Session):
    lead = Lead(
        close_lead_id="lead_split_manual",
        display_name="Split Manual",
        primary_phone="+491799998887",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, touchpoints_count=1)
    session.add(thread)
    session.add(
        ConversationMessage(
            lead_id=lead.id or 0,
            direction="outbound",
            sender_identity="setter-1@example.com",
            text="Teil eins\nTeil zwei",
            normalized_text="teil eins teil zwei",
            message_parts=["Teil eins", "Teil zwei"],
            meta={"manually_sent": True},
        )
    )
    session.commit()

    orchestrator = _build_orchestrator(session)
    first_payload = TimelineIncomingPayload(
        message_uid="msg_split_1",
        phone=lead.primary_phone,
        text="Teil eins",
        chat_id="chat_split_manual",
        from_me=True,
        payload={
            "chat": {
                "responsible_email": "setter-1@example.com",
                "responsible_name": "Casey",
            }
        },
    )
    second_payload = TimelineIncomingPayload(
        message_uid="msg_split_2",
        phone=lead.primary_phone,
        text="Teil zwei",
        chat_id="chat_split_manual",
        from_me=True,
        payload={
            "chat": {
                "responsible_email": "setter-1@example.com",
                "responsible_name": "Casey",
            }
        },
    )

    first_result = await orchestrator.process_timelines_incoming(first_payload)
    second_result = await orchestrator.process_timelines_incoming(second_payload)
    session.refresh(thread)

    assert first_result["handed_off"] is False
    assert second_result["handed_off"] is False
    assert thread.handed_off is False


@pytest.mark.asyncio
async def test_manual_timelines_webhook_for_split_sending_scheduled_message_does_not_trigger_handoff(session: Session):
    lead = Lead(
        close_lead_id="lead_split_sending",
        display_name="Split Sending",
        primary_phone="+491799998886",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, touchpoints_count=3)
    session.add(thread)
    session.add(
        ScheduledMessage(
            lead_id=lead.id or 0,
            intent=MessageIntent.FOLLOW_UP,
            stage="follow_up_value",
            sender_identity="setter-1@example.com",
            message_text="Teil eins\nTeil zwei",
            message_parts=["Teil eins", "Teil zwei"],
            due_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status=ScheduledMessageStatus.SENDING,
        )
    )
    session.commit()

    orchestrator = _build_orchestrator(session)
    first_payload = TimelineIncomingPayload(
        message_uid="msg_split_sched_1",
        phone=lead.primary_phone,
        text="Teil eins",
        chat_id="chat_split_sending",
        from_me=True,
        payload={
            "chat": {
                "responsible_email": "setter-1@example.com",
                "responsible_name": "Casey",
            }
        },
    )

    result = await orchestrator.process_timelines_incoming(first_payload)
    session.refresh(thread)

    assert result["handed_off"] is False
    assert thread.handed_off is False
    assert thread.touchpoints_count == 3


@pytest.mark.asyncio
async def test_build_live_chat_messages_dedupes_split_webhook_parts_against_uppercase_db_rows(session: Session):
    webhook_first = ConversationMessage(
        id=1,
        lead_id=1,
        external_message_id="uid_part_1",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Hey Volker, wir hatten vor ueber einem Jahr mal Kontakt, da hat es zeitlich bei dir nicht ganz reingepasst",
        normalized_text="hey volker, wir hatten vor ueber einem jahr mal kontakt, da hat es zeitlich bei dir nicht ganz reingepasst",
        message_parts=["Hey Volker, wir hatten vor ueber einem Jahr mal Kontakt, da hat es zeitlich bei dir nicht ganz reingepasst"],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 12, 45, 35),
    )
    aggregate = ConversationMessage(
        id=2,
        lead_id=1,
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Hey Volker, wir hatten vor ueber einem Jahr mal Kontakt, da hat es zeitlich bei dir nicht ganz reingepasst\nHab gesehen, dass du dich jetzt wieder bei uns umgeschaut hast. Wie laeuft's aktuell bei euch – ist das Thema LinkedIn gerade wieder praesent?",
        normalized_text="hey volker, wir hatten vor ueber einem jahr mal kontakt, da hat es zeitlich bei dir nicht ganz reingepasst hab gesehen, dass du dich jetzt wieder bei uns umgeschaut hast. wie laeuft's aktuell bei euch – ist das thema linkedin gerade wieder praesent?",
        message_parts=[
            "Hey Volker, wir hatten vor ueber einem Jahr mal Kontakt, da hat es zeitlich bei dir nicht ganz reingepasst",
            "Hab gesehen, dass du dich jetzt wieder bei uns umgeschaut hast. Wie laeuft's aktuell bei euch – ist das Thema LinkedIn gerade wieder praesent?",
        ],
        meta={"manually_sent": True},
        created_at=datetime(2026, 4, 1, 12, 45, 33),
    )
    webhook_second = ConversationMessage(
        id=3,
        lead_id=1,
        external_message_id="uid_part_2",
        direction="OUTBOUND",
        sender_identity="setter-1@example.com",
        text="Hab gesehen, dass du dich jetzt wieder bei uns umgeschaut hast. Wie laeuft's aktuell bei euch – ist das Thema LinkedIn gerade wieder praesent?",
        normalized_text="hab gesehen, dass du dich jetzt wieder bei uns umgeschaut hast. wie laeuft's aktuell bei euch – ist das thema linkedin gerade wieder praesent?",
        message_parts=["Hab gesehen, dass du dich jetzt wieder bei uns umgeschaut hast. Wie laeuft's aktuell bei euch – ist das Thema LinkedIn gerade wieder praesent?"],
        meta={"source": "manual_timelines"},
        created_at=datetime(2026, 4, 1, 12, 45, 39),
    )

    async def _list_recent_messages(_chat_id, limit=0):
        return {
            "messages": [
                {
                    "uid": "uid_part_1",
                    "chat_id": 777,
                    "timestamp": "2026-04-01 14:45:35 +0200",
                    "from_me": True,
                    "text": webhook_first.text,
                },
                {
                    "uid": "uid_part_2",
                    "chat_id": 777,
                    "timestamp": "2026-04-01 14:45:39 +0200",
                    "from_me": True,
                    "text": webhook_second.text,
                },
            ],
            "has_more_pages": False,
        }

    merged = await _build_live_chat_messages(
        db_msgs=[webhook_second, aggregate, webhook_first],
        chat_id="777",
        orchestrator=SimpleNamespace(
            timelines_client=SimpleNamespace(list_recent_messages=_list_recent_messages),
        ),
    )

    outbound = [msg for msg in merged if msg["direction"] == "outbound"]
    assert len(outbound) == 2
    assert [msg["external_message_id"] for msg in outbound] == ["uid_part_1", "uid_part_2"]


@pytest.mark.asyncio
async def test_build_live_chat_messages_dedupes_legacy_timelines_retry_rows(session: Session):
    outbound = ConversationMessage(
        id=1,
        lead_id=1,
        direction="OUTBOUND",
        text="Wie sieht’s bei dir nach den Ostertagen nächste Woche aus?",
        normalized_text="wie sieht’s bei dir nach den ostertagen nächste woche aus?",
        message_parts=["Wie sieht’s bei dir nach den Ostertagen nächste Woche aus?"],
        meta={"chat_id": "51942865", "source": "timelines_retry"},
        created_at=datetime(2026, 3, 31, 10, 8, 32),
    )
    inbound = ConversationMessage(
        id=2,
        lead_id=1,
        direction="INBOUND",
        text="Leider diese Woche schwierig sorry",
        normalized_text="leider diese woche schwierig sorry",
        message_parts=["Leider diese Woche schwierig sorry"],
        meta={"chat_id": "51942865", "source": "timelines_retry"},
        created_at=datetime(2026, 3, 30, 16, 18, 48),
    )

    async def _list_recent_messages(_chat_id, limit=0):
        return {
            "messages": [
                {
                    "uid": "uid_old_outbound",
                    "chat_id": 51942865,
                    "timestamp": "2026-03-31 10:08:32 +0200",
                    "from_me": True,
                    "text": outbound.text,
                },
                {
                    "uid": "uid_old_inbound",
                    "chat_id": 51942865,
                    "timestamp": "2026-03-30 16:18:48 +0200",
                    "from_me": False,
                    "text": inbound.text,
                },
            ],
            "has_more_pages": False,
        }

    merged = await _build_live_chat_messages(
        db_msgs=[outbound, inbound],
        chat_id="51942865",
        orchestrator=SimpleNamespace(
            timelines_client=SimpleNamespace(list_recent_messages=_list_recent_messages),
        ),
    )

    assert len(merged) == 2
    assert [msg["text"] for msg in merged] == [
        "Leider diese Woche schwierig sorry",
        "Wie sieht’s bei dir nach den Ostertagen nächste Woche aus?",
    ]


def test_auto_reply_reference_time_falls_back_to_imported_latest_inbound(session: Session):
    lead = Lead(
        close_lead_id="lead_import_auto",
        display_name="Hanspeter Brunner",
        primary_phone="+41792467140",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, extra_state={})
    session.add(thread)
    session.add(
        ConversationMessage(
            lead_id=lead.id or 0,
            direction="OUTBOUND",
            sender_identity="primary@example.com",
            text="Hey Hanspeter",
            normalized_text="hey hanspeter",
            message_parts=["Hey Hanspeter"],
            created_at=datetime(2026, 3, 26, 10, 2, 31),
        )
    )
    session.add(
        ConversationMessage(
            lead_id=lead.id or 0,
            direction="INBOUND",
            text="Vielen Dank für Ihre Nachricht an Hanspeter Brunner Webdesign. Wie können wir behilflich sein?",
            normalized_text="vielen dank fuer ihre nachricht an hanspeter brunner webdesign. wie koennen wir behilflich sein?",
            message_parts=["Vielen Dank für Ihre Nachricht an Hanspeter Brunner Webdesign. Wie können wir behilflich sein?"],
            meta={"source": "close_full_import"},
            created_at=datetime(2026, 3, 26, 10, 2, 36),
        )
    )
    session.commit()

    orchestrator = _build_orchestrator(session)

    auto_at = orchestrator._auto_reply_reference_time(lead_id=lead.id or 0, thread_state=thread)
    session.flush()

    assert auto_at is not None
    assert auto_at.isoformat() == "2026-03-26T10:02:36+00:00"
    assert thread.extra_state["auto_reply_detected_at"] == "2026-03-26T10:02:36+00:00"


@pytest.mark.asyncio
async def test_run_outbound_queues_nudge_for_imported_auto_reply_without_marker(session: Session):
    lead = Lead(
        close_lead_id="lead_import_nudge",
        display_name="Sebastian Stahl",
        primary_phone="+4915204005501",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(
        lead_id=lead.id or 0,
        touchpoints_count=1,
        extra_state={
            "preferred_sender": "primary@example.com",
            "wa_account_name": "Avery",
        },
    )
    session.add(thread)
    session.add(
        ConversationMessage(
            lead_id=lead.id or 0,
            direction="OUTBOUND",
            sender_identity="primary@example.com",
            text="Hey Sebastian",
            normalized_text="hey sebastian",
            message_parts=["Hey Sebastian"],
            created_at=datetime.now(timezone.utc) - timedelta(days=6, minutes=1),
        )
    )
    session.add(
        ConversationMessage(
            lead_id=lead.id or 0,
            direction="INBOUND",
            text="Vielen Dank für deine Nachricht! Wir melden uns schnellstmöglich bei dir. Dein Buzz Digital Team",
            normalized_text="vielen dank fuer deine nachricht! wir melden uns schnellstmoeglich bei dir. dein buzz digital team",
            message_parts=["Vielen Dank für deine Nachricht! Wir melden uns schnellstmöglich bei dir. Dein Buzz Digital Team"],
            meta={"source": "close_full_import"},
            created_at=datetime.now(timezone.utc) - timedelta(days=6),
        )
    )
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_FailingAgentic(),
    )

    result = await orchestrator.run_outbound()

    queued = session.exec(select(ScheduledMessage).where(ScheduledMessage.lead_id == lead.id)).all()
    session.refresh(thread)

    assert result.queued_messages == 1
    assert len(queued) == 1
    assert queued[0].stage == "auto_reply_nudge"
    assert queued[0].meta["auto_reply_nudge"] is True
    assert thread.extra_state["auto_reply_nudge_sent"] is True
    assert "auto_reply_detected_at" not in thread.extra_state


@pytest.mark.asyncio
async def test_run_outbound_uses_single_nudge_after_prior_silent_followup(session: Session):
    now = datetime.now(timezone.utc)
    last_inbound_at = now - timedelta(days=2, minutes=10)
    last_outbound_at = last_inbound_at + timedelta(minutes=20)

    lead = Lead(
        close_lead_id="lead_silent_followup_nudge",
        display_name="Roland Wittka",
        primary_phone="+436605222450",
        in_scope=True,
    )
    session.add(lead)
    session.flush()

    thread = ThreadState(
        lead_id=lead.id or 0,
        touchpoints_count=3,
        last_inbound_at=last_inbound_at,
        last_outbound_at=last_outbound_at,
        extra_state={
            "preferred_sender": "warmup-2@example.com",
            "wa_account_name": "Quinn Setter",
        },
    )
    session.add(thread)
    session.add(
        ConversationMessage(
            lead_id=lead.id or 0,
            direction="INBOUND",
            text="Unser Schwerpunkt ist prozessorientierte Unternehmensentwicklung.",
            normalized_text="unser schwerpunkt ist prozessorientierte unternehmensentwicklung.",
            message_parts=["Unser Schwerpunkt ist prozessorientierte Unternehmensentwicklung."],
            created_at=last_inbound_at,
        )
    )
    session.add(
        ConversationMessage(
            lead_id=lead.id or 0,
            direction="OUTBOUND",
            sender_identity="warmup-2@example.com",
            intent=MessageIntent.DIRECT_REPLY,
            text="Ist eure eigene Neukundengewinnung schon so prozessgesteuert wie eure Beratung?",
            normalized_text="ist eure eigene neukundengewinnung schon so prozessgesteuert wie eure beratung?",
            message_parts=["Ist eure eigene Neukundengewinnung schon so prozessgesteuert wie eure Beratung?"],
            created_at=last_outbound_at,
        )
    )
    session.add(
        ScheduledMessage(
            lead_id=lead.id or 0,
            intent=MessageIntent.DIRECT_REPLY,
            stage="followup_value",
            sender_identity="warmup-2@example.com",
            message_text="Ist eure eigene Neukundengewinnung schon so prozessgesteuert wie eure Beratung?",
            message_parts=["Ist eure eigene Neukundengewinnung schon so prozessgesteuert wie eure Beratung?"],
            due_at=last_outbound_at.replace(tzinfo=None),
            status=ScheduledMessageStatus.SENT,
            sent_at=last_outbound_at.replace(tzinfo=None),
            created_at=last_outbound_at,
        )
    )
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=_MixedTimelinesClient(),
        calendly_client=object(),
        agentic=_FailingAgentic(),
    )

    result = await orchestrator.run_outbound()

    queued = session.exec(
        select(ScheduledMessage)
        .where(ScheduledMessage.lead_id == lead.id)
        .order_by(ScheduledMessage.created_at.asc())
    ).all()

    assert result.queued_messages == 1
    assert len(queued) == 2
    nudge = queued[-1]
    assert nudge.stage == "silent_followup_nudge"
    assert nudge.intent == MessageIntent.FOLLOW_UP
    assert nudge.meta["silent_followup_nudge"] is True
    assert nudge.meta["silent_followups"] == 1
    assert nudge.message_parts == [nudge.message_text]
    assert "aktuell" in nudge.message_text.lower() or "wie sieht" in nudge.message_text.lower()


def test_silent_followup_nudge_uses_person_name_not_raw_email():
    lead = Lead(
        close_lead_id="lead_email_name_nudge",
        display_name="reinhard.lener@yahoo.de",
        primary_phone="+436601234567",
        in_scope=True,
    )

    text = SetterOrchestrator._silent_followup_nudge_text(
        lead=lead,
        silent_followups_count=1,
    )

    assert text.startswith("Reinhard,")
    assert "@" not in text
    assert "yahoo" not in text.lower()


def test_cancel_active_scheduled_messages_for_lead_cancels_pending_and_blocked(session: Session):
    lead = Lead(
        close_lead_id="lead_cancel",
        display_name="Pending Beispiel",
        primary_phone="+4915566677788",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    due_at = datetime.now(timezone.utc).replace(tzinfo=None)
    pending = ScheduledMessage(
        lead_id=lead.id or 0,
        intent=MessageIntent.FOLLOW_UP,
        stage="followup_value",
        sender_identity="primary@example.com",
        message_text="Erste Nachricht",
        message_parts=["Erste Nachricht"],
        due_at=due_at,
        status=ScheduledMessageStatus.PENDING,
    )
    blocked = ScheduledMessage(
        lead_id=lead.id or 0,
        intent=MessageIntent.FOLLOW_UP,
        stage="followup_value",
        sender_identity="primary@example.com",
        message_text="Zweite Nachricht",
        message_parts=["Zweite Nachricht"],
        due_at=due_at,
        status=ScheduledMessageStatus.BLOCKED,
        meta={"blocked_reason": "upcoming_meeting"},
    )
    sent = ScheduledMessage(
        lead_id=lead.id or 0,
        intent=MessageIntent.FOLLOW_UP,
        stage="followup_value",
        sender_identity="primary@example.com",
        message_text="Schon gesendet",
        message_parts=["Schon gesendet"],
        due_at=due_at,
        status=ScheduledMessageStatus.SENT,
        sent_at=due_at,
    )
    session.add(pending)
    session.add(blocked)
    session.add(sent)
    session.commit()

    orchestrator = _build_orchestrator(session)
    cancelled_ids = orchestrator._cancel_active_scheduled_messages_for_lead(
        lead.id,
        reason="test_replacement",
    )
    session.commit()
    session.refresh(pending)
    session.refresh(blocked)
    session.refresh(sent)

    feedback = session.exec(select(MessageFeedback).where(MessageFeedback.lead_id == lead.id)).all()

    assert sorted(cancelled_ids) == sorted([pending.id, blocked.id])
    assert pending.status == ScheduledMessageStatus.CANCELLED
    assert blocked.status == ScheduledMessageStatus.CANCELLED
    assert sent.status == ScheduledMessageStatus.SENT
    assert len(feedback) == 2
    assert all(row.context_snapshot["cancel_reason"] == "test_replacement" for row in feedback)


def test_claim_scheduled_message_for_delivery_allows_only_first_claim(session: Session):
    lead = Lead(
        close_lead_id="lead_claim",
        display_name="Claim Beispiel",
        primary_phone="+4915111122233",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    msg = ScheduledMessage(
        lead_id=lead.id or 0,
        intent=MessageIntent.FOLLOW_UP,
        stage="follow_up_value",
        sender_identity="setter-1@example.com",
        message_text="Testsend",
        message_parts=["Testsend"],
        due_at=datetime.now(timezone.utc).replace(tzinfo=None),
        status=ScheduledMessageStatus.PENDING,
    )
    session.add(msg)
    session.commit()

    orchestrator = _build_orchestrator(session)

    assert orchestrator._claim_scheduled_message_for_delivery(message_id=msg.id or 0) is True
    assert orchestrator._claim_scheduled_message_for_delivery(message_id=msg.id or 0) is False

    session.refresh(msg)
    assert msg.status == ScheduledMessageStatus.SENDING


@pytest.mark.asyncio
async def test_run_outbound_counts_newly_queued_leads_against_account_limit(session: Session):
    for idx in range(11):
        lead = Lead(
            close_lead_id=f"lead_queue_limit_{idx}",
            display_name=f"Queue Limit {idx}",
            primary_phone=f"+49151111999{idx:02d}",
            owner_email="setter-1@example.com",
            in_scope=True,
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=idx),
        )
        session.add(lead)
        session.flush()
        session.add(ThreadState(lead_id=lead.id or 0))
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(
            app_env="development",
            default_sender_email="setter-1@example.com",
            max_outbound_per_run=20,
        ),
        close_client=_DummyCloseClient(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )

    result = await orchestrator.run_outbound()

    queued = session.exec(select(ScheduledMessage)).all()
    assert result.queued_messages == 10
    assert len(queued) == 10
    assert all(message.sender_identity == "setter-1@example.com" for message in queued)
    assert all((message.meta or {}).get("source") == "setter_bot" for message in queued)


@pytest.mark.asyncio
async def test_dispatch_due_messages_blocks_inactive_sender_account(session: Session):
    lead = Lead(
        close_lead_id="lead_inactive_sender",
        display_name="Inactive Sender",
        primary_phone="+4915111122299",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    msg = ScheduledMessage(
        lead_id=lead.id or 0,
        intent=MessageIntent.FOLLOW_UP,
        stage="follow_up_value",
        sender_identity="warmup-14@example.com",
        message_text="Testsend",
        message_parts=["Testsend"],
        due_at=datetime.now(timezone.utc).replace(tzinfo=None),
        status=ScheduledMessageStatus.PENDING,
    )
    session.add(msg)
    session.commit()

    class _DisconnectedTimelinesClient:
        async def workspace_teammates(self):
            return [
                {
                    "email": "warmup-14@example.com",
                    "whatsapp_accounts": [
                        {"phone": "+491630052908", "status": "disconnected", "id": "wa_disc"},
                    ],
                }
            ]

        async def send_message(self, **_kwargs):
            raise AssertionError("disconnected sender must not be sent")

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=_DisconnectedTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    result = await orchestrator.dispatch_due_messages()
    session.refresh(msg)

    assert result.attempted == 1
    assert result.sent == 0
    assert result.blocked == 1
    assert msg.status == ScheduledMessageStatus.BLOCKED
    assert msg.meta["blocked_reason"] == "sender_account_inactive:warmup-14@example.com"


def test_lead_already_has_any_outbound_opener_detects_pending_message(session: Session):
    lead = Lead(
        close_lead_id="lead_existing_opener",
        display_name="Bestehender Opener",
        primary_phone="+4915111122244",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    session.add(
        ScheduledMessage(
            lead_id=lead.id or 0,
            intent=MessageIntent.OPENER,
            stage="outreach",
            sender_identity="setter-1@example.com",
            message_text="Schon geplant",
            message_parts=["Schon geplant"],
            due_at=datetime.now(timezone.utc).replace(tzinfo=None),
            status=ScheduledMessageStatus.PENDING,
        )
    )
    session.commit()

    orchestrator = _build_orchestrator(session)

    assert orchestrator._lead_already_has_any_outbound_opener(lead.id) is True


def test_cancel_queued_message_cancels_sending_message(session: Session):
    lead = Lead(
        close_lead_id="lead_cancel_sending",
        display_name="Cancel Sending",
        primary_phone="+4915111122255",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    msg = ScheduledMessage(
        lead_id=lead.id or 0,
        intent=MessageIntent.FOLLOW_UP,
        stage="follow_up_value",
        sender_identity="setter-1@example.com",
        message_text="Bitte loeschen",
        message_parts=["Bitte loeschen"],
        due_at=datetime.now(timezone.utc).replace(tzinfo=None),
        status=ScheduledMessageStatus.SENDING,
        meta={"chat_id": "chat_cancel"},
    )
    session.add(msg)
    session.commit()

    result = cancel_queued_message(msg.id or 0, session=session)
    session.refresh(msg)

    assert result["status"] == "cancelled"
    assert msg.status == ScheduledMessageStatus.CANCELLED
    assert msg.meta["cancel_requested"] is True
    assert msg.meta["cancel_reason"] == "manual_delete"


@pytest.mark.asyncio
async def test_pre_send_gate_live_ignores_pending_david_call_without_upcoming_meeting(session: Session):
    lead = Lead(
        close_lead_id="lead_david",
        display_name="Casey Guard",
        primary_phone="+4915011122233",
        in_scope=True,
    )
    session.add(lead)
    session.commit()

    class _CloseClientWithDavidActivity(_DummyCloseClient):
        async def get_recent_activities(self, *_args, **_kwargs):
            return [
                {
                    "_type": "WhatsAppMessage",
                    "date_created": datetime.now(timezone.utc).isoformat(),
                    "direction": "outgoing",
                    "text": "Casey Termin fuer den Closing Call ist vereinbart",
                    "created_by_name": "Casey Setter",
                }
            ]

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_CloseClientWithDavidActivity(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    async def _refresh_close_snapshot(_lead):
        return {}

    orchestrator._refresh_close_snapshot = _refresh_close_snapshot

    decision = await orchestrator._pre_send_gate_live(
        lead=lead,
        context=MessageContext(
            lead_id=lead.id or 0,
            close_lead_id=lead.close_lead_id,
            lead_name=lead.display_name,
            sender_email="setter-1@example.com",
        ),
    )

    assert decision.allow_send is True
    assert decision.reason == "ok"


def test_has_fresh_sales_activity_ignores_plain_whatsapp_stream(session: Session):
    orchestrator = _build_orchestrator(session)
    activities = [
        {
            "_type": "WhatsAppMessage",
            "date_created": datetime.now(timezone.utc).isoformat(),
            "direction": "outgoing",
            "text": "Kurzer Follow-up",
            "created_by_name": "Casey",
        },
        {
            "_type": "WhatsAppMessage",
            "date_created": datetime.now(timezone.utc).isoformat(),
            "direction": "incoming",
            "text": "Gerade keine Zeit",
        },
    ]

    assert orchestrator._has_fresh_sales_activity(activities) is False


def test_has_fresh_sales_activity_still_blocks_real_manual_note(session: Session):
    orchestrator = _build_orchestrator(session)
    activities = [
        {
            "_type": "Note",
            "date_created": datetime.now(timezone.utc).isoformat(),
            "note": "Casey hat den Lead gerade manuell nachtelefoniert",
        }
    ]

    assert orchestrator._has_fresh_sales_activity(activities) is True


def test_sales_process_activity_live_gate_only_checks_since_import(session: Session):
    orchestrator = _build_orchestrator(session)
    imported_at = datetime.now(timezone.utc) - timedelta(days=1)
    before_import = (imported_at - timedelta(days=90)).isoformat()
    after_import = (imported_at + timedelta(hours=1)).isoformat()
    old_completed_history = [
        {
            "_type": "Meeting",
            "date_created": before_import,
            "note": "Angebotsbesprechung - Start - next Steps",
            "duration": 2700,
        },
        {
            "_type": "Call",
            "date_created": before_import,
            "status": "completed",
            "duration": 300,
            "note": "Termin besprochen",
        },
    ]

    assert orchestrator._has_sales_process_activity(old_completed_history) is True
    assert orchestrator._has_sales_process_activity(
        old_completed_history,
        activity_since=imported_at,
    ) is False

    assert orchestrator._has_sales_process_activity([
        {
            "_type": "Meeting",
            "date_created": after_import,
            "note": "Aktuelle Angebotsbesprechung",
            "duration": 2700,
        },
    ], activity_since=imported_at) is True


@pytest.mark.asyncio
async def test_pre_send_gate_live_ignores_sales_activity_before_import(session: Session):
    imported_at = datetime.now(timezone.utc) - timedelta(hours=2)
    lead = Lead(
        close_lead_id="lead_reactivated",
        display_name="Reactivated Lead",
        primary_phone="+4915011122211",
        in_scope=True,
        created_at=imported_at,
    )
    session.add(lead)
    session.commit()

    class _CloseClientWithOldSalesHistory(_DummyCloseClient):
        async def get_lead(self, *_args, **_kwargs):
            return {
                "id": "lead_reactivated",
                "display_name": "Reactivated Lead",
                "status_label": "Terminierung",
                "tasks": [
                    {
                        "text": "Follow up",
                        "assigned_to_name": "Morgan Setter",
                        "is_complete": False,
                        "date_created": (imported_at - timedelta(days=60)).isoformat(),
                        "date_updated": (imported_at - timedelta(days=30)).isoformat(),
                    }
                ],
                "opportunities": [
                    {
                        "id": "opp_old_active",
                        "status_type": "active",
                        "date_created": (imported_at - timedelta(days=120)).isoformat(),
                        "date_updated": (imported_at - timedelta(days=60)).isoformat(),
                    }
                ],
            }

        async def get_recent_activities(self, *_args, **_kwargs):
            return [
                {
                    "_type": "Meeting",
                    "date_created": (imported_at - timedelta(days=60)).isoformat(),
                    "note": "Angebotsbesprechung - Start - next Steps",
                    "duration": 2700,
                }
            ]

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_CloseClientWithOldSalesHistory(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    decision = await orchestrator._pre_send_gate_live(
        lead=lead,
        context=MessageContext(
            lead_id=lead.id or 0,
            close_lead_id=lead.close_lead_id,
            lead_name=lead.display_name,
            sender_email="setter-4@example.com",
        ),
    )

    assert decision.allow_send is True
    assert decision.reason == "ok"


@pytest.mark.asyncio
async def test_pre_send_gate_live_blocks_lead_in_setting_process(session: Session):
    imported_at = datetime.now(timezone.utc) - timedelta(hours=2)
    lead = Lead(
        close_lead_id="lead_setting_process",
        display_name="Patricia Setting",
        primary_phone="+4915011122299",
        in_scope=True,
        created_at=imported_at,
    )
    session.add(lead)
    session.commit()

    class _CloseClientWithSettingTask(_DummyCloseClient):
        async def get_lead(self, *_args, **_kwargs):
            return {
                "id": "lead_setting_process",
                "display_name": "Patricia Setting",
                "status_label": "Terminierung",
                "tasks": [
                    {
                        "text": "Follow up",
                        "assigned_to_name": "Morgan Setter",
                        "is_complete": False,
                        "date_created": (imported_at + timedelta(minutes=5)).isoformat(),
                        "date_updated": (imported_at + timedelta(minutes=5)).isoformat(),
                        "due_date": "2026-04-29T07:00:00+00:00",
                    }
                ],
                "opportunities": [],
            }

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_CloseClientWithSettingTask(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    decision = await orchestrator._pre_send_gate_live(
        lead=lead,
        context=MessageContext(
            lead_id=lead.id or 0,
            close_lead_id=lead.close_lead_id,
            lead_name=lead.display_name,
            sender_email="setter-4@example.com",
        ),
    )

    session.refresh(lead)
    assert decision.allow_send is False
    assert decision.reason == "active_sales_process"
    assert lead.in_scope is False


@pytest.mark.asyncio
async def test_pre_send_gate_live_blocks_cc_or_open_opportunity(session: Session):
    imported_at = datetime.now(timezone.utc) - timedelta(hours=2)
    lead = Lead(
        close_lead_id="lead_cc",
        display_name="CC Lead",
        primary_phone="+4915011122200",
        in_scope=True,
        created_at=imported_at,
    )
    session.add(lead)
    session.commit()

    class _CloseClientWithOpportunity(_DummyCloseClient):
        async def get_lead(self, *_args, **_kwargs):
            return {
                "id": "lead_cc",
                "display_name": "CC Lead",
                "status_label": "CC gelegt",
                "opportunities": [
                    {
                        "id": "opp_active",
                        "status_type": "active",
                        "date_created": (imported_at + timedelta(minutes=5)).isoformat(),
                        "date_updated": (imported_at + timedelta(minutes=5)).isoformat(),
                    }
                ],
            }

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_CloseClientWithOpportunity(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    decision = await orchestrator._pre_send_gate_live(
        lead=lead,
        context=MessageContext(
            lead_id=lead.id or 0,
            close_lead_id=lead.close_lead_id,
            lead_name=lead.display_name,
            sender_email="setter-1@example.com",
        ),
    )

    assert decision.allow_send is False
    assert decision.reason == "active_sales_process"


def test_recover_cancelled_inbound_jobs_after_live_gate_fix(session: Session):
    lead = Lead(
        close_lead_id="lead_voice_recover",
        display_name="Voice Recover",
        primary_phone="+4915011122266",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    last_inbound_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=20)
    session.add(
        ThreadState(
            lead_id=lead.id or 0,
            last_inbound_at=last_inbound_at,
            last_outbound_at=last_inbound_at - timedelta(days=1),
        )
    )
    job = InboundReplyJob(
        lead_id=lead.id or 0,
        chat_id="chat_voice",
        latest_event_dedupe_key="voice-1",
        status=InboundReplyJobStatus.CANCELLED,
        attempts=1,
        completed_at=last_inbound_at + timedelta(seconds=3),
        error="live_gate:active_sales_process",
        meta={"coalesced_count": 0},
    )
    session.add(job)
    session.commit()

    orchestrator = _build_orchestrator(session)
    recovered = orchestrator._recover_cancelled_inbound_jobs_after_live_gate_fix()
    session.refresh(job)

    assert recovered == 1
    assert job.status == InboundReplyJobStatus.PENDING
    assert job.error is None
    assert job.meta["recovered_after_live_gate_fix"] is True


def test_end_of_day_report_counts_sends_bookings_voice_and_stuck(session: Session):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    lead_sent = Lead(close_lead_id="lead_report_sent", display_name="Report Sent", in_scope=True)
    lead_booked = Lead(close_lead_id="lead_report_booked", display_name="Report Booked", in_scope=True)
    lead_stuck = Lead(close_lead_id="lead_report_voice", display_name="Report Voice", in_scope=True)
    session.add(lead_sent)
    session.add(lead_booked)
    session.add(lead_stuck)
    session.flush()
    session.add(
        ScheduledMessage(
            lead_id=lead_sent.id or 0,
            intent=MessageIntent.OPENER,
            stage="outreach",
            sender_identity="setter-1@example.com",
            message_text="Hey",
            message_parts=["Hey"],
            status=ScheduledMessageStatus.SENT,
            sent_at=now,
            due_at=now,
        )
    )
    session.add(
        AppointmentRecord(
            lead_id=lead_booked.id or 0,
            setter_email="setter-1@example.com",
            status="booked",
            created_at=now,
            updated_at=now,
        )
    )
    session.add(
        ConversationMessage(
            lead_id=lead_stuck.id or 0,
            direction=MessageDirection.INBOUND,
            text="[Sprachnachricht] Lass uns einen Termin finden",
            normalized_text="[sprachnachricht] lass uns einen termin finden",
            message_parts=["[Sprachnachricht] Lass uns einen Termin finden"],
            created_at=now,
        )
    )
    session.add(
        ThreadState(
            lead_id=lead_stuck.id or 0,
            last_inbound_at=now,
            last_outbound_at=now - timedelta(days=1),
        )
    )
    linkedin = BrowserConversation(
        platform=BrowserPlatform.LINKEDIN,
        thread_key="linkedin:report",
        display_name="LinkedIn Report",
        extra_state={"booking": {"step": "await_slot_pick"}},
    )
    skool = BrowserConversation(
        platform=BrowserPlatform.SKOOL,
        thread_key="skool:report",
        display_name="Skool Report",
    )
    session.add(linkedin)
    session.add(skool)
    session.flush()
    session.add(
        BrowserConversationMessage(
            conversation_id=linkedin.id or 0,
            direction=MessageDirection.OUTBOUND,
            text="Hey LinkedIn",
            normalized_text="hey linkedin",
            message_parts=["Hey LinkedIn"],
            meta={"source": "browser_copilot"},
            created_at=now,
        )
    )
    session.add(
        BrowserConversationMessage(
            conversation_id=skool.id or 0,
            direction=MessageDirection.OUTBOUND,
            text="Hey Skool",
            normalized_text="hey skool",
            message_parts=["Hey Skool"],
            meta={"source": "browser_copilot"},
            created_at=now,
        )
    )
    session.commit()

    orchestrator = _build_orchestrator(session)
    message, metrics = orchestrator.build_end_of_day_report()

    assert metrics["sent_leads"] == 1
    assert metrics["sent_openers"] == 1
    assert metrics["booked_appointments"] == 1
    assert metrics["voice_inbounds"] == 1
    assert metrics["stuck_inbounds"] == 1
    assert metrics["browser"]["linkedin"]["sent_messages"] == 1
    assert metrics["browser"]["skool"]["sent_messages"] == 1
    assert metrics["browser"]["linkedin"]["booking_phase"] == 1
    assert "💬 LinkedIn & Skool" in message
    assert "Report Voice" in message


@pytest.mark.asyncio
async def test_dispatch_allows_verified_booking_confirmation_after_thread_booked(session: Session):
    lead = Lead(
        close_lead_id="lead_booking_confirmation_send",
        display_name="Booking Confirmation",
        primary_phone="+4915011122277",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    session.add(
        ThreadState(
            lead_id=lead.id or 0,
            booked=True,
            extra_state={
                "booking": {
                    "step": "done",
                    "booking_sender": "primary@example.com",
                }
            },
        )
    )
    session.add(
        AppointmentRecord(
            lead_id=lead.id or 0,
            setter_email="primary@example.com",
            invitee_email="lead@example.com",
            status="booked",
        )
    )
    msg = ScheduledMessage(
        lead_id=lead.id or 0,
        intent=MessageIntent.FOLLOW_UP,
        stage="followup_value",
        sender_identity="primary@example.com",
        message_text="Top, Einladung geht an lead@example.com raus.",
        message_parts=["Top, Einladung geht an lead@example.com raus."],
        due_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=1),
        status=ScheduledMessageStatus.PENDING,
        meta={"booking_confirmation": True},
    )
    session.add(msg)
    session.commit()

    class _BookingCloseClient(_DummyCloseClient):
        async def get_lead(self, *_args, **_kwargs):
            return {
                "id": "lead_booking_confirmation_send",
                "display_name": "Booking Confirmation",
                "contacts": [{"phones": [{"phone": "+49 150 11122277"}]}],
            }

    class _SendingTimelinesClient(_DummyTimelinesClient):
        def __init__(self):
            self.sent = []

        async def send_message(self, **kwargs):
            self.sent.append(kwargs)
            return {"status": "sent"}

    timelines = _SendingTimelinesClient()
    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_BookingCloseClient(),
        timelines_client=timelines,
        calendly_client=object(),
        agentic=object(),
    )

    result = await orchestrator.dispatch_due_messages()
    session.refresh(msg)

    assert result.sent == 1
    assert result.blocked == 0
    assert msg.status == ScheduledMessageStatus.SENT
    assert timelines.sent[0]["text"] == "Top, Einladung geht an lead@example.com raus."


def test_upsert_excludes_sales_process_leads_from_scope(session: Session):
    orchestrator = _build_orchestrator(session)

    lead = orchestrator._upsert_lead(
        {
            "id": "lead_upsert_setting",
            "display_name": "Upsert Setting",
            "status_label": "Erstgespräch vereinbart",
            "contacts": [],
            "tasks": [],
            "opportunities": [{"id": "opp_active", "status_type": "active"}],
        }
    )

    assert lead.in_scope is False


@pytest.mark.asyncio
async def test_pre_send_gate_live_allows_cold_resource_signup_opener_despite_sms_and_call_attempts(session: Session):
    lead = Lead(
        close_lead_id="lead_cold_resource_signup",
        display_name="SwissFlyForward",
        primary_phone="+4915012345678",
        in_scope=True,
    )
    session.add(lead)
    session.commit()

    class _CloseClientWithColdSignupActivity(_DummyCloseClient):
        async def get_recent_activities(self, *_args, **_kwargs):
            now_iso = datetime.now(timezone.utc).isoformat()
            return [
                {
                    "_type": "Note",
                    "date_created": now_iso,
                    "note": "Kontakt erstellt und fuer Lead Funnel Vorlage eingetragen",
                },
                {
                    "_type": "Note",
                    "date_created": now_iso,
                    "note": "SMS rausgeschickt, bisher keine Rueckmeldung",
                },
                {
                    "_type": "Call",
                    "date_created": now_iso,
                    "note": "Anrufversuch, nicht erreicht",
                },
            ]

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_CloseClientWithColdSignupActivity(),
        timelines_client=_DummyTimelinesClient(),
        calendly_client=object(),
        agentic=object(),
    )

    async def _refresh_close_snapshot(_lead):
        return {}

    orchestrator._refresh_close_snapshot = _refresh_close_snapshot

    decision = await orchestrator._pre_send_gate_live(
        lead=lead,
        context=MessageContext(
            lead_id=lead.id or 0,
            close_lead_id=lead.close_lead_id,
            lead_name=lead.display_name,
            sender_email="setter-2@example.com",
            metadata={
                "cold_resource_signup_opener": True,
                "cold_resource_signup_label": "Lead Funnel Vorlage",
            },
        ),
    )

    assert decision.allow_send is True
    assert decision.reason == "ok"


@pytest.mark.asyncio
async def test_build_live_chat_messages_merges_missing_timelines_outbound(session: Session):
    lead = Lead(
        close_lead_id="lead_live_merge",
        display_name="Jochen Beispiel",
        primary_phone="+4915115723059",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    inbound = ConversationMessage(
        lead_id=lead.id or 0,
        external_message_id="in_1",
        direction="inbound",
        text="Heute Nachmittag oder morgen",
        normalized_text="heute nachmittag oder morgen",
        message_parts=["Heute Nachmittag oder morgen"],
        meta={"chat_id": "51944692"},
        created_at=datetime(2026, 4, 1, 8, 41, 5),
    )
    session.add(inbound)
    session.commit()

    async def _list_recent_messages(_chat_id, limit=0):
        return {
            "messages": [
                {
                    "uid": "out_1",
                    "chat_id": 51944692,
                    "timestamp": "2026-04-01 10:41:28 +0200",
                    "from_me": True,
                    "text": "Das ist Riley sein Kalender haha",
                },
                {
                    "uid": "in_1",
                    "chat_id": 51944692,
                    "timestamp": "2026-04-01 10:41:01 +0200",
                    "from_me": False,
                    "text": "Heute Nachmittag oder morgen",
                },
            ],
            "has_more_pages": False,
        }

    merged = await _build_live_chat_messages(
        db_msgs=[inbound],
        chat_id="51944692",
        orchestrator=SimpleNamespace(
            timelines_client=SimpleNamespace(list_recent_messages=_list_recent_messages),
        ),
    )

    assert [msg["external_message_id"] for msg in merged if msg["direction"] == "inbound"] == ["in_1"]
    assert any(msg["external_message_id"] == "out_1" and msg["direction"] == "outbound" for msg in merged)


@pytest.mark.asyncio
async def test_manual_generate_creates_blocked_draft_for_fresh_sales_activity(session: Session):
    lead = Lead(
        close_lead_id="lead_blocked_generate",
        display_name="Vincent Beispiel",
        primary_phone="+491701234567",
        in_scope=True,
    )
    session.add(lead)
    session.flush()
    thread = ThreadState(lead_id=lead.id or 0, last_stage="follow_up_value")
    session.add(thread)
    session.commit()

    orchestrator = SetterOrchestrator(
        session=session,
        settings=Settings(app_env="development"),
        close_client=_DummyCloseClient(),
        timelines_client=object(),
        calendly_client=object(),
        agentic=_DummyAgentic(),
    )

    async def _refresh_close_snapshot(_lead):
        return {}

    async def _pre_send_gate_live(**_kwargs):
        return PreSendDecision(allow_send=False, reason="fresh_sales_activity", has_fresh_sales_activity=True)

    orchestrator._refresh_close_snapshot = _refresh_close_snapshot
    orchestrator._pre_send_gate_live = _pre_send_gate_live
    orchestrator._sender_for_lead = lambda _lead, _thread: "setter-1@example.com"
    orchestrator._has_upcoming_meeting = lambda _snapshot: False
    orchestrator._cancel_active_scheduled_messages_for_lead = lambda *_args, **_kwargs: []

    result = await generate_message(
        lead.id or 0,
        GenerateRequest(),
        orchestrator=orchestrator,
        session=session,
    )

    draft = session.exec(select(ScheduledMessage).where(ScheduledMessage.lead_id == lead.id)).one()

    assert result["status"] == "generated_blocked"
    assert result["blocked_reason"] == "fresh_sales_activity"
    assert draft.status == ScheduledMessageStatus.BLOCKED
    assert draft.meta["blocked_reason"] == "fresh_sales_activity"
