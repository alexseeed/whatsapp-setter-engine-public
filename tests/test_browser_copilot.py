from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from whatsapp_setter_engine.adapters.browser_copilot import PlaywrightBrowserCopilotClient
from whatsapp_setter_engine.config import Settings
from whatsapp_setter_engine.models import (
    BrowserConversation,
    BrowserConversationMessage,
    BrowserPlatform,
    MessageDirection,
    MessageIntent,
)
from whatsapp_setter_engine.schemas import (
    BrowserThreadMessagePayload,
    BrowserThreadSnapshot,
    ManagerDecision,
    ReviewDecision,
    SpecialistDraft,
)
from whatsapp_setter_engine.services.browser_copilot import BrowserCopilotService
from whatsapp_setter_engine.services.system_state import (
    get_browser_copilot_settings,
    update_browser_copilot_settings,
)


class _DummyAgentic:
    async def manager(self, _context):
        return ManagerDecision(
            route="follow_up",
            objective="Antworten",
            intent=MessageIntent.DIRECT_REPLY,
            stage="warm_reply",
        )

    async def specialist(self, _route, _context, manager):
        return SpecialistDraft(
            reply_text="Klingt gut, lass uns dazu kurz sprechen.",
            intent=manager.intent,
            stage=manager.stage,
            message_parts=["Klingt gut, lass uns dazu kurz sprechen."],
        )

    async def reviewer(self, _context, _manager, specialist):
        return ReviewDecision(
            approve=True,
            final_text=specialist.reply_text,
            final_parts=specialist.message_parts,
        )


class _BookingAgentic:
    async def manager(self, _context):
        return ManagerDecision(
            route="booking",
            objective="Termin vorbereiten",
            intent=MessageIntent.BOOKING,
            stage="booking",
        )

    async def specialist(self, _route, _context, manager):
        return SpecialistDraft(
            reply_text="Ja, lass uns dafuer kurz sprechen. Welcher Termin passt dir?",
            intent=manager.intent,
            stage=manager.stage,
            message_parts=["Ja, lass uns dafuer kurz sprechen. Welcher Termin passt dir?"],
        )

    async def reviewer(self, _context, _manager, specialist):
        return ReviewDecision(
            approve=True,
            final_text=specialist.reply_text,
            final_parts=specialist.message_parts,
        )


class _OpenerAgentic(_DummyAgentic):
    async def manager(self, context):
        assert context.metadata["browser_extra_state"]["linkedin_network_connection"] is True
        assert "angenommenen Vernetzung" in context.metadata["human_instruction"]
        return ManagerDecision(
            route="opener",
            objective="Neue LinkedIn-Verbindung begrüßen",
            intent=MessageIntent.OPENER,
            stage="network_opener",
        )

    async def specialist(self, _route, context, manager):
        first_name = context.lead_name.split()[0]
        text = f"Hey {first_name}, danke fürs Vernetzen. Wie läuft es aktuell bei euch?"
        return SpecialistDraft(
            reply_text=text,
            intent=manager.intent,
            stage=manager.stage,
            message_parts=[text],
        )


class _FailingAgentic:
    async def manager(self, _context):
        raise RuntimeError("Gemini 503")

    async def specialist(self, _route, _context, _manager):
        raise RuntimeError("should not be called")

    async def reviewer(self, _context, _manager, _specialist):
        raise RuntimeError("should not be called")


class _DummyBrowserClient:
    def __init__(self, snapshots: list[BrowserThreadSnapshot] | None = None):
        self.snapshots = snapshots or []
        self.sent: list[dict[str, str]] = []

    async def sync_warm_threads(self, _platform, *, limit: int = 8):
        return self.snapshots[:limit]

    async def send_message(self, platform, *, thread_key: str, thread_url: str | None, text: str):
        payload = {
            "platform": str(platform),
            "thread_key": thread_key,
            "thread_url": thread_url or "",
            "text": text,
        }
        self.sent.append(payload)
        return {"status": "sent", **payload}


class _FakeLinkedInAnchor:
    def __init__(self, href: str):
        self.href = href

    @property
    def first(self):
        return self

    async def get_attribute(self, name: str):
        if name == "href":
            return self.href
        return None


class _FakeLinkedInRow:
    def __init__(self, *, page, label: str, href: str):
        self.page = page
        self.label = label
        self.href = href

    async def inner_text(self):
        return self.label

    async def scroll_into_view_if_needed(self, timeout: int = 1000):
        return None

    def locator(self, _selector: str):
        return _FakeLinkedInAnchor(self.href)

    async def click(self, timeout: int = 10000):
        await self.page.goto(self.href, wait_until="commit", timeout=timeout)


class _FakeLinkedInRowsLocator:
    def __init__(self, rows):
        self.rows = rows

    async def count(self):
        return len(self.rows)

    def nth(self, idx: int):
        return self.rows[idx]


class _FakeLinkedInPage:
    def __init__(self, targets: dict[str, dict[str, str]]):
        self.targets = targets
        self.url = "https://www.linkedin.com/messaging/"
        self.current_name = ""
        self.active_label = ""
        self.rows = []

    def locator(self, selector: str):
        assert selector == "li.msg-conversation-listitem"
        return _FakeLinkedInRowsLocator(self.rows)

    async def goto(self, url: str, wait_until: str = "commit", timeout: int = 10000):
        del wait_until, timeout
        self.url = url
        target = self.targets.get(url, {})
        self.current_name = target.get("current_name", "")
        self.active_label = target.get("active_label", "")

    async def wait_for_timeout(self, _ms: int):
        return None


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _service(
    session: Session,
    *,
    browser_client: _DummyBrowserClient,
    settings: Settings | None = None,
    agentic=None,
) -> BrowserCopilotService:
    return BrowserCopilotService(
        session=session,
        settings=settings or Settings(app_env="development", browser_copilot_reply_cooldown_minutes=0),
        close_client=object(),
        agentic=agentic or _DummyAgentic(),
        browser_client=browser_client,
    )


