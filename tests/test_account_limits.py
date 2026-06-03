from datetime import datetime, timedelta

import pytest
from sqlmodel import Session, SQLModel, create_engine

from whatsapp_setter_engine.models import ConversationMessage, Lead, ThreadState
from whatsapp_setter_engine.services.account_limits import (
    account_bot_name,
    account_health_rows,
    dynamic_daily_limit,
    is_risk_managed_whatsapp_account,
)


def test_dynamic_daily_limit_unlocks_twenty_at_sixty_percent():
    assert dynamic_daily_limit(
        leads_contacted=25,
        reply_rate=60,
        is_new_whatsapp_account=False,
    ) == 20


def test_dynamic_daily_limit_stays_fifteen_below_sixty_percent():
    assert dynamic_daily_limit(
        leads_contacted=25,
        reply_rate=59,
        is_new_whatsapp_account=False,
    ) == 15


def test_dynamic_daily_limit_keeps_new_accounts_capped():
    assert dynamic_daily_limit(
        leads_contacted=100,
        reply_rate=90,
        is_new_whatsapp_account=True,
    ) == 5


def test_dynamic_daily_limit_keeps_numbered_whatsapp_accounts_at_two_until_proven():
    assert dynamic_daily_limit(
        leads_contacted=4,
        reply_rate=100,
        is_new_whatsapp_account=True,
    ) == 2


def test_dynamic_daily_limit_unlocks_numbered_whatsapp_accounts_gradually():
    assert dynamic_daily_limit(
        leads_contacted=5,
        reply_rate=25,
        is_new_whatsapp_account=True,
    ) == 3
    assert dynamic_daily_limit(
        leads_contacted=10,
        reply_rate=40,
        is_new_whatsapp_account=True,
    ) == 4
    assert dynamic_daily_limit(
        leads_contacted=20,
        reply_rate=60,
        is_new_whatsapp_account=True,
    ) == 5


def test_numbered_whatsapp_accounts_are_risk_managed():
    assert is_risk_managed_whatsapp_account("warmup-14@example.com") is True
    assert is_risk_managed_whatsapp_account("warmup-1@example.com") is True
    assert is_risk_managed_whatsapp_account("setter-1@example.com") is False


@pytest.fixture
def session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def test_account_health_rows_unlocks_twenty_for_david_based_on_real_history(session: Session):
    for idx in range(3):
        lead = Lead(
            close_lead_id=f"lead_david_{idx}",
            display_name=f"Casey Lead {idx}",
            primary_phone=f"+49150000000{idx}",
            in_scope=True,
        )
        session.add(lead)
        session.flush()
        session.add(
            ThreadState(
                lead_id=lead.id or 0,
                extra_state={"wa_account_name": "Casey"},
            )
        )
        session.add(
            ConversationMessage(
                lead_id=lead.id or 0,
                direction="outbound",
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
                    direction="inbound",
                    text=f"Inbound {idx}",
                    normalized_text=f"inbound {idx}",
                    message_parts=[f"Inbound {idx}"],
                )
            )
    session.commit()

    rows = account_health_rows(session)
    david = next(row for row in rows if row["sender_email"] == "setter-1@example.com")

    assert david["leads_contacted"] == 3
    assert david["leads_replied"] == 2
    assert david["reply_rate"] == 67
    assert david["dynamic_limit"] == 20


def test_account_health_rows_keeps_new_accounts_capped_even_with_good_reply_rate(session: Session):
    for idx in range(3):
        lead = Lead(
            close_lead_id=f"lead_warmup_{idx}",
            display_name=f"Warmup Lead {idx}",
            primary_phone=f"+49151111111{idx}",
            in_scope=True,
        )
        session.add(lead)
        session.flush()
        session.add(
            ThreadState(
                lead_id=lead.id or 0,
                extra_state={"wa_account_name": "Quinn Setter"},
            )
        )
        session.add(
            ConversationMessage(
                lead_id=lead.id or 0,
                direction="OUTBOUND",
                sender_identity="warmup-2@example.com",
                text=f"Outbound {idx}",
                normalized_text=f"outbound {idx}",
                message_parts=[f"Outbound {idx}"],
            )
        )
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

    rows = account_health_rows(session)
    ben = next(row for row in rows if row["sender_email"] == "warmup-2@example.com")

    assert ben["reply_rate"] == 100
    assert ben["dynamic_limit"] == 2
    assert ben["is_new_whatsapp_account"] is True


def test_account_health_rows_exposes_total_and_30_day_metrics(session: Session):
    now = datetime.now().replace(microsecond=0)
    old_at = now - timedelta(days=45)
    recent_30d_at = now - timedelta(days=10)
    recent_7d_at = now - timedelta(days=4)

    for idx in range(3):
        lead = Lead(
            close_lead_id=f"lead_metrics_{idx}",
            display_name=f"Metrics Lead {idx}",
            primary_phone=f"+49152222222{idx}",
            in_scope=True,
        )
        session.add(lead)
        session.flush()
        session.add(ThreadState(lead_id=lead.id or 0, extra_state={"wa_account_name": "Casey"}))
        outbound_at = old_at if idx == 0 else recent_30d_at if idx == 1 else recent_7d_at
        session.add(
            ConversationMessage(
                lead_id=lead.id or 0,
                direction="OUTBOUND",
                sender_identity="setter-1@example.com",
                text=f"Outbound {idx}",
                normalized_text=f"outbound {idx}",
                message_parts=[f"Outbound {idx}"],
                created_at=outbound_at,
            )
        )
        if idx != 1:
            inbound_at = old_at if idx == 0 else recent_7d_at
            session.add(
                ConversationMessage(
                    lead_id=lead.id or 0,
                    direction="INBOUND",
                    text=f"Inbound {idx}",
                    normalized_text=f"inbound {idx}",
                    message_parts=[f"Inbound {idx}"],
                    created_at=inbound_at,
                )
            )
    session.commit()

    rows = account_health_rows(session)
    david = next(row for row in rows if row["sender_email"] == "setter-1@example.com")

    assert david["leads_contacted_total"] == 3
    assert david["leads_replied_total"] == 2
    assert david["reply_rate_total"] == 67
    assert david["leads_contacted_30d"] == 2
    assert david["leads_replied_30d"] == 1
    assert david["reply_rate_30d"] == 50
    assert david["leads_contacted_7d"] == 1
    assert david["leads_replied_7d"] == 1
    assert david["reply_rate_7d"] == 100


def test_account_bot_name_prefers_real_timelines_name_for_unknown_sender_alias():
    assert (
        account_bot_name("Casey Setter 11", fallback_email="warmup-11@example.com")
        == "Casey Setter 11"
    )
