from datetime import datetime
from zoneinfo import ZoneInfo

from whatsapp_setter_engine.config import Settings
from whatsapp_setter_engine.schemas import MessageContext, ReviewDecision, SpecialistDraft
from whatsapp_setter_engine.models import MessageIntent
from whatsapp_setter_engine.services.policy import (
    _clamp_due_at_to_business_hours,
    has_explicit_booking_signal,
    is_price_inquiry,
    price_fallback,
    review_message_text,
)


def _business_hour_settings() -> Settings:
    return Settings(
        app_env="development",
        timezone="Europe/Berlin",
        outbound_business_hours_start=8,
        outbound_business_hours_end=18,
    )


def test_delay_clamps_before_business_hours_to_start():
    due_at = datetime(2026, 5, 13, 6, 35, tzinfo=ZoneInfo("Europe/Berlin"))

    result = _clamp_due_at_to_business_hours(due_at, _business_hour_settings())

    assert result == datetime(2026, 5, 13, 8, 0, tzinfo=ZoneInfo("Europe/Berlin"))


def test_delay_rolls_after_business_hours_to_next_start():
    due_at = datetime(2026, 5, 13, 18, 5, tzinfo=ZoneInfo("Europe/Berlin"))

    result = _clamp_due_at_to_business_hours(due_at, _business_hour_settings())

    assert result == datetime(2026, 5, 14, 8, 0, tzinfo=ZoneInfo("Europe/Berlin"))


def test_delay_keeps_due_at_inside_business_hours():
    due_at = datetime(2026, 5, 13, 9, 15, tzinfo=ZoneInfo("Europe/Berlin"))

    result = _clamp_due_at_to_business_hours(due_at, _business_hour_settings())

    assert result == due_at


def test_review_blocks_crm_leak():
    context = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Riley Test",
        sender_email="primary@example.com",
        recent_outbound_texts=[],
    )
    draft = SpecialistDraft(
        reply_text="Hallo Riley, ich habe gesehen, dass du dich mit Smart View beschaeftigst.",
        intent=MessageIntent.FOLLOW_UP,
        stage="followup_value",
    )
    review = ReviewDecision(
        approve=True,
        final_text=draft.reply_text,
        final_parts=[],
        issues=[],
    )
    result = review_message_text(context, draft, review)
    assert "Smart View" not in result.final_text
    assert "Thema" in result.final_text or "Training" in result.final_text


def test_review_blocks_awkward_copy_and_uses_resource_fallback():
    context = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Riley",
        sender_email="primary@example.com",
        recent_outbound_texts=[],
        resource_nudge_context="Lead Funnel / Funnel war kürzlich Thema.",
    )
    draft = SpecialistDraft(
        reply_text="Hi Riley, kurze Nachricht von mir auf Empfehlung von Avery. Die WhatsApp Status Strategie könnte für dich relevant sein.",
        intent=MessageIntent.FOLLOW_UP,
        stage="followup_value",
    )
    review = ReviewDecision(
        approve=True,
        final_text=draft.reply_text,
        final_parts=[],
        issues=[],
    )
    result = review_message_text(context, draft, review)
    assert "Empfehlung" not in result.final_text
    assert "Status Strategie" not in result.final_text
    assert "schick" not in result.final_text.lower()
    assert "training" not in result.final_text.lower()
    assert "thema" in result.final_text.lower() or "aktuell" in result.final_text.lower()


def test_review_blocks_invented_conversation_and_leitfaden_copy():
    context = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Riley",
        sender_email="primary@example.com",
        recent_outbound_texts=[],
        resource_nudge_context="Lead Funnel / Funnel war kürzlich Thema.",
    )
    draft = SpecialistDraft(
        reply_text="Hallo Riley, wir hatten neulich über Funnel gesprochen. Ich dachte, unser WhatsApp-Status-Leitfaden könnte dich interessieren.",
        intent=MessageIntent.OPENER,
        stage="seed",
    )
    review = ReviewDecision(approve=True, final_text=draft.reply_text)
    result = review_message_text(context, draft, review)
    assert "wir hatten neulich" not in result.final_text.lower()
    assert "Leitfaden" not in result.final_text
    assert "training" not in result.final_text.lower()
    assert "aktuell" in result.final_text.lower() or "thema" in result.final_text.lower()


def test_review_blocks_false_booking_claim_without_switching_to_booking_link():
    context = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Fabian",
        sender_email="primary@example.com",
        recent_outbound_texts=[],
        touchpoints_count=0,
        booked=False,
    )
    draft = SpecialistDraft(
        reply_text="Top, die Einladung ist raus!",
        intent=MessageIntent.OPENER,
        stage="seed",
    )
    review = ReviewDecision(approve=True, final_text=draft.reply_text)

    result = review_message_text(context, draft, review)

    assert "einladung" not in result.final_text.lower()
    assert "buchungslink" not in result.final_text.lower()
    assert "termin" not in result.final_text.lower()


