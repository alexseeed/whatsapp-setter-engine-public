from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any, Iterator

import httpx
from pydantic import BaseModel

from .config import Settings

logger = logging.getLogger(__name__)


class DraftPersonalization(BaseModel):
    subject: str
    opening_line: str
    personal_note: str
    cta_line: str


class CloseClient:
    def __init__(self, settings: Settings) -> None:
        self.base_url = settings.close_api_base.rstrip("/")
        self.auth = (settings.close_api_key, "")
        self.timeout = 45.0

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}" if not path.startswith("http") else path
        with httpx.Client(timeout=self.timeout, auth=self.auth) as client:
            response = client.request(method, url, **kwargs)
            response.raise_for_status()
            if not response.content:
                return {}
            return response.json()

    def list_users(self) -> list[dict[str, Any]]:
        data = self._request("GET", "/user/?_limit=500")
        return data.get("data", [])

    def iter_saved_view_leads(self, saved_search_id: str, *, page_size: int) -> Iterator[dict[str, Any]]:
        cursor = None
        while True:
            body: dict[str, Any] = {
                "limit": page_size,
                "query": {
                    "type": "and",
                    "queries": [
                        {"type": "object_type", "object_type": "lead", "negate": False},
                        {
                            "type": "any_of_saved_search",
                            "saved_search_ids": [saved_search_id],
                            "negate": False,
                        },
                    ],
                },
                "sort": [
                    {
                        "direction": "asc",
                        "field": {
                            "field_name": "date_created",
                            "object_type": "lead",
                            "type": "regular_field",
                        },
                    }
                ],
                "_fields": {
                    "lead": [
                        "id",
                        "display_name",
                        "name",
                        "html_url",
                        "status_label",
                        "contacts",
                        "custom",
                        "date_created",
                        "date_updated",
                    ]
                },
            }
            if cursor:
                body["cursor"] = cursor
            try:
                data = self._request("POST", "/data/search/", json=body)
            except httpx.HTTPStatusError as exc:
                if cursor and exc.response is not None and exc.response.status_code == 400:
                    logger.warning("Stopping Close pagination after invalid cursor response.")
                    break
                raise
            for lead in data.get("data", []):
                yield lead
            cursor = str(data.get("cursor") or "").strip() or None
            if not cursor:
                break

    def list_custom_activities(self, lead_id: str, activity_type_id: str) -> list[dict[str, Any]]:
        path = (
            f"/activity/custom/?lead_id={lead_id}"
            f"&custom_activity_type_id={activity_type_id}"
            f"&_order_by=-date_created&_limit=1"
        )
        data = self._request("GET", path)
        return data.get("data", [])

    def list_meetings(self, lead_id: str) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/activity/meeting/",
            params={"lead_id": lead_id, "_limit": 20, "_order_by": "-activity_at"},
        )
        return data.get("data", [])

    def list_notes(self, lead_id: str) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/activity/note/",
            params={"lead_id": lead_id, "_limit": 100, "_order_by": "-date_created"},
        )
        return data.get("data", [])

    def list_tasks(self, lead_id: str) -> list[dict[str, Any]]:
        data = self._request(
            "GET",
            "/task/",
            params={"lead_id": lead_id, "_limit": 100, "_order_by": "-date_created"},
        )
        return data.get("data", [])

    def create_email_draft(
        self,
        *,
        lead_id: str,
        contact_id: str,
        owner_user_id: str,
        to_email: str,
        subject: str,
        body_text: str,
        body_html: str,
        sender: str,
        email_account_id: str,
    ) -> dict[str, Any]:
        payload = {
            "status": "draft",
            "direction": "outgoing",
            "lead_id": lead_id,
            "contact_id": contact_id,
            "user_id": owner_user_id,
            "to": [to_email],
            "subject": subject,
            "body_text": body_text,
            "body_html": body_html,
            "sender": sender,
            "email_account_id": email_account_id,
        }
        return self._request("POST", "/activity/email/", json=payload)

    def get_email_activity(self, activity_id: str) -> dict[str, Any]:
        return self._request("GET", f"/activity/email/{activity_id}/")

    def create_task(
        self,
        *,
        lead_id: str,
        assigned_to: str,
        text: str,
        deduplication_key: str,
    ) -> dict[str, Any]:
        payload = {
            "_type": "lead",
            "lead_id": lead_id,
            "assigned_to": assigned_to,
            "text": text,
            "date": datetime.now(UTC).isoformat(),
            "deduplication_key": deduplication_key,
        }
        return self._request("POST", "/task/", json=payload)

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self._request("GET", f"/task/{task_id}/")

    def add_note_html(self, lead_id: str, note_html: str) -> dict[str, Any]:
        return self._request("POST", "/activity/note/", json={"lead_id": lead_id, "note_html": note_html})

    def send_draft(self, activity_id: str, *, sender: str, email_account_id: str, send_in: int) -> dict[str, Any]:
        payload = {
            "status": "outbox",
            "sender": sender,
            "email_account_id": email_account_id,
            "send_in": send_in,
        }
        return self._request("PUT", f"/activity/email/{activity_id}/", json=payload)


class TimelinesClient:
    def __init__(self, settings: Settings) -> None:
        self.base_url = settings.timelines_api_base.rstrip("/")
        self.headers = {"Authorization": f"Bearer {settings.timelines_api_key}"}
        self.timeout = 20.0

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}" if not path.startswith("http") else path
        headers = {**self.headers, **kwargs.pop("headers", {})}
        with httpx.Client(timeout=self.timeout) as client:
            response = client.request(method, url, headers=headers, **kwargs)
            response.raise_for_status()
            if not response.content:
                return {}
            return response.json()

    def get_chats_by_phone(self, phone: str) -> list[dict[str, Any]]:
        if not phone:
            return []
        data = self._request("GET", "/chats", params={"phone": phone, "page": 1})
        envelope = data.get("data", {})
        return envelope.get("chats", []) if isinstance(envelope, dict) else []

    def get_chat_messages(self, chat_id: int | str | None, *, limit: int = 20) -> list[dict[str, Any]]:
        if not chat_id:
            return []
        data = self._request("GET", f"/chats/{chat_id}/messages", params={"limit": limit})
        envelope = data.get("data", data)
        if isinstance(envelope, dict):
            return envelope.get("messages", [])
        if isinstance(envelope, list):
            return envelope
        return []


class GeminiClient:
    def __init__(self, settings: Settings) -> None:
        self.api_key = settings.google_api_key
        self.model = settings.gemini_model

    def generate_personalization(self, prompt: str) -> DraftPersonalization | None:
        if not self.api_key:
            return None
        from google import genai

        client = genai.Client(api_key=self.api_key)
        response = client.models.generate_content(model=self.model, contents=prompt)
        raw = getattr(response, "text", "") or ""
        if not raw.strip():
            return None
        cleaned = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start == -1 or end == -1 or end <= start:
                return None
            payload = json.loads(cleaned[start : end + 1])
        return DraftPersonalization.model_validate(payload)