def _always_open_settings() -> Settings:
    return Settings(
        app_env="development",
        browser_copilot_reply_cooldown_minutes=0,
        outbound_business_hours_start=0,
        outbound_business_hours_end=24,
    )


def _snapshot(messages: list[BrowserThreadMessagePayload]) -> BrowserThreadSnapshot:
    return BrowserThreadSnapshot(
        platform="linkedin",
        thread_key="thread-1",
        display_name="Max Mustermann",
        thread_url="https://www.linkedin.com/messaging/thread/1/",
        profile_url="https://www.linkedin.com/in/max-mustermann/",
        unread=True,
        can_send=True,
        messages=messages,
    )


def test_browser_settings_return_configured_channel():
    settings = Settings(app_env="development", browser_copilot_browser_channel=" chrome ")

    assert settings.get_browser_channel() == "chrome"


def test_browser_settings_prefer_existing_configured_executable(tmp_path: Path):
    executable = tmp_path / "Google Chrome"
    executable.write_text("")
    settings = Settings(
        app_env="development",
        browser_copilot_browser_channel="chrome",
        browser_copilot_browser_executable_path=str(executable),
    )

    assert settings.get_browser_executable_path() == str(executable.resolve())


@pytest.mark.asyncio
async def test_scan_and_open_linkedin_thread_skips_wrong_opened_match():
    client = PlaywrightBrowserCopilotClient(Settings(app_env="development"))
    expected = client._normalize_thread_label("Uwe Hiltmann")
    wrong_url = "https://www.linkedin.com/messaging/thread/wrong/"
    right_url = "https://www.linkedin.com/messaging/thread/right/"
    page = _FakeLinkedInPage(
        {
            wrong_url: {
                "current_name": "Omran Zeitun",
                "active_label": "Omran Zeitun aktuelle Unterhaltung",
            },
            right_url: {
                "current_name": "Uwe Hiltmann",
                "active_label": "Uwe Hiltmann aktuelle Unterhaltung",
            },
        }
    )
    page.rows = [
        _FakeLinkedInRow(page=page, label="Uwe Hiltmann\n😃", href=wrong_url),
        _FakeLinkedInRow(page=page, label="Uwe Hiltmann\n😃", href=right_url),
    ]

    async def fake_extract_display_name(fake_page, _platform):
        return fake_page.current_name

    async def fake_extract_active_label(fake_page):
        return fake_page.active_label

    async def fake_scroll(_page, to_top: bool = False):
        del to_top
        return False

    client._extract_display_name = fake_extract_display_name
    client._extract_active_linkedin_thread_label = fake_extract_active_label
    client._scroll_linkedin_thread_list = fake_scroll

    matched = await client._scan_and_open_linkedin_thread(page, expected)

    assert matched is True
    assert page.url == right_url


@pytest.mark.asyncio
async def test_open_linkedin_thread_prefers_thread_url_before_scanning():
    client = PlaywrightBrowserCopilotClient(Settings(app_env="development"))
    thread_url = "https://www.linkedin.com/messaging/thread/direct/"
    page = _FakeLinkedInPage(
        {
            thread_url: {
                "current_name": "Barbara Katharina Meyer",
                "active_label": "Barbara Katharina Meyer aktuelle Unterhaltung",
            },
        }
    )

    async def fake_extract_display_name(fake_page, _platform):
        return fake_page.current_name

    async def fake_extract_active_label(fake_page):
        return fake_page.active_label

    async def fail_scan(*_args, **_kwargs):
        raise AssertionError("LinkedIn thread URL should be opened before list scan")

    client._extract_display_name = fake_extract_display_name
    client._extract_active_linkedin_thread_label = fake_extract_active_label
    client._scan_and_open_linkedin_thread = fail_scan

    await client._open_thread(
        page,
        "linkedin",
        thread_key="Barbara Katharina Meyer",
        thread_url=thread_url,
    )

    assert page.url == thread_url


@pytest.mark.asyncio
async def test_initial_sync_creates_baseline_without_manual_handoff(session: Session):
    now = datetime.now(timezone.utc)
    browser_client = _DummyBrowserClient(
        snapshots=[
            _snapshot(
                [
                    BrowserThreadMessagePayload(
                        direction="inbound",
                        text="Hey Taylor, danke fuer die Nachricht.",
                        created_at=now - timedelta(days=2),
                        author_name="Max",
                    ),
                    BrowserThreadMessagePayload(
                        direction="outbound",
                        text="Sehr gerne, was ist gerade euer groesstes Thema?",
                        created_at=now - timedelta(days=2) + timedelta(minutes=4),
                        author_name="Taylor",
                    ),
                ]
            )
        ]
    )
    service = _service(session, browser_client=browser_client)

    synced, new_messages, reasons = await service.sync_platform_threads(
        platform="linkedin",
        limit=4,
        platform_settings={"autosend": True, "followups_enabled": True},
    )

    conversation = session.exec(select(BrowserConversation)).one()
    assert synced == 1
    assert new_messages == 2
    assert reasons == []
    assert conversation.handed_off is False
    assert conversation.touchpoints_count == 1
    assert conversation.extra_state["initialized"] is True
    assert conversation.extra_state["platform"] == "linkedin"


