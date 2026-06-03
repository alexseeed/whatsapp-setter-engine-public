from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlmodel import Session

from close_noshow_tool.config import Settings
from close_noshow_tool.db import create_db_engine, init_db
from close_noshow_tool.service import NoShowEvent, NoShowService, build_task_dedup_key


class StubCloseClient:
    def __init__(self) -> None:
        self.users = [
            {
                "id": "user_fallback",
                "email": "admin@example.com",
                "name": "Taylor Admin",
            },
            {
                "id": "user_owner",
                "email": "setter-4@example.com",
                "name": "Morgan Setter",
            },
        ]
        self.lead = {
            "id": "lead_123",
            "display_name": "Thorsten Kötzsch",
            "created_by": "user_owner",
            "custom": {},
            "contacts": [
                {
                    "id": "cont_123",
                    "emails": [{"type": "office", "email": "hallo@thorstenkoetzsch.de"}],
                    "phones": [{"type": "mobile", "phone": "+491234567890"}],
                }
            ],
            "tasks": [],
        }
        self.created_tasks: list[dict[str, str | None]] = []
        self.updated_tasks: list[tuple[str, dict[str, object]]] = []
        self.task_by_id: dict[str, dict[str, object]] = {}
        self.updated_meeting_outcomes: list[tuple[str, str]] = []
        self.started_sequences: list[dict[str, str | None]] = []

    def list_users(self) -> list[dict[str, str]]:
        return list(self.users)

    def get_lead(self, lead_id: str) -> dict[str, object]:
        assert lead_id == self.lead["id"]
        return self.lead

    def list_tasks(self, lead_id: str, *, limit: int = 100) -> list[dict[str, object]]:
        assert lead_id == self.lead["id"]
        return list(self.lead.get("tasks") or [])[:limit]

    def create_task(
        self,
        *,
        lead_id: str,
        text: str,
        assigned_to: str | None = None,
        deduplication_key: str | None = None,
    ) -> dict[str, str]:
        self.created_tasks.append(
            {
                "lead_id": lead_id,
                "text": text,
                "assigned_to": assigned_to,
                "deduplication_key": deduplication_key,
            }
        )
        return {"id": f"task_created_{len(self.created_tasks)}"}

    def add_note_html(self, lead_id: str, note_html: str) -> dict[str, str]:
        return {"id": "note_123", "lead_id": lead_id, "note_html": note_html}

    def update_lead_custom_field(self, lead_id: str, field_id: str, value: str) -> dict[str, str]:
        self.lead.setdefault("custom", {})[field_id] = value
        return {"id": lead_id}

    def get_task(self, task_id: str) -> dict[str, object]:
        return self.task_by_id.get(task_id, {"id": task_id, "is_complete": False})

    def update_task(self, task_id: str, payload: dict[str, object]) -> dict[str, str]:
        self.updated_tasks.append((task_id, payload))
        return {"id": task_id}

    def update_meeting_outcome(self, meeting_id: str, outcome_id: str) -> dict[str, str]:
        self.updated_meeting_outcomes.append((meeting_id, outcome_id))
        return {"id": meeting_id, "outcome_id": outcome_id}

    def list_sequence_subscriptions(
        self,
        *,
        lead_id: str,
        sequence_id: str,
        status: str = "active",
    ) -> list[dict[str, object]]:
        return []

    def list_recent_emails(self, lead_id: str, *, limit: int = 20) -> list[dict[str, object]]:
        return []

    def start_sequence(
        self,
        *,
        contact_id: str,
        sequence_id: str,
        contact_email: str,
        sender_name: str,
        sender_email: str | None,
        sender_account_id: str | None,
    ) -> dict[str, str]:
        self.started_sequences.append(
            {
                "contact_id": contact_id,
                "sequence_id": sequence_id,
                "contact_email": contact_email,
                "sender_name": sender_name,
                "sender_email": sender_email,
                "sender_account_id": sender_account_id,
            }
        )
        return {"id": "sub_123"}


class StubGoogleCalendarClient:
    def list_events(self, *, calendar_id: str, time_min: str, time_max: str) -> list[dict[str, object]]:
        return []


