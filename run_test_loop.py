#!/usr/bin/env python3
"""
Test-Loop: Pollt Timelines nach neuen Inbound-Nachrichten und dispatcht fällige Outbound-Nachrichten.

Startet den FastAPI-Server NICHT -- der muss separat laufen:
    uvicorn whatsapp_setter_engine.main:app --port 8787

Beenden: Ctrl+C
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime

import httpx
from dotenv import load_dotenv

load_dotenv()

API_BASE = "http://localhost:8787"
TIMELINES_API_BASE = os.getenv("TIMELINES_API_BASE", "https://app.timelines.ai/integrations/api")
TIMELINES_API_KEY = os.getenv("TIMELINES_API_KEY", "")
TEST_PHONE = "+4917645818443"
POLL_INTERVAL = 10  # seconds -- fast enough for live conversation feel

seen_uids: set[str] = set()


async def fetch_recent_messages() -> list[dict]:
    headers = {"Authorization": f"Bearer {TIMELINES_API_KEY}"}
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(f"{TIMELINES_API_BASE}/chats?phone={TEST_PHONE}", headers=headers)
        resp.raise_for_status()
        chats = resp.json().get("data", {}).get("chats", [])
        if not chats:
            return []

        chat_id = chats[0]["id"]
        resp = await client.get(f"{TIMELINES_API_BASE}/chats/{chat_id}/messages?limit=8", headers=headers)
        resp.raise_for_status()
        raw = resp.json().get("data", {}).get("messages", [])
        return [
            {
                "uid": msg["uid"],
                "text": msg.get("text") or "",
                "from_me": msg.get("from_me", False),
                "chat_id": str(chat_id),
                "sender": msg.get("sender_name", ""),
            }
            for msg in raw
            if msg.get("text")
        ]


_inbound_processing = False


async def forward_inbound(msg: dict) -> dict | None:
    global _inbound_processing
    _inbound_processing = True
    try:
        payload = {
            "message_uid": msg["uid"],
            "phone": TEST_PHONE,
            "text": msg["text"],
            "chat_id": msg["chat_id"],
            "from_me": False,
            "payload": {},
        }
        async with httpx.AsyncClient(timeout=90) as client:
            resp = await client.post(f"{API_BASE}/webhooks/timelines/incoming", json=payload)
            if resp.status_code == 200:
                return resp.json()
            print(f"  [ERROR] {resp.status_code}: {resp.text[:200]}")
            return None
    finally:
        _inbound_processing = False


async def dispatch_due() -> dict | None:
    if _inbound_processing:
        return None  # Don't dispatch while inbound is being processed
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(f"{API_BASE}/jobs/dispatch-due")
        return resp.json() if resp.status_code == 200 else None


async def main():
    print("=" * 60)
    print("  WhatsApp Setter Test Loop")
    print(f"  Polling alle {POLL_INTERVAL}s | Phone: {TEST_PHONE}")
    print(f"  Server: {API_BASE}")
    print("  Beenden: Ctrl+C")
    print("=" * 60)

    # Pre-seed: markiere existierende Nachrichten als gesehen
    try:
        existing = await fetch_recent_messages()
        for msg in existing:
            seen_uids.add(msg["uid"])
        print(f"\n  {len(existing)} bestehende Nachrichten übersprungen.\n")
    except Exception as e:
        print(f"\n  [WARN] Konnte Timelines nicht erreichen: {e}\n")

    print("Schreib jetzt auf WhatsApp! Ich warte auf neue Nachrichten...\n")

    while True:
        now = datetime.now().strftime("%H:%M:%S")
        try:
            # 1. Poll for new messages
            messages = await fetch_recent_messages()
            for msg in messages:
                if msg["uid"] in seen_uids:
                    continue
                seen_uids.add(msg["uid"])

                if msg["from_me"]:
                    print(f"[{now}] ← BOT: \"{msg['text'][:100]}\"")
                else:
                    print(f"[{now}] → INBOUND von {msg['sender']}: \"{msg['text']}\"")
                    result = await forward_inbound(msg)
                    if result:
                        status = result.get("status", "?")
                        print(f"         Server: {status}")

            # 2. Dispatch due messages
            result = await dispatch_due()
            if result:
                if result.get("sent", 0) > 0:
                    print(f"[{now}] ✓ {result['sent']} Nachricht(en) gesendet!")
                if result.get("blocked", 0) > 0:
                    print(f"[{now}] ✗ {result['blocked']} blockiert")

        except httpx.ConnectError:
            print(f"[{now}] Server nicht erreichbar -- läuft uvicorn?")
        except Exception as e:
            print(f"[{now}] Fehler: {e}")

        await asyncio.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n\nTest-Loop beendet.")