@pytest.mark.asyncio
async def test_initial_sync_preserves_message_order_without_explicit_timestamps(session: Session):
    browser_client = _DummyBrowserClient(
        snapshots=[
            _snapshot(
                [
                    BrowserThreadMessagePayload(
                        direction="outbound",
                        text="Hey Karen, willst du den Zugang?",
                        author_name="Taylor",
                    ),
                    BrowserThreadMessagePayload(
                        direction="inbound",
                        text="Hi Alex, worum geht es genau?",
                        author_name="Karen",
                    ),
                ]
            )
        ]
    )
    service = _service(session, browser_client=browser_client)

    await service.sync_platform_threads(
        platform="linkedin",
        limit=4,
        platform_settings={"autosend": True, "followups_enabled": True},
    )

    conversation = session.exec(select(BrowserConversation)).one()
    assert conversation.last_outbound_at is not None
    assert conversation.last_inbound_at is not None
    assert conversation.last_inbound_at > conversation.last_outbound_at
    assert conversation.last_message_text == "Hi Alex, worum geht es genau?"


@pytest.mark.asyncio
async def test_second_sync_detects_manual_outbound_handoff(session: Session):
    now = datetime.now(timezone.utc)
    browser_client = _DummyBrowserClient(
        snapshots=[
            _snapshot(
                [
                    BrowserThreadMessagePayload(
                        direction="inbound",
                        text="Hallo",
                        created_at=now - timedelta(hours=3),
                        author_name="Max",
                    ),
                    BrowserThreadMessagePayload(
                        direction="outbound",
                        text="Hi Max, freut mich.",
                        created_at=now - timedelta(hours=2, minutes=55),
                        author_name="Taylor",
                    ),
                ]
            )
        ]
    )
    service = _service(session, browser_client=browser_client, settings=_always_open_settings())
    await service.sync_platform_threads(platform="linkedin", limit=4, platform_settings={})

    browser_client.snapshots = [
        _snapshot(
            [
                BrowserThreadMessagePayload(
                    direction="inbound",
                    text="Hallo",
                    created_at=now - timedelta(hours=3),
                    author_name="Max",
                ),
                BrowserThreadMessagePayload(
                    direction="outbound",
                    text="Hi Max, freut mich.",
                    created_at=now - timedelta(hours=2, minutes=55),
                    author_name="Taylor",
                ),
                BrowserThreadMessagePayload(
                    direction="outbound",
                    text="Ich uebernehme hier persoenlich, lass uns morgen sprechen.",
                    created_at=now - timedelta(minutes=20),
                    author_name="Taylor",
                ),
            ]
        )
    ]
    await service.sync_platform_threads(platform="linkedin", limit=4, platform_settings={})

    conversation = session.exec(select(BrowserConversation)).one()
    assert conversation.handed_off is True
    assert conversation.extra_state["manual_handoff_reason"] == "browser_outbound_detected"


@pytest.mark.asyncio
async def test_second_sync_does_not_flag_own_multiline_outbound_as_manual_handoff(session: Session):
    now = datetime.now(timezone.utc)
    browser_client = _DummyBrowserClient(
        snapshots=[
            _snapshot(
                [
                    BrowserThreadMessagePayload(
                        direction="inbound",
                        text="Wie filtert ihr die Leads aktuell?",
                        created_at=now - timedelta(minutes=10),
                        author_name="Karen",
                    ),
                    BrowserThreadMessagePayload(
                        direction="outbound",
                        text="Wir schauen auf das Timing.\nWie geht ihr heute vor?",
                        created_at=now - timedelta(minutes=5),
                        author_name="Taylor",
                    ),
                ]
            )
        ]
    )
    service = _service(session, browser_client=browser_client, settings=_always_open_settings())
    await service.sync_platform_threads(platform="linkedin", limit=4, platform_settings={})

    browser_client.snapshots = [
        _snapshot(
            [
                BrowserThreadMessagePayload(
                    direction="inbound",
                    text="Wie filtert ihr die Leads aktuell?",
                    created_at=now - timedelta(minutes=10),
                    author_name="Karen",
                ),
                BrowserThreadMessagePayload(
                    direction="outbound",
                    text="Wir schauen auf das Timing. Wie geht ihr heute vor?",
                    created_at=now - timedelta(minutes=5),
                    author_name="Taylor",
                ),
            ]
        )
    ]
    _synced, _new_messages, reasons = await service.sync_platform_threads(
        platform="linkedin",
        limit=4,
        platform_settings={},
    )

    conversation = session.exec(select(BrowserConversation)).one()
    assert conversation.handed_off is False
    assert reasons == []


@pytest.mark.asyncio
async def test_second_sync_does_not_flag_linkedin_pm_prefixed_own_outbound_as_manual_handoff(session: Session):
    now = datetime.now(timezone.utc)
    browser_client = _DummyBrowserClient(
        snapshots=[
            _snapshot(
                [
                    BrowserThreadMessagePayload(
                        direction="inbound",
                        text="Gerne, schick mir den Zugang.",
                        created_at=now - timedelta(minutes=10),
                        author_name="Karen",
                    ),
                ]
            )
        ]
    )
    service = _service(session, browser_client=browser_client, settings=_always_open_settings())
    await service.sync_platform_threads(platform="linkedin", limit=4, platform_settings={})

    conversation = session.exec(select(BrowserConversation)).one()
    sent_text = "Alles klar Karen, ich schick dir den Zugang direkt rüber"
    conversation.last_outbound_at = now - timedelta(minutes=4)
    conversation.last_message_text = sent_text
    conversation.recent_outbound_texts = [sent_text]
    conversation.extra_state = {**conversation.extra_state, "browser_copilot_has_sent": True}
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            sender_identity="Taylor",
            text=sent_text,
            normalized_text=service._normalize_message_text(sent_text),
            message_parts=[sent_text],
            meta={"platform": "linkedin", "source": "browser_copilot", "mode": "reply"},
            created_at=now - timedelta(minutes=4),
        )
    )
    session.commit()

    browser_client.snapshots = [
        _snapshot(
            [
                BrowserThreadMessagePayload(
                    direction="inbound",
                    text="Gerne, schick mir den Zugang.",
                    created_at=now - timedelta(minutes=10),
                    author_name="Karen",
                ),
                BrowserThreadMessagePayload(
                    direction="outbound",
                    text=f"PM {sent_text}",
                    created_at=now - timedelta(minutes=4),
                    author_name="Taylor",
                ),
            ]
        )
    ]
    _synced, _new_messages, reasons = await service.sync_platform_threads(
        platform="linkedin",
        limit=4,
        platform_settings={},
    )

    assert conversation.handed_off is False
    assert reasons == []


