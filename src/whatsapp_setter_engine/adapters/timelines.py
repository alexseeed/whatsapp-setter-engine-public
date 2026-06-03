from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

import httpx

from .base import JsonApiClient


class TimelinesClient(JsonApiClient):
    def __init__(self, api_base: str, api_key: str) -> None:
        super().__init__(api_base, headers={"Authorization": f"Bearer {api_key}"})

    async def send_message(
        self,
        *,
        phone: str,
        text: str,
        owner_email: str,
        chat_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            account_status = await self.resolve_whatsapp_account_status(owner_email)
        except Exception:
            account_status = None
        if account_status and account_status != "active":
            raise RuntimeError(
                f"Timelines sender account {owner_email} is {account_status}; blocking send"
            )

        # Strategy: Use EXISTING chat if one exists (any account), otherwise create with preferred account
        chats = await self.list_chats_by_phone(phone)
        failure_reasons: list[str] = []

        attempted_chat_ids: set[str] = set()

        # 1. If we have a specific chat_id that exists, use it first
        if chat_id:
            existing = next((c for c in chats if str(c.get("id")) == str(chat_id)), None)
            if existing:
                attempted_chat_ids.add(str(chat_id))
                result, failure_reason = await self._try_send_to_chat(str(chat_id), text=text)
                if result is not None:
                    return result
                if failure_reason:
                    failure_reasons.append(failure_reason)

        # 2. If there's any existing chat, use the most recent accessible one
        for chat in chats:
            candidate_id = str(chat.get("id") or "").strip()
            if not candidate_id or candidate_id in attempted_chat_ids:
                continue
            attempted_chat_ids.add(candidate_id)
            print(f"TIMELINES SEND: Trying existing chat {candidate_id} (account {chat.get('whatsapp_account_id')})", flush=True)
            result, failure_reason = await self._try_send_to_chat(candidate_id, text=text)
            if result is not None:
                return result
            if failure_reason:
                failure_reasons.append(failure_reason)

        # 3. Existing chat route failed or none existed -- create/send fresh with preferred account
        self.__class__._chats_cache.pop(phone, None)
        account_phone = await self.resolve_whatsapp_account_phone(owner_email)
        print(
            f"TIMELINES SEND: Falling back to /messages with whatsapp_account_phone={account_phone}. Phone={phone}",
            flush=True,
        )
        payload = {"phone": phone, "text": text}
        if account_phone:
            payload["whatsapp_account_phone"] = account_phone
        try:
            return await self.request("POST", "/messages", json=payload)
        except httpx.HTTPStatusError as exc:
            failure_reasons.append(self._format_http_error(exc, context="/messages"))
            detail = " | ".join(failure_reasons)
            print(
                f"TIMELINES SEND FAILED: phone={phone} owner={owner_email} details={detail}",
                flush=True,
            )
            raise RuntimeError(f"Timelines rejected send for {phone}: {detail}") from exc

    async def _try_send_to_chat(self, chat_id: str, *, text: str) -> tuple[dict[str, Any] | None, str | None]:
        try:
            return await self.request("POST", f"/chats/{chat_id}/messages", json={"text": text}), None
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code not in {403, 404}:
                raise
            detail = self._format_http_error(exc, context=f"/chats/{chat_id}/messages")
            print(f"TIMELINES SEND FALLBACK: {detail}", flush=True)
            return None, detail

    @staticmethod
    def _format_http_error(exc: httpx.HTTPStatusError, *, context: str) -> str:
        response = exc.response
        status_code = response.status_code if response is not None else "unknown"
        body = ""
        if response is not None:
            try:
                payload = response.json()
            except Exception:
                payload = None
            if payload is not None:
                try:
                    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                except Exception:
                    body = str(payload)
            else:
                body = (response.text or "").strip()
        compact_body = " ".join(body.split())
        if len(compact_body) > 280:
            compact_body = compact_body[:277] + "..."
        if compact_body:
            return f"{context} -> HTTP {status_code}: {compact_body}"
        return f"{context} -> HTTP {status_code}"

    async def list_recent_messages(self, chat_id: str, limit: int = 10) -> list[dict[str, Any]]:
        data = await self.request("GET", f"/chats/{chat_id}/messages?limit={limit}")
        return data.get("data", [])

    async def send_message_to_jid(
        self,
        *,
        jid: str,
        text: str,
        owner_email: str,
    ) -> dict[str, Any]:
        account_phone = await self.resolve_whatsapp_account_phone(owner_email)
        payload = {"jid": jid, "text": text}
        if account_phone:
            payload["whatsapp_account_phone"] = account_phone
        return await self.request("POST", "/messages/to_jid", json=payload)

    async def send_message_to_chat_name(
        self,
        *,
        chat_name: str,
        text: str,
        owner_email: str,
    ) -> dict[str, Any]:
        account_phone = await self.resolve_whatsapp_account_phone(owner_email)
        payload = {"chat_name": chat_name, "text": text}
        if account_phone:
            payload["whatsapp_account_phone"] = account_phone
        return await self.request("POST", "/messages/to_chat_name", json=payload)

    _chats_cache: dict[str, tuple[float, list]] = {}

    async def list_chats_by_phone(self, phone: str) -> list[dict[str, Any]]:
        import time
        cached = self._chats_cache.get(phone)
        if cached and (time.time() - cached[0]) < 60:  # 1 min cache
            return cached[1]
        data = await self.request("GET", f"/chats?phone={phone}")
        result = data.get("data", {}).get("chats", [])
        self.__class__._chats_cache[phone] = (time.time(), result)
        return result

    _teammates_cache: list[dict[str, Any]] = []
    _teammates_cache_ts: float = 0

    async def workspace_teammates(self) -> list[dict[str, Any]]:
        import time
        if self._teammates_cache and (time.time() - self._teammates_cache_ts) < 300:  # 5 min cache
            return self._teammates_cache
        data = await self.request("GET", "/workspace/teammates")
        self.__class__._teammates_cache = data.get("data", {}).get("teammates", [])
        self.__class__._teammates_cache_ts = time.time()
        return self._teammates_cache

    async def resolve_whatsapp_account_id(self, owner_email: str) -> str | None:
        account = await self.resolve_whatsapp_account(owner_email, active_only=True)
        if account:
            account_id = str(account.get("id") or "").strip()
            if account_id:
                return account_id
        return None

    async def resolve_whatsapp_account_phone(self, owner_email: str) -> str | None:
        """Resolve an owner email to a WhatsApp phone number (international format)."""
        account = await self.resolve_whatsapp_account(owner_email, active_only=True)
        if account:
            phone = str(account.get("phone") or "").strip()
            if phone:
                return phone
        return None

    async def resolve_whatsapp_account_status(self, owner_email: str) -> str | None:
        account = await self.resolve_whatsapp_account(owner_email, active_only=False)
        if not account:
            return None
        return str(account.get("status") or "").strip().lower() or "unknown"

    async def resolve_whatsapp_account(
        self,
        owner_email: str,
        *,
        active_only: bool,
    ) -> dict[str, Any] | None:
        teammates = await self.workspace_teammates()
        owner_email_lower = str(owner_email or "").strip().lower()
        for teammate in teammates:
            if str(teammate.get("email") or "").strip().lower() != owner_email_lower:
                continue
            for account in teammate.get("whatsapp_accounts") or []:
                status = str(account.get("status") or "").strip().lower()
                if active_only and status != "active":
                    continue
                return account
        return None

    async def workspace_quotas(self) -> dict[str, Any]:
        return await self.request("GET", "/workspace/quotas")


class TimelinesPartnerClient(JsonApiClient):
    def __init__(
        self,
        api_base: str,
        *,
        partner_id: str,
        jwt_secret: str,
    ) -> None:
        self.partner_id = partner_id.strip()
        self.jwt_secret = jwt_secret.strip()
        super().__init__(api_base.rstrip("/"), headers={"X-TL-Partner-Id": self.partner_id})

    @property
    def configured(self) -> bool:
        return bool(self.partner_id and self.jwt_secret)

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        if not self.configured:
            raise RuntimeError("Timelines Partner API is not configured")
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Authorization"] = f"Bearer {self._jwt_token()}"
        return await super().request(method, path, headers=headers, **kwargs)

    async def get_workspace(self, workspace_id: str) -> dict[str, Any]:
        return await self.request("GET", f"/workspaces/{workspace_id}")

    async def generate_user_qr(
        self,
        *,
        workspace_id: str,
        user_id: int,
        expires_in_hours: int = 24,
    ) -> dict[str, Any]:
        expires = max(1, min(168, int(expires_in_hours or 24)))
        return await self.request(
            "POST",
            f"/workspaces/{workspace_id}/users/{user_id}/qr",
            json={"expires_in_hours": expires},
        )

    def _jwt_token(self) -> str:
        now = int(time.time())
        header = {"alg": "HS256", "typ": "JWT"}
        payload = {"partner_id": self.partner_id, "nbf": now - 10, "exp": now + 300}
        signing_input = ".".join(
            [
                self._b64url(json.dumps(header, separators=(",", ":")).encode()),
                self._b64url(json.dumps(payload, separators=(",", ":")).encode()),
            ]
        )
        signature = hmac.new(
            self.jwt_secret.encode(),
            signing_input.encode(),
            hashlib.sha256,
        ).digest()
        return f"{signing_input}.{self._b64url(signature)}"

    @staticmethod
    def _b64url(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def embedded_qr_link(qr_link: str) -> str:
    parts = urlsplit(qr_link)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["display_mode"] = "embedding"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
