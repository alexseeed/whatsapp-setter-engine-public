from whatsapp_setter_engine.models import MessageIntent
from whatsapp_setter_engine.schemas import MessageContext, ReviewDecision, SpecialistDraft
from whatsapp_setter_engine.services.policy import review_message_text


def test_duplicate_messages_are_rewritten():
    original = (
        "Hi Riley, kurze Frage: ist das Thema bei euch gerade intern schon sauber geloest "
        "oder schaut ihr euch da noch Optionen an?"
    )
    context = MessageContext(
        lead_id=1,
        close_lead_id="lead_1",
        lead_name="Riley Test",
        sender_email="primary@example.com",
        recent_outbound_texts=[original],
    )
    draft = SpecialistDraft(
        reply_text=original,
        intent=MessageIntent.FOLLOW_UP,
        stage="followup_value",
    )
    review = ReviewDecision(approve=True, final_text=draft.reply_text)
    result = review_message_text(context, draft, review)
    assert result.final_text != original