@pytest.mark.asyncio
async def test_second_sync_does_not_flag_prefixed_skool_outbound_as_manual_handoff(session: Session):
    now = datetime.now(timezone.utc)
    settings = Settings(app_env="development", browser_copilot_reply_cooldown_minutes=0)
    browser_client = _DummyBrowserClient(
        snapshots=[
            BrowserThreadSnapshot(
                platform="skool",
                thread_key="Marie-Christine Kort",
                display_name="Marie-Christine Kort",
                thread_url="https://www.skool.com/freelancer-masterclass",
                profile_url="https://www.skool.com/@marie-christine-kort-6371",
                unread=True,
                can_send=True,
                messages=[
                    BrowserThreadMessagePayload(
                        direction="inbound",
                        text="Marie-Christine Kort • 20d Ich habe mich eben vorgestellt und bin gespannt, wie sich der Weg hier fuer mich gestalten wird.",
                        created_at=now - timedelta(minutes=20),
                        author_name="Marie-Christine Kort",
                    ),
                    BrowserThreadMessagePayload(
                        direction="outbound",
                        text="Sehr cool, danke dir Marie-Christine. Was ist gerade dein Hauptthema?",
                        created_at=now - timedelta(minutes=10),
                        author_name=settings.browser_copilot_sender_name,
                    ),
                ],
            )
        ]
    )
    service = _service(session, browser_client=browser_client, settings=settings)
    await service.sync_platform_threads(platform="skool", limit=4, platform_settings={})

    browser_client.snapshots = [
        BrowserThreadSnapshot(
            platform="skool",
            thread_key="Marie-Christine Kort",
            display_name="Marie-Christine Kort",
            thread_url="https://www.skool.com/freelancer-masterclass",
            profile_url="https://www.skool.com/@marie-christine-kort-6371",
            unread=True,
            can_send=True,
            messages=[
                BrowserThreadMessagePayload(
                    direction="inbound",
                    text="Marie-Christine Kort • 20d Ich habe mich eben vorgestellt und bin gespannt, wie sich der Weg hier fuer mich gestalten wird.",
                    created_at=now - timedelta(minutes=20),
                    author_name="Marie-Christine Kort",
                ),
                BrowserThreadMessagePayload(
                    direction="outbound",
                    text=f"{settings.browser_copilot_sender_name} 2:52pm Sehr cool, danke dir Marie-Christine. Was ist gerade dein Hauptthema?",
                    created_at=now - timedelta(minutes=10),
                    author_name=settings.browser_copilot_sender_name,
                ),
            ],
        )
    ]

    _synced, _new_messages, reasons = await service.sync_platform_threads(
        platform="skool",
        limit=4,
        platform_settings={},
    )

    conversation = session.exec(select(BrowserConversation)).one()
    assert conversation.handed_off is False
    assert reasons == []


@pytest.mark.asyncio
async def test_run_autopilot_replies_to_fresh_warm_inbound(session: Session):
    now = datetime.now(timezone.utc)
    conversation = BrowserConversation(
        platform=BrowserPlatform.LINKEDIN,
        thread_key="linkedin:thread-1",
        display_name="Warm Lead",
        thread_url="https://www.linkedin.com/messaging/thread/1/",
        can_send=True,
        autosend_enabled=True,
        followups_enabled=True,
        last_inbound_at=now - timedelta(hours=1),
        last_outbound_at=now - timedelta(hours=3),
        last_message_text="Klingt spannend, wie laeuft das genau?",
        touchpoints_count=1,
        extra_state={
            "initialized": True,
            "autopilot_ready_at": (now - timedelta(days=1)).isoformat(),
            "browser_copilot_has_sent": True,
            "silent_followups": 0,
        },
    )
    session.add(conversation)
    session.flush()
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            text="Hi, ich melde mich wegen deiner Anfrage.",
            normalized_text="hi, ich melde mich wegen deiner anfrage.",
            message_parts=["Hi, ich melde mich wegen deiner Anfrage."],
            created_at=now - timedelta(hours=3),
        )
    )
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.INBOUND,
            text="Klingt spannend, wie laeuft das genau?",
            normalized_text="klingt spannend, wie laeuft das genau?",
            message_parts=["Klingt spannend, wie laeuft das genau?"],
            created_at=now - timedelta(hours=1),
        )
    )

    browser_client = _DummyBrowserClient([])
    service = _service(session, browser_client=browser_client, settings=_always_open_settings())
    sent, skipped, reasons = await service.run_autopilot(
        platform="linkedin",
        platform_settings={
            "enabled": True,
            "autosend": True,
            "followups_enabled": True,
            "reply_only": False,
            "daily_limit": 10,
            "business_hours_only": False,
        },
        limit=3,
    )

    messages = session.exec(
        select(BrowserConversationMessage).where(BrowserConversationMessage.conversation_id == conversation.id)
    ).all()
    bot_messages = [message for message in messages if (message.meta or {}).get("source") == "browser_copilot"]
    assert sent == 1
    assert skipped == 0
    assert reasons == []
    assert len(browser_client.sent) == 1
    assert len(bot_messages) == 1


