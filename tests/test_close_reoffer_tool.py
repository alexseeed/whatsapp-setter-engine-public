from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx

from close_reoffer_tool.clients import CloseClient
from close_reoffer_tool.config import Settings
from close_reoffer_tool.service import (
    build_personal_line,
    build_opening_line,
    clean_name,
    compact_phrase,
    contains_exact_day_count,
    describe_time_gap,
    extract_first_name,
    finalize_sentence,
    has_active_chat,
    latest_chat_activity,
    looks_like_offer_line,
    normalize_phone,
    strip_leading_greeting,
)


def test_extract_first_name_strips_brackets():
    assert extract_first_name("Riley (ACME GmbH)") == "Riley"


def test_normalize_phone_handles_german_format():
    assert normalize_phone("0151 6269 6328") == "+015162696328"


def test_latest_chat_activity_prefers_newest_message():
    older = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    newer = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    result = latest_chat_activity(
        [{"updated_at": older}],
        [{"timestamp": newer}],
    )
    assert result is not None
    assert result.isoformat() == newer


def test_has_active_chat_respects_threshold():
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    assert has_active_chat([], [{"timestamp": old}], max_days=21) is False


def test_build_personal_line_prefers_goal():
    line = build_personal_line(
        challenge="zu wenig Bewerbungen",
        goal="mehr qualifizierte Bewerbungen bekommen",
        note="",
        objection="",
    )
    assert line == "Ich habe mir aus dem Gespräch noch notiert: mehr qualifizierte Bewerbungen bekommen."


def test_compact_phrase_cuts_long_text():
    text = compact_phrase("Das ist ein sehr langer Satz, der deutlich zu lang fuer die Personalisierung ist.")
    assert len(text) <= 90


def test_clean_name_collapses_whitespace():
    assert clean_name("  Casey   Setter ") == "Casey Setter"


def test_describe_time_gap_uses_months_and_years():
    assert describe_time_gap(216) == "rund 7 Monate her"
    assert describe_time_gap(700) == "rund 2 Jahre her"


def test_build_opening_line_avoids_exact_days():
    assert build_opening_line(325) == "unser Gespräch ist inzwischen rund 11 Monate her."


def test_strip_leading_greeting_removes_duplicate_hello():
    assert strip_leading_greeting("Hallo Marco, ich melde mich bei dir.") == "ich melde mich bei dir."


def test_contains_exact_day_count_detects_day_phrases():
    assert contains_exact_day_count("Unser Gespräch ist 216 Tage her.") is True


def test_looks_like_offer_line_detects_special_offer_copy():
    assert looks_like_offer_line("Alex ist noch einmal auf mich zugekommen wegen eines Sonderangebots.") is True


def test_finalize_sentence_adds_period():
    assert finalize_sentence("Wenn das Thema noch aktuell ist") == "Wenn das Thema noch aktuell ist."


def test_iter_saved_view_leads_stops_on_invalid_cursor():
    class StubCloseClient(CloseClient):
        def __init__(self) -> None:
            pass

        def _request(self, method: str, path: str, **kwargs: object) -> object:
            cursor = (kwargs.get("json") or {}).get("cursor")
            if cursor:
                request = httpx.Request(method, "https://example.com/data/search/")
                response = httpx.Response(400, request=request)
                raise httpx.HTTPStatusError("bad request", request=request, response=response)
            return {"data": [{"id": "lead_1"}], "cursor": "next-page"}

    client = StubCloseClient()
    leads = list(client.iter_saved_view_leads("save_123", page_size=100))
    assert leads == [{"id": "lead_1"}]


def test_task_owner_defaults_to_david_hock():
    settings = Settings(_env_file=None)
    assert settings.close_reoffer_task_owner_email == "setter-1@example.com"
