from __future__ import annotations

from typing import Any

import httpx

from .base import JsonApiClient


class CalendlyClient(JsonApiClient):
    def __init__(self, api_base: str, api_key: str) -> None:
        super().__init__(api_base, headers={"Authorization": f"Bearer {api_key}"})

    @staticmethod
    def _raise_with_response_body(exc: httpx.HTTPStatusError, *, action: str) -> None:
        response = exc.response
        detail = ""
        try:
            payload = response.json()
            detail = str(payload)
        except ValueError:
            detail = (response.text or "").strip()
        suffix = f": {detail}" if detail else ""
        raise RuntimeError(
            f"Calendly {action} failed: HTTP {response.status_code}{suffix}"
        ) from exc

    async def list_event_type_available_times(
        self,
        event_type_uri: str,
        start_time: str,
        end_time: str,
    ) -> list[dict[str, Any]]:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            response = await client.get(
                f"{self.base_url}/event_type_available_times",
                headers={**self.headers},
                params={
                    "event_type": event_type_uri,
                    "start_time": start_time,
                    "end_time": end_time,
                },
            )
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                self._raise_with_response_body(exc, action="availability lookup")
            return response.json().get("collection", [])

    async def create_invitee(
        self,
        *,
        event_type_uri: str,
        start_time: str,
        invitee_email: str,
        invitee_name: str,
        invitee_timezone: str = "Europe/Berlin",
    ) -> dict[str, Any]:
        try:
            return await self.request(
                "POST",
                "/invitees",
                json={
                    "event_type": event_type_uri,
                    "start_time": start_time,
                    "invitee": {
                        "email": invitee_email,
                        "name": invitee_name,
                        "timezone": invitee_timezone,
                    },
                },
            )
        except httpx.HTTPStatusError as exc:
            self._raise_with_response_body(exc, action="invitee creation")