@pytest.mark.asyncio
async def test_process_platform_cycle_allows_disabled_reply_run_for_warm_replies(session: Session):
    now = datetime.now(timezone.utc)
    conversation = BrowserConversation(
        platform=BrowserPlatform.LINKEDIN,
        thread_key="linkedin:thread-disabled",
        display_name="Warm Lead",
        thread_url="https://www.linkedin.com/messaging/thread/disabled/",
        can_send=True,
        autosend_enabled=True,
        followups_enabled=True,
        last_inbound_at=now - timedelta(hours=1),
        last_outbound_at=now - timedelta(hours=3),
        last_message_text="Klingt spannend, wie laeuft das genau?",
        touchpoints_count=1,
        extra_state={
            "initialized": True,
            "autopilot_ready_at": (now - timedelta(days=1)).isoformat(),
            "browser_copilot_has_sent": True,
            "silent_followups": 0,
        },
    )
    session.add(conversation)
    session.flush()
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            text="Hi, ich melde mich wegen deiner Anfrage.",
            normalized_text="hi, ich melde mich wegen deiner anfrage.",
            message_parts=["Hi, ich melde mich wegen deiner Anfrage."],
            created_at=now - timedelta(hours=3),
        )
    )
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.INBOUND,
            text="Klingt spannend, wie laeuft das genau?",
            normalized_text="klingt spannend, wie laeuft das genau?",
            message_parts=["Klingt spannend, wie laeuft das genau?"],
            created_at=now - timedelta(hours=1),
        )
    )

    browser_client = _DummyBrowserClient([])
    service = _service(session, browser_client=browser_client, settings=_always_open_settings())
    result = await service.process_platform_cycle(
        platform="linkedin",
        sync_limit=3,
        respond_limit=3,
        allow_disabled_reply_run=True,
    )

    assert result.sent_messages == 1
    assert result.reasons == []
    assert len(browser_client.sent) == 1


@pytest.mark.asyncio
async def test_linkedin_new_connection_opener_requires_network_signal(session: Session):
    now = datetime.now(timezone.utc)
    browser_client = _DummyBrowserClient(
        snapshots=[
            BrowserThreadSnapshot(
                platform="linkedin",
                thread_key="linkedin:new-connection",
                display_name="Neue Verbindung",
                thread_url="https://www.linkedin.com/messaging/thread/new/",
                can_send=True,
                messages=[
                    BrowserThreadMessagePayload(
                        direction="inbound",
                        text="You are now connected",
                        created_at=now - timedelta(minutes=5),
                        author_name="LinkedIn",
                    )
                ],
                meta={"preview_text": "You are now connected"},
            )
        ]
    )
    service = _service(
        session,
        browser_client=browser_client,
        settings=_always_open_settings(),
        agentic=_OpenerAgentic(),
    )
    await service.sync_platform_threads(
        platform="linkedin",
        limit=4,
        platform_settings={"autosend": True, "followups_enabled": False},
    )
    conversation = session.exec(select(BrowserConversation)).one()
    conversation.last_inbound_at = None
    conversation.touchpoints_count = 0
    session.commit()

    sent, skipped, reasons = await service.run_autopilot(
        platform="linkedin",
        platform_settings={
            "enabled": True,
            "autosend": True,
            "followups_enabled": False,
            "reply_only": False,
            "daily_limit": 20,
            "business_hours_only": False,
            "allow_new_connection_openers": True,
        },
        limit=20,
    )

    assert sent == 1
    assert skipped == 0
    assert reasons == []
    assert browser_client.sent[0]["text"].startswith("Hey Neue, danke fürs Vernetzen")


@pytest.mark.asyncio
async def test_linkedin_new_connection_opener_falls_back_when_llm_is_unavailable(session: Session):
    now = datetime.now(timezone.utc)
    browser_client = _DummyBrowserClient(
        snapshots=[
            BrowserThreadSnapshot(
                platform="linkedin",
                thread_key="linkedin:new-connection",
                display_name="Max Mustermann",
                thread_url="https://www.linkedin.com/messaging/thread/new/",
                can_send=True,
                messages=[
                    BrowserThreadMessagePayload(
                        direction="inbound",
                        text="You are now connected",
                        created_at=now - timedelta(minutes=5),
                        author_name="LinkedIn",
                    )
                ],
                meta={"preview_text": "You are now connected"},
            )
        ]
    )
    service = _service(
        session,
        browser_client=browser_client,
        settings=_always_open_settings(),
        agentic=_FailingAgentic(),
    )
    await service.sync_platform_threads(
        platform="linkedin",
        limit=4,
        platform_settings={"autosend": True, "followups_enabled": False},
    )
    conversation = session.exec(select(BrowserConversation)).one()
    conversation.last_inbound_at = None
    conversation.touchpoints_count = 0
    session.commit()

    sent, skipped, reasons = await service.run_autopilot(
        platform="linkedin",
        platform_settings={
            "enabled": True,
            "autosend": True,
            "followups_enabled": False,
            "reply_only": False,
            "daily_limit": 20,
            "business_hours_only": False,
            "allow_new_connection_openers": True,
        },
        limit=20,
    )

    assert sent == 1
    assert skipped == 0
    assert reasons == []
    assert browser_client.sent[0]["text"].startswith("Hey Max, danke fürs Vernetzen")


