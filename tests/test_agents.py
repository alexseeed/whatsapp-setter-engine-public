import pytest

from whatsapp_setter_engine.models import MessageIntent
from whatsapp_setter_engine.schemas import MessageContext, ReviewDecision, SpecialistDraft
from whatsapp_setter_engine.services.agentic_messaging import AgenticMessagingService


def test_manager_fallback_routes_booking_from_recent_messages():
    service = AgenticMessagingService(llm_client=None)
    ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Riley Test",
        sender_email="primary@example.com",
        recent_messages=["Morgen 17 Uhr wuerde passen, hast du da was frei?"],
    )
    decision = service._fallback_manager(ctx)
    assert decision.route == "booking"
    assert decision.stage == "booking"


def test_manager_fallback_does_not_route_booking_for_busy_context_question():
    service = AgenticMessagingService(llm_client=None)
    ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Eric Haack",
        sender_email="primary@example.com",
        recent_messages=[
            "Konkretes Angebot. Plan steht und ich möchte da erstmal die nächsten Schritte gehen. "
            "Hab heute den Kalender ziemlich voll und nicht wirklich die Zeit für Big-talk. "
            "Worauf zielt das Gespräch gerade ab?"
        ],
        touchpoints_count=6,
    )

    decision = service._fallback_manager(ctx)

    assert decision.route == "follow_up"


def test_manager_normalizer_coerces_booking_to_follow_up_for_context_clarification():
    service = AgenticMessagingService(llm_client=None)
    ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Eric Haack",
        sender_email="primary@example.com",
        recent_messages=[
            "Konkretes Angebot. Plan steht und ich möchte da erstmal die nächsten Schritte gehen. "
            "Hab heute den Kalender ziemlich voll und nicht wirklich die Zeit für Big-talk. "
            "Worauf zielt das Gespräch gerade ab?"
        ],
        touchpoints_count=6,
    )

    normalized = service._normalize_manager_decision(
        ctx,
        decision=service._fallback_manager(
            MessageContext(
                lead_id=1,
                close_lead_id="lead_1",
                lead_name="Eric Haack",
                sender_email="primary@example.com",
                recent_messages=["Wann passt es dir am besten?"],
            )
        ).model_copy(update={"route": "booking"}),
    )

    assert normalized.route == "follow_up"


class _CaptureLLM:
    def __init__(self, response):
        self.response = response
        self.prompts = []

    async def generate_json(self, prompt, _schema):
        self.prompts.append(prompt)
        return self.response


@pytest.mark.asyncio
async def test_specialist_prompt_includes_operator_instruction_and_previous_draft():
    llm = _CaptureLLM(
        SpecialistDraft(
            reply_text="Neuer Text",
            intent=MessageIntent.FOLLOW_UP,
            stage="followup",
            message_parts=["Neuer Text"],
        )
    )
    service = AgenticMessagingService(llm_client=llm)
    ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Denis Buco",
        sender_email="setter-1@example.com",
        recent_messages=["Kannst du mich kurz abholen?"],
        metadata={
            "human_instruction": "Bitte ohne Training und deutlich konkreter.",
            "previous_draft_text": "Ich schick dir dazu mal ein kompaktes Training rüber.",
        },
    )

    await service.specialist(
        "follow_up",
        ctx,
        service._fallback_manager(ctx),
    )

    prompt = llm.prompts[0]
    assert "Bitte ohne Training und deutlich konkreter." in prompt
    assert "Ich schick dir dazu mal ein kompaktes Training rüber." in prompt
    assert "darfst ihn NICHT einfach fast gleich wiederholen" in prompt


@pytest.mark.asyncio
async def test_reviewer_prompt_checks_operator_instruction_against_previous_draft():
    llm = _CaptureLLM(
        ReviewDecision(
            approve=False,
            final_text="Kurz gesagt: Es geht um planbare Neukundengewinnung.",
            final_parts=["Kurz gesagt: Es geht um planbare Neukundengewinnung."],
            issues=["operator_instruction_not_applied"],
        )
    )
    service = AgenticMessagingService(llm_client=llm)
    ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Denis Buco",
        sender_email="setter-1@example.com",
        recent_messages=["Kannst du mich kurz abholen?"],
        metadata={
            "human_instruction": "Bitte ohne Training und deutlich konkreter.",
            "previous_draft_text": "Ich schick dir dazu mal ein kompaktes Training rüber.",
        },
    )
    decision = service._fallback_manager(ctx)
    draft = SpecialistDraft(
        reply_text="Ich schick dir dazu mal ein kompaktes Training rüber.",
        intent=MessageIntent.FOLLOW_UP,
        stage="followup",
        message_parts=["Ich schick dir dazu mal ein kompaktes Training rüber."],
    )

    await service.reviewer(ctx, decision, draft)

    prompt = llm.prompts[0]
    assert "Änderungswunsch vom Operator" in prompt
    assert "Vorheriger Entwurf" in prompt
    assert "dem vorherigen Entwurf zu ähnlich" in prompt


