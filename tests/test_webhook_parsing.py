from whatsapp_setter_engine.main import _extract_timelines_phone, _is_timelines_outbound_message


def test_outbound_timelines_phone_uses_recipient_number():
    request_body = {
        "chat": {"phone": "4915115723059"},
        "message": {
            "direction": "sent",
            "sender": {"phone": "+15550001003"},
            "recipient": {"phone": "+4915115723059"},
        },
    }

    assert _is_timelines_outbound_message(request_body["message"]) is True
    assert _extract_timelines_phone(request_body, outbound=True) == "+4915115723059"


def test_inbound_timelines_phone_uses_sender_number():
    request_body = {
        "chat": {"phone": "4915115723059"},
        "message": {
            "direction": "received",
            "sender": {"phone": "+4915115723059"},
            "recipient": {"phone": "+15550001003"},
        },
    }

    assert _is_timelines_outbound_message(request_body["message"]) is False
    assert _extract_timelines_phone(request_body, outbound=False) == "+4915115723059"