def test_review_blocks_early_call_pitch_when_lead_asks_for_context_first():
    context = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Eric",
        sender_email="primary@example.com",
        recent_outbound_texts=[
            "Ich hatte da ein paar Gedanken, wie ihr das sauber planbarer aufsetzen könnt."
        ],
        recent_messages=[
            "Konkretes Angebot. Plan steht und ich möchte da erstmal die nächsten Schritte gehen. "
            "Hab heute den Kalender ziemlich voll und nicht wirklich die Zeit für Big-talk. "
            "Worauf zielt das Gespräch gerade ab?"
        ],
        touchpoints_count=6,
    )
    draft = SpecialistDraft(
        reply_text="Dann lass uns nächste Woche mal 15 Minuten sprechen. Hier kannst du dir direkt einen Termin aussuchen: https://calendly.com/test",
        intent=MessageIntent.FOLLOW_UP,
        stage="followup_value",
    )
    review = ReviewDecision(approve=True, final_text=draft.reply_text)

    result = review_message_text(context, draft, review)

    assert "15 minuten" not in result.final_text.lower()
    assert "calendly" not in result.final_text.lower()
    assert "big talk" in result.final_text.lower() or "planbare neukundengewinnung" in result.final_text.lower()


def test_booking_signal_requires_explicit_scheduling_intent():
    assert has_explicit_booking_signal("Wann passt es dir für ein kurzes Gespräch?") is True
    assert has_explicit_booking_signal(
        "Hab heute den Kalender ziemlich voll und nicht wirklich die Zeit für Big-talk. Worauf zielt das Gespräch gerade ab?"
    ) is False


def test_review_uses_clarification_fallback_for_context_recall_question_even_with_resource_nudge():
    context = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Denis",
        sender_email="setter-1@example.com",
        recent_outbound_texts=[],
        recent_messages=[
            "Hey Casey, sorry ich weiß gerade leider nicht mehr, um was es genau ging - "
            "kann leider auch keine E-Mail unter deinem Namen finden. Könntest du mich kurz abholen? LG!"
        ],
        resource_nudge_context="Lead Funnel / Funnel war kürzlich Thema.",
    )
    draft = SpecialistDraft(
        reply_text="Ich schick dir dazu mal ein kompaktes Training rüber -- da siehst du den Prozess einmal komplett.",
        intent=MessageIntent.FOLLOW_UP,
        stage="followup_value",
    )
    review = ReviewDecision(approve=True, final_text=draft.reply_text)

    result = review_message_text(context, draft, review)

    assert "training" not in result.final_text.lower()
    assert "big talk" not in result.final_text.lower()
    assert "planbare neukundengewinnung" in result.final_text.lower() or "zur einordnung" in result.final_text.lower()


def test_review_blocks_price_anchor_for_price_inquiry_and_keeps_roi_framing():
    context = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="AD AHEAD GmbH",
        sender_email="primary@example.com",
        recent_outbound_texts=[],
        recent_messages=[
            "wird sicher thema, die frage ist ob wir da support brauchen. Ich denke mal eine grobe preisliche Indikation kannst du mir nicht nennen oder"
        ],
    )
    draft = SpecialistDraft(
        reply_text=(
            "Preislich liegt das Mentoring meist im mittleren vierstelligen Bereich. "
            "Das Ziel ist dabei immer, dass die Investition durch die neuen Anfragen in maximal 3 Monaten wieder drin ist."
        ),
        intent=MessageIntent.FOLLOW_UP,
        stage="price_inquiry",
    )
    review = ReviewDecision(approve=True, final_text=draft.reply_text)

    result = review_message_text(context, draft, review)

    assert "vierstellig" not in result.final_text.lower()
    assert "3 monaten" in result.final_text.lower()
    assert "neukunde wert" in result.final_text.lower()


def test_is_price_inquiry_requires_actual_price_question():
    explicit = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Markus",
        sender_email="primary@example.com",
        recent_messages=["Kannst du mir eine grobe preisliche Indikation nennen?"],
    )
    reported_costs = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Markus",
        sender_email="primary@example.com",
        recent_messages=[
            "Ich hatte etwa monatliche Kosten von 1500€. Dabei kamen etwa 80 Kunden. Diese waren aber nicht richtig vorqualifiziert."
        ],
    )

    assert is_price_inquiry(explicit) is True
    assert is_price_inquiry(reported_costs) is False


def test_price_fallback_is_diversified_when_same_question_was_just_sent():
    repeated = price_fallback(
        MessageContext(
            lead_id=1,
            close_lead_id="lead_1",
            lead_name="Markus",
            sender_email="primary@example.com",
        )
    )
    context = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Markus",
        sender_email="primary@example.com",
        recent_outbound_texts=[repeated],
        recent_messages=[
            "Ich hatte etwa monatliche Kosten von 1500€. Dabei kamen etwa 80 Kunden. Diese waren aber nicht richtig vorqualifiziert."
        ],
    )
    draft = SpecialistDraft(
        reply_text="Preislich liegt das meist im mittleren vierstelligen Bereich.",
        intent=MessageIntent.FOLLOW_UP,
        stage="price_inquiry",
    )
    review = ReviewDecision(approve=True, final_text=draft.reply_text)

    result = review_message_text(context, draft, review)

    assert result.final_text != repeated
    assert "neukunde wert" not in result.final_text.lower()
