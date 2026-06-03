from __future__ import annotations

import asyncio
from typing import Any

import httpx

from .base import JsonApiClient


class CloseClient(JsonApiClient):
    def __init__(self, api_base: str, api_key: str) -> None:
        super().__init__(api_base, auth=(api_key, ""))

    async def search_saved_view(self, saved_search_id: str, limit: int = 25) -> list[dict[str, Any]]:
        if limit <= 0:
            return []

        fields = {
            "lead": [
                "id",
                "display_name",
                "name",
                "status_label",
                "description",
                "contacts",
                "opportunities",
                "tasks",
                "date_updated",
                "created_by",
                "custom",
                "num_upcoming_meetings",
                "html_url",
            ]
        }
        query = {
            "type": "and",
            "queries": [
                {
                    "type": "object_type",
                    "object_type": "lead",
                    "negate": False,
                },
                {
                    "type": "any_of_saved_search",
                    "saved_search_ids": [saved_search_id],
                    "negate": False,
                },
            ],
        }

        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        # Close's search endpoint returns small cursor pages, but `results_limit`
        # defines the total search window. Keep walking cursors until the limit
        # is reached so large Smart Views can be exhausted over one long run.
        max_pages = max(1, min(limit + 5, 5000))
        pages_scanned = 0
        while len(rows) < limit and pages_scanned < max_pages:
            body: dict[str, Any] = {
                "query": query,
                "_fields": fields,
                "results_limit": limit,
            }
            if cursor:
                body["cursor"] = cursor
            data = await self._request_with_rate_limit_retry("POST", "/data/search/", json=body)
            pages_scanned += 1
            page = data.get("data", [])
            if not page:
                break
            rows.extend(page)
            cursor = data.get("cursor")
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
        return rows[:limit]

    async def _request_with_rate_limit_retry(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        delay_seconds = 2.0
        for attempt in range(8):
            try:
                return await self.request(method, path, **kwargs)
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code if exc.response is not None else None
                if status_code != 429 or attempt == 7:
                    raise
                retry_after = exc.response.headers.get("Retry-After") if exc.response is not None else None
                try:
                    delay_seconds = max(delay_seconds, float(retry_after or 0))
                except (TypeError, ValueError):
                    pass
                await asyncio.sleep(min(delay_seconds, 60.0))
                delay_seconds *= 1.8
        return {}

    async def lead_in_saved_view(self, saved_search_id: str, lead_id: str) -> bool:
        body = {
            "query": {
                "type": "and",
                "queries": [
                    {
                        "type": "object_type",
                        "object_type": "lead",
                        "negate": False,
                    },
                    {
                        "type": "any_of_saved_search",
                        "saved_search_ids": [saved_search_id],
                        "negate": False,
                    },
                    {
                        "type": "id",
                        "value": lead_id,
                        "negate": False,
                    },
                ],
            },
            "_fields": {
                "lead": ["id"],
            },
            "results_limit": 1,
            "include_counts": True,
        }
        data = await self._request_with_rate_limit_retry("POST", "/data/search/", json=body)
        count = data.get("count") or {}
        if int(count.get("total") or 0) > 0:
            return True
        return bool(data.get("data"))

    async def get_lead(self, lead_id: str) -> dict[str, Any]:
        return await self.request("GET", f"/lead/{lead_id}/")

    async def find_lead_by_phone(self, phone: str) -> list[dict[str, Any]]:
        data = await self.request(
            "GET",
            f"/lead/?_limit=10&query=phone:{phone}",
        )
        return data.get("data", [])

    async def get_recent_activities(self, lead_id: str, limit: int = 10) -> list[dict[str, Any]]:
        data = await self.request("GET", f"/activity/?lead_id={lead_id}&_limit={limit}")
        return data.get("data", [])

    async def add_note(self, lead_id: str, note: str) -> dict[str, Any]:
        return await self.request(
            "POST",
            "/activity/note/",
            json={"lead_id": lead_id, "note": note},
        )

    async def get_user(self, user_id: str) -> dict[str, Any]:
        return await self.request("GET", f"/user/{user_id}/")