@pytest.mark.asyncio
async def test_process_platform_cycle_disabled_reply_run_still_blocks_followups(session: Session):
    now = datetime.now(timezone.utc)
    conversation = BrowserConversation(
        platform=BrowserPlatform.SKOOL,
        thread_key="skool:thread-followup",
        display_name="Warm Member",
        thread_url="https://www.skool.com/chat/2",
        can_send=True,
        autosend_enabled=True,
        followups_enabled=True,
        last_inbound_at=now - timedelta(days=4),
        last_outbound_at=now - timedelta(days=3),
        last_message_text="Alles klar, ich schaue spaeter rein.",
        touchpoints_count=1,
        extra_state={
            "initialized": True,
            "autopilot_ready_at": (now - timedelta(days=7)).isoformat(),
            "browser_copilot_has_sent": True,
            "silent_followups": 0,
        },
    )
    session.add(conversation)
    session.flush()
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            text="Super, ich schicke dir gleich was rueber.",
            normalized_text="super, ich schicke dir gleich was rueber.",
            message_parts=["Super, ich schicke dir gleich was rueber."],
            created_at=now - timedelta(days=3),
        )
    )
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.INBOUND,
            text="Alles klar, ich schaue spaeter rein.",
            normalized_text="alles klar, ich schaue spaeter rein.",
            message_parts=["Alles klar, ich schaue spaeter rein."],
            created_at=now - timedelta(days=4),
        )
    )

    browser_client = _DummyBrowserClient([])
    service = _service(session, browser_client=browser_client, settings=_always_open_settings())
    result = await service.process_platform_cycle(
        platform="skool",
        sync_limit=3,
        respond_limit=3,
        allow_disabled_reply_run=True,
    )

    assert result.sent_messages == 0
    assert result.skipped_threads == 1
    assert browser_client.sent == []


@pytest.mark.asyncio
async def test_send_direct_reply_sends_single_conversation(session: Session):
    now = datetime.now(timezone.utc)
    conversation = BrowserConversation(
        platform=BrowserPlatform.LINKEDIN,
        thread_key="linkedin:thread-2",
        display_name="Karen",
        thread_url="https://www.linkedin.com/messaging/thread/2/",
        can_send=True,
        autosend_enabled=True,
        followups_enabled=False,
        last_inbound_at=now - timedelta(minutes=5),
        last_outbound_at=now - timedelta(hours=1),
        last_message_text="Worum genau geht es in dem Kurs?",
        touchpoints_count=2,
        extra_state={
            "initialized": True,
            "autopilot_ready_at": (now - timedelta(days=1)).isoformat(),
        },
    )
    session.add(conversation)
    session.flush()
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            text="Willst du den Zugang?",
            normalized_text="willst du den zugang?",
            message_parts=["Willst du den Zugang?"],
            created_at=now - timedelta(hours=1),
        )
    )
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.INBOUND,
            text="Worum genau geht es in dem Kurs?",
            normalized_text="worum genau geht es in dem kurs?",
            message_parts=["Worum genau geht es in dem Kurs?"],
            created_at=now - timedelta(minutes=5),
        )
    )

    browser_client = _DummyBrowserClient([])
    service = _service(session, browser_client=browser_client)
    result = await service.send_direct_reply(conversation_id=conversation.id or 0)

    assert result["status"] == "sent"
    assert len(browser_client.sent) == 1
    messages = session.exec(
        select(BrowserConversationMessage).where(BrowserConversationMessage.conversation_id == conversation.id)
    ).all()
    bot_messages = [message for message in messages if (message.meta or {}).get("source") == "browser_copilot_direct"]
    assert len(bot_messages) == 1


@pytest.mark.asyncio
async def test_send_direct_text_uses_explicit_message(session: Session):
    now = datetime.now(timezone.utc)
    conversation = BrowserConversation(
        platform=BrowserPlatform.LINKEDIN,
        thread_key="linkedin:thread-3",
        display_name="Karen",
        thread_url="https://www.linkedin.com/messaging/thread/3/",
        can_send=True,
        autosend_enabled=False,
        followups_enabled=False,
        last_inbound_at=now - timedelta(minutes=5),
        last_message_text="Hi Alex, worum genau geht es?",
        touchpoints_count=1,
        extra_state={
            "initialized": True,
            "autopilot_ready_at": (now - timedelta(days=1)).isoformat(),
        },
    )
    session.add(conversation)
    session.flush()

    browser_client = _DummyBrowserClient([])
    service = _service(session, browser_client=browser_client)
    result = await service.send_direct_text(
        conversation_id=conversation.id or 0,
        text="Ja genau, es geht um einen planbaren Inbound-Prozess mit KI.",
    )

    assert result["status"] == "sent"
    assert len(browser_client.sent) == 1
    assert browser_client.sent[0]["text"] == "Ja genau, es geht um einen planbaren Inbound-Prozess mit KI."
    messages = session.exec(
        select(BrowserConversationMessage).where(BrowserConversationMessage.conversation_id == conversation.id)
    ).all()
    bot_messages = [message for message in messages if (message.meta or {}).get("source") == "browser_copilot_manual_test"]
    assert len(bot_messages) == 1


