from whatsapp_setter_engine.services.context_builder import scrub_internal_terms


def test_scrub_internal_terms_removes_crm_words():
    text = "Ich habe gesehen, dass du dich mit Smart View und Timelines Tests beschaeftigst."
    cleaned = scrub_internal_terms(text)
    assert "Smart View" not in cleaned
    assert "Timelines" not in cleaned
    assert "Thema" in cleaned