class OneEventNoShowService(NoShowService):
    def __init__(self, *args, events: list[NoShowEvent], **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._events = events

    def _iter_detection_events(self) -> list[NoShowEvent]:
        return list(self._events)


def build_service(*, close_client: StubCloseClient, events: list[NoShowEvent]) -> NoShowService:
    settings = Settings(_env_file=None, database_url="sqlite:///:memory:")
    engine = create_db_engine(settings)
    init_db(engine)
    session = Session(engine)
    return OneEventNoShowService(
        settings=settings,
        session=session,
        close_client=close_client,
        gcal_client=StubGoogleCalendarClient(),
        events=events,
    )


def test_detect_creates_task_with_deduplication_key():
    close_client = StubCloseClient()
    starts_at = datetime.now(UTC) - timedelta(hours=1)
    service = build_service(
        close_client=close_client,
        events=[
            NoShowEvent(
                meeting_id="meet_123",
                lead_id="lead_123",
                title="Demo Call",
                user_id="user_owner",
                user_name="Morgan Setter",
                calendar_id="setter-4@example.com",
                starts_at=starts_at,
                ends_at=starts_at + timedelta(minutes=30),
                trigger_reason="calendar_declined_no_show",
                reason="Google Kalender: Teilnehmer hat abgesagt",
                source="calendar",
            )
        ],
    )

    result = service.detect()

    assert result["task_created"] == 1
    assert close_client.created_tasks[0]["deduplication_key"] == build_task_dedup_key("meet_123")


def test_detect_imports_existing_embedded_lead_task_without_creating_duplicate():
    close_client = StubCloseClient()
    close_client.lead["tasks"] = [
        {
            "id": "task_existing",
            "assigned_to": "user_owner",
            "is_complete": False,
            "date_created": "2026-04-05T08:00:00+00:00",
            "text": "\n".join(
                [
                    "NoShow Automation",
                    "meeting_id=meet_123",
                    "trigger_reason=calendar_declined_no_show",
                    "reason=Google Kalender: Teilnehmer hat abgesagt",
                    "starts_at=2026-04-05T07:00:00+00:00",
                    "ends_at=2026-04-05T07:30:00+00:00",
                ]
            ),
        }
    ]
    service = build_service(
        close_client=close_client,
        events=[
            NoShowEvent(
                meeting_id="meet_123",
                lead_id="lead_123",
                title="Demo Call",
                user_id="user_owner",
                user_name="Morgan Setter",
                calendar_id="setter-4@example.com",
                starts_at=datetime(2026, 4, 5, 7, 0, tzinfo=UTC),
                ends_at=datetime(2026, 4, 5, 7, 30, tzinfo=UTC),
                trigger_reason="calendar_declined_no_show",
                reason="Google Kalender: Teilnehmer hat abgesagt",
                source="calendar",
            )
        ],
    )

    result = service.detect()

    assert result["imported_existing"] == 1
    assert result["task_created"] == 0
    assert close_client.created_tasks == []


def test_cleanup_duplicates_closes_older_open_tasks():
    close_client = StubCloseClient()
    close_client.lead["tasks"] = [
        {
            "id": "task_newest",
            "assigned_to": "user_owner",
            "is_complete": False,
            "date_created": "2026-04-05T09:00:00+00:00",
            "text": "NoShow Automation\nmeeting_id=meet_123\nreason=A",
        },
        {
            "id": "task_older_open",
            "assigned_to": "user_owner",
            "is_complete": False,
            "date_created": "2026-04-05T08:00:00+00:00",
            "text": "NoShow Automation\nmeeting_id=meet_123\nreason=A",
        },
        {
            "id": "task_older_done",
            "assigned_to": "user_owner",
            "is_complete": True,
            "date_created": "2026-04-05T07:00:00+00:00",
            "text": "NoShow Automation\nmeeting_id=meet_123\nreason=A",
        },
    ]
    service = build_service(close_client=close_client, events=[])

    result = service.cleanup_duplicates(lead_id="lead_123")

    assert result["kept"] == 1
    assert result["closed_duplicates"] == 1
    assert close_client.updated_tasks == [("task_older_open", {"is_complete": True})]


def test_should_start_sequence_blocks_recent_outgoing_email():
    close_client = StubCloseClient()
    service = build_service(close_client=close_client, events=[])
    record = type(
        "Record",
        (),
        {"starts_at": datetime.now(UTC) - timedelta(hours=2)},
    )()

    should_start = service._should_start_sequence(
        lead=close_client.lead,
        record=record,
        active_subs=[],
        recent_emails=[
            {
                "direction": "outgoing",
                "date_sent": (datetime.now(UTC) - timedelta(minutes=30)).isoformat(),
            }
        ],
        context={
            "contact_id": "cont_123",
            "contact_email": "hallo@thorstenkoetzsch.de",
            "sender_account_id": "emailacct_123",
        },
    )

    assert should_start is False


def test_release_ignores_completed_non_automation_task():
    close_client = StubCloseClient()
    close_client.task_by_id["task_wrong"] = {
        "id": "task_wrong",
        "is_complete": True,
        "text": "NoShow",
        "assigned_to": "user_owner",
    }
    service = build_service(close_client=close_client, events=[])
    record = service._get_or_create_record(
        NoShowEvent(
            meeting_id="meet_123",
            lead_id="lead_123",
            title="Demo Call",
            user_id="user_owner",
            user_name="Morgan Setter",
            calendar_id="setter-4@example.com",
            starts_at=datetime(2026, 4, 5, 7, 0, tzinfo=UTC),
            ends_at=datetime(2026, 4, 5, 7, 30, tzinfo=UTC),
            trigger_reason="calendar_declined_no_show",
            reason="Google Kalender: Teilnehmer hat abgesagt",
            source="calendar",
        )
    )
    record.automation_task_id = "task_wrong"
    service.session.add(record)
    service.session.commit()

    result = service.release()

    assert result["released"] == 0
    assert result["waiting"] == 1
    assert close_client.updated_meeting_outcomes == []
    assert close_client.started_sequences == []
    assert close_client.created_tasks == []