@pytest.mark.asyncio
async def test_followup_needs_prior_browser_send(session: Session):
    now = datetime.now(timezone.utc)
    conversation = BrowserConversation(
        platform=BrowserPlatform.SKOOL,
        thread_key="skool:thread-1",
        display_name="Warm Member",
        thread_url="https://www.skool.com/chat/1",
        can_send=True,
        autosend_enabled=True,
        followups_enabled=True,
        last_inbound_at=now - timedelta(days=4),
        last_outbound_at=now - timedelta(days=3),
        last_message_text="Alles klar, ich schaue spaeter rein.",
        touchpoints_count=1,
        extra_state={
            "initialized": True,
            "autopilot_ready_at": (now - timedelta(days=7)).isoformat(),
            "silent_followups": 0,
        },
    )
    session.add(conversation)
    session.flush()
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            text="Super, ich schicke dir gleich was rueber.",
            normalized_text="super, ich schicke dir gleich was rueber.",
            message_parts=["Super, ich schicke dir gleich was rueber."],
            created_at=now - timedelta(days=3),
        )
    )
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.INBOUND,
            text="Alles klar, ich schaue spaeter rein.",
            normalized_text="alles klar, ich schaue spaeter rein.",
            message_parts=["Alles klar, ich schaue spaeter rein."],
            created_at=now - timedelta(days=4),
        )
    )

    browser_client = _DummyBrowserClient([])
    service = _service(session, browser_client=browser_client)
    sent, skipped, _reasons = await service.run_autopilot(
        platform="skool",
        platform_settings={
            "enabled": True,
            "autosend": True,
            "followups_enabled": True,
            "reply_only": False,
            "daily_limit": 10,
            "business_hours_only": False,
        },
        limit=3,
    )

    assert sent == 0
    assert skipped == 1
    assert browser_client.sent == []


def test_browser_copilot_settings_merge_and_update(session: Session):
    settings = Settings(app_env="development", browser_copilot_poll_seconds=75)
    initial = get_browser_copilot_settings(session, settings)

    assert initial["poll_seconds"] == 90
    assert initial["platforms"]["linkedin"]["enabled"] is False
    assert initial["platforms"]["skool"]["daily_limit"] == 15

    updated = update_browser_copilot_settings(
        session,
        poll_seconds=180,
        platform_updates={
            "linkedin": {"enabled": True, "reply_only": True},
            "skool": {"daily_limit": 30},
        },
    )

    assert updated["poll_seconds"] == 180
    assert updated["platforms"]["linkedin"]["enabled"] is True
    assert updated["platforms"]["linkedin"]["reply_only"] is True


def test_linkedin_send_verification_counts_new_matching_outbound():
    client = PlaywrightBrowserCopilotClient(Settings(app_env="development"))
    before = [
        BrowserThreadMessagePayload(direction="outbound", text="Hi Karen, willst du den Zugang?"),
        BrowserThreadMessagePayload(direction="inbound", text="Worum geht es genau?"),
    ]
    after = [
        *before,
        BrowserThreadMessagePayload(
            direction="outbound",
            text="Absolut, bei uns geht es konkret um das IBSS und einen planbaren Inbound-Prozess.",
        ),
    ]
    expected = client._normalize_compare_text(
        "Absolut, bei uns geht es konkret um das IBSS und einen planbaren Inbound-Prozess."
    )
    assert client._count_matching_outbounds(before, expected) == 0
    assert client._count_matching_outbounds(after, expected) == 1


def test_expected_message_text_matches_even_without_outbound_direction():
    client = PlaywrightBrowserCopilotClient(Settings(app_env="development"))
    expected = client._normalize_compare_text(
        "Wie filtert ihr eure Kontakte bisher vor – macht ihr das manuell oder eher über grobe Kriterien wie Branche und Größe?"
    )
    assert client._is_expected_message_text(
        "Wie filtert ihr eure Kontakte bisher vor – macht ihr das manuell oder eher über grobe Kriterien wie Branche und Größe?",
        expected,
    )


def test_linkedin_cleaner_ignores_deleted_message_marker():
    client = PlaywrightBrowserCopilotClient(Settings(app_env="development"))
    assert client._clean_linkedin_message_text("Diese Nachricht wurde gelöscht.", "Taylor Admin") == ""


def test_browser_sent_today_counts_direct_browser_replies(session: Session):
    now = datetime.now(timezone.utc)
    conversation = BrowserConversation(
        platform=BrowserPlatform.LINKEDIN,
        thread_key="linkedin:thread-direct-count",
        display_name="Direct Count",
    )
    session.add(conversation)
    session.flush()
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            text="Direct reply",
            normalized_text="direct reply",
            message_parts=["Direct reply"],
            meta={"source": "browser_copilot_direct"},
            created_at=now,
        )
    )

    service = _service(session, browser_client=_DummyBrowserClient([]))

    assert service._browser_sent_today("linkedin") == 1


def test_eligible_mode_allows_first_sync_inbound_at_autopilot_ready_at(session: Session):
    now = datetime.now(timezone.utc)
    conversation = BrowserConversation(
        platform=BrowserPlatform.LINKEDIN,
        thread_key="linkedin:first-sync-inbound",
        display_name="Warm LinkedIn Lead",
        can_send=True,
        autosend_enabled=True,
        last_inbound_at=now,
        last_outbound_at=None,
        last_message_text="Ja, klingt spannend.",
        extra_state={
            "initialized": True,
            "autopilot_ready_at": now.isoformat(),
        },
    )
    session.add(conversation)
    session.flush()
    service = _service(session, browser_client=_DummyBrowserClient([]))

    mode = service._eligible_mode(
        conversation,
        {"reply_only": True, "followups_enabled": False},
        now=now + timedelta(minutes=1),
    )

    assert mode == "reply"


