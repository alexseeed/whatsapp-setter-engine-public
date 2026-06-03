import pytest
import httpx

from whatsapp_setter_engine.adapters.close import CloseClient


class _PagedCloseClient(CloseClient):
    def __init__(self):
        self.requests = []

    async def request(self, method, path, **kwargs):
        self.requests.append(kwargs["json"])
        cursor = kwargs["json"].get("cursor")
        if not cursor:
            return {
                "data": [{"id": f"lead_{idx}"} for idx in range(10)],
                "cursor": "cursor_page_2",
            }
        if cursor == "cursor_page_2":
            return {
                "data": [{"id": f"lead_{idx}"} for idx in range(10, 20)],
                "cursor": "cursor_page_3",
            }
        return {
            "data": [{"id": f"lead_{idx}"} for idx in range(20, 25)],
        }


@pytest.mark.asyncio
async def test_search_saved_view_follows_close_search_cursor():
    client = _PagedCloseClient()

    rows = await client.search_saved_view("save_test", limit=25)

    assert [row["id"] for row in rows] == [f"lead_{idx}" for idx in range(25)]
    assert [request.get("cursor") for request in client.requests] == [
        None,
        "cursor_page_2",
        "cursor_page_3",
    ]


@pytest.mark.asyncio
async def test_search_saved_view_keeps_full_requested_limit_while_scanning_deep():
    client = _PagedCloseClient()

    await client.search_saved_view("save_test", limit=250)

    assert [request["results_limit"] for request in client.requests] == [250, 250, 250]


class _RateLimitedSavedViewClient(CloseClient):
    def __init__(self):
        self.calls = 0

    async def request(self, method, path, **kwargs):
        self.calls += 1
        if self.calls == 1:
            request = httpx.Request(method, f"https://api.close.test{path}")
            response = httpx.Response(429, request=request, headers={"Retry-After": "0"})
            raise httpx.HTTPStatusError("rate limited", request=request, response=response)
        return {"count": {"total": 1}, "data": [{"id": "lead_retry"}]}


@pytest.mark.asyncio
async def test_lead_in_saved_view_retries_close_rate_limits():
    client = _RateLimitedSavedViewClient()

    result = await client.lead_in_saved_view("save_excluded", "lead_retry")

    assert result is True
    assert client.calls == 2