@pytest.mark.asyncio
async def test_price_inquiry_prompts_forbid_price_anchor_framing():
    llm = _CaptureLLM(
        SpecialistDraft(
            reply_text="Kommt aufs Setup an.",
            intent=MessageIntent.FOLLOW_UP,
            stage="price_inquiry",
            message_parts=["Kommt aufs Setup an."],
        )
    )
    service = AgenticMessagingService(llm_client=llm)
    ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="AD AHEAD GmbH",
        sender_email="primary@example.com",
        recent_messages=[
            "Ich denke mal eine grobe preisliche Indikation kannst du mir nicht nennen oder"
        ],
    )

    await service.specialist(
        "follow_up",
        ctx,
        service._fallback_manager(ctx),
    )

    prompt = llm.prompts[0]
    assert "PREISANFRAGE-REGEL" in prompt
    assert "KEINEN konkreten Preisrahmen" in prompt
    assert "vierstelliger Bereich" in prompt


@pytest.mark.asyncio
async def test_specialist_prompt_includes_sender_identity_context():
    llm = _CaptureLLM(
        SpecialistDraft(
            reply_text="Ich bin Casey Setter.",
            intent=MessageIntent.FOLLOW_UP,
            stage="followup",
            message_parts=["Ich bin Casey Setter."],
        )
    )
    service = AgenticMessagingService(llm_client=llm)
    ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Carola Schmitt",
        sender_email="warmup-4@example.com",
        recent_messages=["Hi, wer bist du genau?"],
        metadata={
            "sender_display_name": "Casey Setter 4",
            "sender_bot_name": "Casey Setter",
        },
    )

    await service.specialist(
        "follow_up",
        ctx,
        service._fallback_manager(ctx),
    )

    prompt = llm.prompts[0]
    assert "Du schreibst gerade vom Account 'Casey Setter 4'." in prompt
    assert "antworte konsistent mit 'Casey Setter'" in prompt


def test_fallback_specialist_uses_two_part_resource_signup_opener():
    service = AgenticMessagingService(llm_client=None)
    ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="SwissFlyForward",
        primary_email="max.mustermann@gmail.com",
        sender_email="setter-2@example.com",
        resource_nudge_context="Lead Funnel / Funnel war kürzlich Thema.",
        metadata={
            "sender_bot_name": "Jordan Setter",
            "cold_resource_signup_opener": True,
            "cold_resource_signup_label": "Lead Funnel Vorlage",
        },
    )

    draft = service._fallback_specialist(
        "opener",
        ctx,
        service._fallback_manager(ctx),
    )

    assert len(draft.message_parts) == 2
    assert draft.message_parts[0].startswith("Hey Max,")
    assert "Jordan hier von Example Agency" in draft.message_parts[0]
    assert "Lead Funnel Vorlage" in draft.message_parts[0]
    assert "10-15 Min Zeit zu telefonieren" in draft.message_parts[1]


def test_fallback_specialist_uses_hey_mein_lieber_when_email_has_no_name():
    service = AgenticMessagingService(llm_client=None)
    ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="SwissFlyForward",
        primary_email="info@swissflyforward.de",
        sender_email="setter-2@example.com",
        resource_nudge_context="Lead Funnel / Funnel war kürzlich Thema.",
        metadata={
            "sender_bot_name": "Jordan Setter",
            "cold_resource_signup_opener": True,
            "cold_resource_signup_label": "Lead Funnel Vorlage",
        },
    )

    draft = service._fallback_specialist(
        "opener",
        ctx,
        service._fallback_manager(ctx),
    )

    assert draft.message_parts[0].startswith("Hey mein Lieber,")
    assert "info@" not in draft.message_parts[0].lower()
def test_fallback_specialist_with_resource_context_does_not_promise_training_send():
    service = AgenticMessagingService(llm_client=None)
    opener_ctx = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Denis Buco",
        sender_email="setter-1@example.com",
        resource_nudge_context="Lead Funnel / Funnel war kürzlich Thema.",
        touchpoints_count=0,
    )
    followup_ctx = opener_ctx.model_copy(update={"touchpoints_count": 2})

    opener = service._fallback_specialist("opener", opener_ctx, service._fallback_manager(opener_ctx))
    follow_up = service._fallback_specialist("follow_up", followup_ctx, service._fallback_manager(followup_ctx))

    assert "training" not in opener.reply_text.lower()
    assert "training" not in follow_up.reply_text.lower()
