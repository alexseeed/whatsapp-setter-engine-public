from whatsapp_setter_engine.models import Lead, ThreadState
from whatsapp_setter_engine.services.context_builder import (
    build_message_context,
    clean_person_name,
    close_story_context,
    detect_cold_resource_signup_opener,
    external_display_name,
)


def test_clean_person_name_removes_test_noise():
    assert clean_person_name("ZZZ WA Setter Test Lead") == ""
    assert clean_person_name("Riley Test") == "Riley"


def test_external_display_name_prefers_contact_name():
    snapshot = {
        "contacts": [
            {
                "display_name": "Riley Test",
            }
        ]
    }
    assert external_display_name(snapshot, "ZZZ WA Setter Test Lead") == "Riley"


def test_close_story_context_detects_budget_and_funnel_signal():
    activities = [
        {"_type": "Call", "note": "hatte damals kein budget"},
        {"_type": "Note", "note": "hat sich in der lead funnel vorlage eingetragen bei uns"},
    ]
    result = close_story_context(activities)
    assert result is not None
    assert "budget" in result.lower()
    assert "funnel" in result.lower()


def test_close_story_context_ignores_two_legacy_mass_emails():
    activities = [
        {
            "_type": "Email",
            "direction": "outgoing",
            "body_text": (
                "Hey, ich wollte dir kurz schreiben, weil wir am 9.11.2024 unseren Agency Day Workshop "
                "in Frankfurt machen. Soll ich dir den Link dazu kurz schicken?"
            ),
        },
        {
            "_type": "Email",
            "direction": "outgoing",
            "subject": "Termin",
            "body_text": (
                "Hallo Aleks, ich schreibe dir, weil wir im Team-Meeting heute kurz ueber deinen Case "
                "gesprochen haben. Passt dir Freitag um 11 Uhr dafuer?"
            ),
        },
        {
            "_type": "Email",
            "direction": "outgoing",
            "subject": "Termin",
            "body_text": (
                "Hallo mein Lieber, ich schreibe dir, weil wir im letzten Team-Meeting kurz ueber deinen "
                "Case gesprochen haben und dir gerne einen kostenfreien Coaching-Call anbieten wollen. "
                "Kein Setting oder Pitch auf unsere Zusammenarbeit, sondern dass wir dir einen klaren "
                "Action-Plan inkl. ein paar umsetzbaren Quick-Wins fuer deine aktuellen Herausforderungen "
                "mitgeben. Kann mir auch vorstellen, dass z.B. die Mini-Reel-Ads oder das Inbound Selling "
                "System bei dir ein grosser Hebel waere. Passt dir naechsten Montag um 11 Uhr dafuer?"
            ),
        },
    ]

    assert close_story_context(activities) is None


def test_build_message_context_merges_external_whatsapp_history():
    lead = Lead(close_lead_id="lead_1", display_name="ZZZ WA Setter Test Lead")
    thread = ThreadState(lead_id=1, touchpoints_count=0, recent_outbound_texts=[])
    snapshot = {
        "id": "lead_1",
        "display_name": "ZZZ WA Setter Test Lead",
        "contacts": [{"display_name": "Riley Test", "emails": [], "phones": []}],
        "description": "WA Setter Testlead fuer Smart View",
        "status_label": "Qualifizierung",
    }
    activities = [
        {"_type": "WhatsAppMessage", "direction": "outgoing", "text": "Hallo Riley, erste Nachricht", "activity_at": "2026-03-23T13:00:56+00:00"},
        {"_type": "WhatsAppMessage", "direction": "incoming", "text": "Keine Zeit aktuell", "activity_at": "2026-03-23T17:32:48+00:00"},
        {"_type": "Note", "note": "hat sich in der lead funnel vorlage eingetragen bei uns"},
    ]
    context = build_message_context(
        lead=lead,
        thread_state=thread,
        close_snapshot=snapshot,
        close_activities=activities,
        recent_messages=[],
        sender_email="primary@example.com",
    )
    assert context.lead_name == "Riley"
    assert context.touchpoints_count == 1
    assert any("Keine Zeit aktuell" in message for message in context.recent_messages)
    assert context.resource_nudge_context is not None


def test_build_message_context_marks_cold_resource_signup_opener():
    lead = Lead(close_lead_id="lead_2", display_name="SwissFlyForward")
    thread = ThreadState(lead_id=2, touchpoints_count=0, recent_outbound_texts=[])
    snapshot = {
        "id": "lead_2",
        "display_name": "SwissFlyForward",
        "contacts": [{"display_name": "SwissFlyForward", "emails": [], "phones": []}],
        "status_label": "Neu",
    }
    activities = [
        {"_type": "Note", "note": "Kontakt erstellt und fuer Lead Funnel Vorlage eingetragen"},
        {"_type": "Note", "note": "SMS rausgeschickt, bisher keine Rueckmeldung"},
        {"_type": "Call", "note": "Anrufversuch, nicht erreicht"},
    ]

    context = build_message_context(
        lead=lead,
        thread_state=thread,
        close_snapshot=snapshot,
        close_activities=activities,
        recent_messages=[],
        sender_email="setter-2@example.com",
    )

    assert context.metadata["cold_resource_signup_opener"] is True
    assert context.metadata["cold_resource_signup_label"] == "Lead Funnel Vorlage"


def test_detect_cold_resource_signup_opener_for_template_only_outreach():
    activities = [
        {"_type": "Note", "note": "Kontakt erstellt und fuer Lead Funnel Vorlage eingetragen"},
        {"_type": "Note", "note": "SMS rausgeschickt, bisher keine Rueckmeldung"},
        {"_type": "Call", "note": "Anrufversuch, nicht erreicht"},
    ]

    detected, label = detect_cold_resource_signup_opener(
        activities,
        resource_nudge="Lead Funnel / Funnel war kürzlich Thema.",
    )

    assert detected is True
    assert label == "Lead Funnel Vorlage"


def test_detect_cold_resource_signup_opener_turns_off_when_real_context_exists():
    activities = [
        {"_type": "Note", "note": "Kontakt erstellt und fuer Lead Funnel Vorlage eingetragen"},
        {"_type": "Call", "note": "Mit dem Lead gesprochen, Termin fuer naechste Woche angefragt"},
    ]

    detected, label = detect_cold_resource_signup_opener(
        activities,
        resource_nudge="Lead Funnel / Funnel war kürzlich Thema.",
    )

    assert detected is False
    assert label is None
