from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for source_path in (ROOT / "src", Path("/app/src")):
    if source_path.exists():
        sys.path.insert(0, str(source_path))

from sqlmodel import Session, select  # noqa: E402

from whatsapp_setter_engine.db import engine, init_db  # noqa: E402
from whatsapp_setter_engine.models import (  # noqa: E402
    BrowserConversation,
    BrowserConversationMessage,
    BrowserPlatform,
    MessageDirection,
    MessageIntent,
)


def _parse_dt(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _enum_value(value: Any) -> str:
    if hasattr(value, "value"):
        return str(value.value)
    raw = str(value or "").strip()
    if "." in raw:
        raw = raw.rsplit(".", 1)[-1]
    return raw.lower()


def _message_key(message: BrowserConversationMessage) -> tuple[str, str, str, str]:
    external_id = str(message.external_message_id or "")
    created_at = (_parse_dt(message.created_at) or message.created_at)
    created_key = created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at or "")
    return (
        external_id,
        _enum_value(message.direction),
        str(message.normalized_text or ""),
        created_key,
    )


def _load_payload(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    if not isinstance(payload, dict):
        raise ValueError("Mirror payload must be a JSON object")
    return payload


def import_payload(path: Path) -> dict[str, int]:
    payload = _load_payload(path)
    conversations = payload.get("conversations") or []
    messages = payload.get("messages") or []
    local_to_remote: dict[int, int] = {}
    created_conversations = 0
    updated_conversations = 0
    created_messages = 0

    init_db()
    with Session(engine) as session:
        for item in conversations:
            thread_key = str(item.get("thread_key") or "").strip()
            platform = _enum_value(item.get("platform"))
            if not thread_key or platform not in {BrowserPlatform.LINKEDIN.value, BrowserPlatform.SKOOL.value}:
                continue
            conversation = session.exec(
                select(BrowserConversation).where(BrowserConversation.thread_key == thread_key)
            ).first()
            if conversation is None:
                conversation = BrowserConversation(
                    platform=BrowserPlatform(platform),
                    thread_key=thread_key,
                    display_name=str(item.get("display_name") or "Thread"),
                )
                session.add(conversation)
                created_conversations += 1
            else:
                updated_conversations += 1

            conversation.platform = BrowserPlatform(platform)
            conversation.display_name = str(item.get("display_name") or conversation.display_name or "Thread")
            conversation.thread_url = item.get("thread_url")
            conversation.profile_url = item.get("profile_url")
            conversation.sender_identity = item.get("sender_identity")
            conversation.autosend_enabled = bool(item.get("autosend_enabled", conversation.autosend_enabled))
            conversation.followups_enabled = bool(item.get("followups_enabled", conversation.followups_enabled))
            conversation.stopped = bool(item.get("stopped", conversation.stopped))
            conversation.handed_off = bool(item.get("handed_off", conversation.handed_off))
            conversation.booked = bool(item.get("booked", conversation.booked))
            conversation.archived = bool(item.get("archived", conversation.archived))
            conversation.can_send = bool(item.get("can_send", conversation.can_send))
            conversation.last_stage = item.get("last_stage")
            conversation.last_message_text = item.get("last_message_text")
            conversation.last_inbound_at = _parse_dt(item.get("last_inbound_at"))
            conversation.last_outbound_at = _parse_dt(item.get("last_outbound_at"))
            conversation.last_synced_at = _parse_dt(item.get("last_synced_at"))
            conversation.touchpoints_count = int(item.get("touchpoints_count") or 0)
            conversation.recent_outbound_texts = list(item.get("recent_outbound_texts") or [])
            conversation.extra_state = dict(item.get("extra_state") or {})
            conversation.created_at = _parse_dt(item.get("created_at")) or conversation.created_at
            conversation.updated_at = _parse_dt(item.get("updated_at")) or conversation.updated_at
            session.add(conversation)
            session.flush()
            if item.get("id") is not None and conversation.id is not None:
                local_to_remote[int(item["id"])] = conversation.id

        for item in messages:
            local_conversation_id = item.get("conversation_id")
            remote_conversation_id = local_to_remote.get(int(local_conversation_id or 0))
            if remote_conversation_id is None:
                continue
            direction = _enum_value(item.get("direction"))
            if direction not in {MessageDirection.INBOUND.value, MessageDirection.OUTBOUND.value}:
                continue
            existing_messages = session.exec(
                select(BrowserConversationMessage).where(
                    BrowserConversationMessage.conversation_id == remote_conversation_id
                )
            ).all()
            created_at = _parse_dt(item.get("created_at")) or datetime.now(timezone.utc)
            candidate = BrowserConversationMessage(
                conversation_id=remote_conversation_id,
                external_message_id=item.get("external_message_id"),
                direction=MessageDirection(direction),
                intent=MessageIntent(_enum_value(item.get("intent"))) if item.get("intent") else None,
                stage=item.get("stage"),
                sender_identity=item.get("sender_identity"),
                text=str(item.get("text") or ""),
                normalized_text=str(item.get("normalized_text") or ""),
                message_parts=list(item.get("message_parts") or []),
                meta=dict(item.get("meta") or {}),
                created_at=created_at,
            )
            if _message_key(candidate) in {_message_key(message) for message in existing_messages}:
                continue
            session.add(candidate)
            created_messages += 1

        session.commit()

    return {
        "created_conversations": created_conversations,
        "updated_conversations": updated_conversations,
        "created_messages": created_messages,
    }


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: import_browser_copilot_mirror.py /path/to/payload.json")
    result = import_payload(Path(sys.argv[1]))
    print(json.dumps(result, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