@pytest.mark.asyncio
async def test_sync_notifies_google_chat_for_browser_booking_signal_once(session: Session):
    now = datetime.now(timezone.utc)
    browser_client = _DummyBrowserClient(
        snapshots=[
            _snapshot(
                [
                    BrowserThreadMessagePayload(
                        direction="outbound",
                        text="Wollen wir kurz zu deinem Funnel sprechen?",
                        created_at=now - timedelta(minutes=10),
                        author_name="Taylor",
                    ),
                    BrowserThreadMessagePayload(
                        direction="inbound",
                        text="Ja gerne, lass uns einen Termin machen.",
                        created_at=now - timedelta(minutes=5),
                        author_name="Max",
                    ),
                ]
            )
        ]
    )
    service = _service(session, browser_client=browser_client)
    posted: list[str] = []

    async def fake_post(text: str) -> bool:
        posted.append(text)
        return True

    service._post_google_chat_text = fake_post

    await service.sync_platform_threads(platform="linkedin", limit=4, platform_settings={})
    await service.sync_platform_threads(platform="linkedin", limit=4, platform_settings={})

    conversation = session.exec(select(BrowserConversation)).one()
    assert len(posted) == 1
    assert "Termin-Signal aus LinkedIn" in posted[0]
    assert "Ja gerne, lass uns einen Termin machen." in posted[0]
    assert conversation.extra_state["booking"]["step"] == "await_slot_preference"
    assert conversation.extra_state["last_sales_channel_booking_proposal_key"]


@pytest.mark.asyncio
async def test_autopilot_notifies_google_chat_when_booking_stage_sends_slot_prompt(session: Session):
    now = datetime.now(timezone.utc)
    conversation = BrowserConversation(
        platform=BrowserPlatform.SKOOL,
        thread_key="skool:booking-thread",
        display_name="Warm Member",
        thread_url="https://www.skool.com/chat/booking-thread",
        can_send=True,
        autosend_enabled=True,
        followups_enabled=True,
        last_inbound_at=now - timedelta(hours=1),
        last_outbound_at=now - timedelta(hours=3),
        last_message_text="Ja, ich waere offen fuer ein Gespraech.",
        touchpoints_count=1,
        extra_state={
            "initialized": True,
            "autopilot_ready_at": (now - timedelta(days=1)).isoformat(),
            "browser_copilot_has_sent": True,
            "silent_followups": 0,
        },
    )
    session.add(conversation)
    session.flush()
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.OUTBOUND,
            text="Hi, was ist gerade dein Hauptthema?",
            normalized_text="hi, was ist gerade dein hauptthema?",
            message_parts=["Hi, was ist gerade dein Hauptthema?"],
            created_at=now - timedelta(hours=3),
        )
    )
    session.add(
        BrowserConversationMessage(
            conversation_id=conversation.id or 0,
            direction=MessageDirection.INBOUND,
            text="Ja, ich waere offen fuer ein Gespraech.",
            normalized_text="ja, ich waere offen fuer ein gespraech.",
            message_parts=["Ja, ich waere offen fuer ein Gespraech."],
            created_at=now - timedelta(hours=1),
        )
    )
    service = _service(session, browser_client=_DummyBrowserClient([]), agentic=_BookingAgentic())
    posted: list[str] = []

    async def fake_post(text: str) -> bool:
        posted.append(text)
        return True

    service._post_google_chat_text = fake_post

    sent, skipped, reasons = await service.run_autopilot(
        platform="skool",
        platform_settings={
            "enabled": True,
            "autosend": True,
            "followups_enabled": True,
            "reply_only": False,
            "daily_limit": 10,
            "business_hours_only": False,
        },
        limit=3,
    )

    assert sent == 1
    assert skipped == 0
    assert reasons == []
    assert len(posted) == 1
    assert "Termin-Signal aus Skool" in posted[0]
    assert conversation.extra_state["booking"]["step"] == "await_slot_preference"


def test_classify_platform_state_marks_login_required():
    client = PlaywrightBrowserCopilotClient(Settings(app_env="development"))
    state = client._classify_platform_state(
        "linkedin",
        url="https://www.linkedin.com/login",
        title="Sign in | LinkedIn",
        body_text="Sign in to stay updated on your professional world.",
        thread_list_visible=False,
        composer_visible=False,
        send_button_visible=False,
        chat_launcher_visible=False,
    )

    assert state["status"] == "login_required"
    assert state["needs_login"] is True
    assert state["logged_in"] is False
    assert state["ready"] is False


def test_classify_platform_state_marks_linkedin_restricted():
    client = PlaywrightBrowserCopilotClient(Settings(app_env="development"))
    state = client._classify_platform_state(
        "linkedin",
        url="https://www.linkedin.com/checkpoint/challenge/example",
        title="Security Verification | LinkedIn",
        body_text=(
            "Your account is temporarily restricted because we detected the use "
            "of software that automates activity."
        ),
        thread_list_visible=False,
        composer_visible=False,
        send_button_visible=False,
        chat_launcher_visible=False,
    )

    assert state["status"] == "restricted"
    assert state["restricted"] is True
    assert state["ready"] is False


def test_classify_platform_state_marks_skool_ready_with_chat_ui():
    client = PlaywrightBrowserCopilotClient(Settings(app_env="development"))
    state = client._classify_platform_state(
        "skool",
        url="https://www.skool.com/",
        title="Skool",
        body_text="Community home",
        thread_list_visible=True,
        composer_visible=False,
        send_button_visible=False,
        chat_launcher_visible=True,
    )

    assert state["status"] == "ready"
    assert state["needs_login"] is False
    assert state["logged_in"] is True
    assert state["ready"] is True
