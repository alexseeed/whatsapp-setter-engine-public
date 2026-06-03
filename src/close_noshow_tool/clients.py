from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import httpx

from .config import Settings

logger = logging.getLogger(__name__)


class CloseClient:
    def __init__(self, settings: Settings) -> None:
        self.base_url = settings.close_api_base.rstrip("/")
        self.auth = (settings.close_api_key, "")
        self.timeout = 45.0

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}" if not path.startswith("http") else path
        with httpx.Client(timeout=self.timeout, auth=self.auth, follow_redirects=True) as client:
            response = client.request(method, url, **kwargs)
            response.raise_for_status()
            if not response.content:
                return {}
            return response.json()

    def list_users(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/user/?_limit=500")
        return data.get("data", [])

    def list_meetings(
        self,
        *,
        user_id: str,
        skip: int,
        limit: int,
        order_by: str,
        fields: str,
        outcome_id: str | None = None,
    ) -> list[dict[str, Any]]:
        params = {
            "user_id": user_id,
            "_skip": skip,
            "_limit": limit,
            "_order_by": order_by,
            "_fields": fields,
        }
        if outcome_id:
            params["outcome_id"] = outcome_id
        data = self._request("GET", "/activity/meeting/", params=params)
        return data.get("data", [])

    def get_lead(self, lead_id: str) -> dict[str, Any]:
        return self._request("GET", f"/lead/{lead_id}/")

    def list_tasks(self, lead_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/task/",
            params={"lead_id": lead_id, "_limit": limit, "_order_by": "-date_created"},
        )
        tasks = data.get("data", [])
        if tasks:
            return tasks
        lead = self.get_lead(lead_id)
        return list(lead.get("tasks") or [])[:limit]

    def create_task(
        self,
        *,
        lead_id: str,
        text: str,
        assigned_to: str | None = None,
        deduplication_key: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "_type": "lead",
            "lead_id": lead_id,
            "text": text,
            "is_complete": False,
        }
        if assigned_to:
            payload["assigned_to"] = assigned_to
        if deduplication_key:
            payload["deduplication_key"] = deduplication_key
        return self._request("POST", "/task/", json=payload)

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self._request("GET", f"/task/{task_id}/")

    def update_task(self, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", f"/task/{task_id}/", json=payload)

    def list_notes(self, lead_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/activity/note/",
            params={"lead_id": lead_id, "_limit": limit, "_order_by": "-date_created"},
        )
        return data.get("data", [])

    def add_note_html(self, lead_id: str, note_html: str) -> dict[str, Any]:
        return self._request("POST", "/activity/note/", json={"lead_id": lead_id, "note_html": note_html})

    def update_lead_custom_field(self, lead_id: str, field_id: str, value: str) -> dict[str, Any]:
        return self._request("PUT", f"/lead/{lead_id}/", json={f"custom.{field_id}": value})

    def update_meeting_outcome(self, meeting_id: str, outcome_id: str) -> dict[str, Any]:
        return self._request("PUT", f"/activity/meeting/{meeting_id}/", json={"outcome_id": outcome_id})

    def list_sequence_subscriptions(
        self,
        *,
        lead_id: str,
        sequence_id: str,
        status: str = "active",
    ) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/sequence_subscription/",
            params={
                "lead_id": lead_id,
                "sequence_id": sequence_id,
                "status": status,
                "_limit": 20,
            },
        )
        return data.get("data", [])

    def start_sequence(
        self,
        *,
        contact_id: str,
        sequence_id: str,
        contact_email: str,
        sender_name: str,
        sender_email: str | None,
        sender_account_id: str | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "contact_id": contact_id,
            "sequence_id": sequence_id,
            "contact_email": contact_email,
            "sender_name": sender_name,
        }
        if sender_email:
            payload["sender_email"] = sender_email
        if sender_account_id:
            payload["sender_account_id"] = sender_account_id
        return self._request("POST", "/sequence_subscription/", json=payload)

    def list_recent_emails(self, lead_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/activity/email/",
            params={"lead_id": lead_id, "_limit": limit, "_order_by": "-date_created"},
        )
        return data.get("data", [])


class GoogleCalendarClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.timeout = 30.0
        self._access_token: str | None = None
        self._access_token_expiry: datetime | None = None

    def _refresh_access_token(self) -> str:
        now = datetime.now(UTC)
        if (
            self._access_token
            and self._access_token_expiry
            and now < self._access_token_expiry - timedelta(minutes=5)
        ):
            return self._access_token
        payload = {
            "client_id": self.settings.gcal_client_id,
            "client_secret": self.settings.gcal_client_secret,
            "refresh_token": self.settings.gcal_refresh_token,
            "grant_type": "refresh_token",
        }
        with httpx.Client(timeout=self.timeout) as client:
            response = client.post("https://oauth2.googleapis.com/token", data=payload)
            response.raise_for_status()
            data = response.json()
        self._access_token = str(data["access_token"])
        expires_in = int(data.get("expires_in") or 3600)
        self._access_token_expiry = now + timedelta(seconds=expires_in)
        return self._access_token

    def list_events(self, *, calendar_id: str, time_min: str, time_max: str) -> list[dict[str, Any]]:
        if not (
            self.settings.gcal_client_id
            and self.settings.gcal_client_secret
            and self.settings.gcal_refresh_token
        ):
            raise RuntimeError("Google Calendar credentials not configured")
        token = self._refresh_access_token()
        url = (
            "https://www.googleapis.com/calendar/v3/calendars/"
            f"{quote(calendar_id, safe='')}/events"
        )
        params = {
            "timeMin": time_min,
            "timeMax": time_max,
            "singleEvents": "true",
            "showDeleted": "true",
            "maxResults": "50",
        }
        headers = {"Authorization": f"Bearer {token}"}
        with httpx.Client(timeout=self.timeout) as client:
            response = client.get(url, params=params, headers=headers)
            response.raise_for_status()
            data = response.json()
        return data.get("items", [])
