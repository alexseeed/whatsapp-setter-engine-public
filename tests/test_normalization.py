from whatsapp_setter_engine.services.normalization import normalize_phone


def test_normalize_phone_german_mobile():
    assert normalize_phone("0176 12345678") == "+4917612345678"


def test_normalize_phone_keeps_plus():
    assert normalize_phone("+49 176 12345678") == "+4917612345678"

