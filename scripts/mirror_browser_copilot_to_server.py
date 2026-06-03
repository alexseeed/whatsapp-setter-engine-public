from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = ROOT / "output" / "browser_copilot.db"
DEFAULT_PAYLOAD_PATH = ROOT / "output" / "browser_copilot_mirror.json"
sys.path.insert(0, str(ROOT / "src"))

os.environ.setdefault("DATABASE_URL", f"sqlite:////{DEFAULT_DB_PATH}")

from sqlmodel import Session, select  # noqa: E402

from whatsapp_setter_engine.db import engine  # noqa: E402
from whatsapp_setter_engine.models import BrowserConversation, BrowserConversationMessage  # noqa: E402


def _json_value(value: Any) -> Any:
    if hasattr(value, "value"):
        return value.value
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat() if value.tzinfo else value.isoformat()
    return value


def _conversation_payload(conversation: BrowserConversation) -> dict[str, Any]:
    fields = [
        "id",
        "platform",
        "thread_key",
        "display_name",
        "thread_url",
        "profile_url",
        "sender_identity",
        "autosend_enabled",
        "followups_enabled",
        "stopped",
        "handed_off",
        "booked",
        "archived",
        "can_send",
        "last_stage",
        "last_message_text",
        "last_inbound_at",
        "last_outbound_at",
        "last_synced_at",
        "touchpoints_count",
        "recent_outbound_texts",
        "extra_state",
        "created_at",
        "updated_at",
    ]
    return {field: _json_value(getattr(conversation, field)) for field in fields}


def _message_payload(message: BrowserConversationMessage) -> dict[str, Any]:
    fields = [
        "id",
        "conversation_id",
        "external_message_id",
        "direction",
        "intent",
        "stage",
        "sender_identity",
        "text",
        "normalized_text",
        "message_parts",
        "meta",
        "created_at",
    ]
    return {field: _json_value(getattr(message, field)) for field in fields}


def export_payload(path: Path = DEFAULT_PAYLOAD_PATH) -> dict[str, int]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with Session(engine) as session:
        conversations = session.exec(select(BrowserConversation)).all()
        messages = session.exec(
            select(BrowserConversationMessage).order_by(
                BrowserConversationMessage.created_at.asc(),
                BrowserConversationMessage.id.asc(),
            )
        ).all()
    payload = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "conversations": [_conversation_payload(conversation) for conversation in conversations],
        "messages": [_message_payload(message) for message in messages],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return {"conversations": len(conversations), "messages": len(messages)}


def _run(command: list[str], *, timeout: int) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=True, text=True, capture_output=True, timeout=timeout)


def mirror_to_server(path: Path = DEFAULT_PAYLOAD_PATH) -> None:
    target = os.environ.get("BROWSER_COPILOT_MIRROR_SSH_TARGET", "").strip()
    if not target:
        print("mirror_disabled", flush=True)
        return
    ssh_port = os.environ.get("BROWSER_COPILOT_MIRROR_SSH_PORT", "").strip()
    ssh_prefix = ["ssh", "-p", ssh_port] if ssh_port else ["ssh"]
    scp_prefix = ["scp", "-P", ssh_port] if ssh_port else ["scp"]
    server_path = os.environ.get("BROWSER_COPILOT_MIRROR_SERVER_PATH", "/opt/whatsapp-setter-engine").strip()
    container = os.environ.get("BROWSER_COPILOT_MIRROR_CONTAINER", "root-setter-1").strip()
    timeout = int(os.environ.get("BROWSER_COPILOT_MIRROR_TIMEOUT_SECONDS", "90") or "90")
    remote_payload = f"{server_path.rstrip('/')}/output/browser_copilot_mirror.json"
    remote_import_script = f"{server_path.rstrip('/')}/scripts/import_browser_copilot_mirror.py"
    _run([*ssh_prefix, target, f"mkdir -p '{server_path.rstrip('/')}/output'"], timeout=timeout)
    _run([*scp_prefix, str(path), f"{target}:{remote_payload}"], timeout=timeout)
    result = _run(
        [
            *ssh_prefix,
            target,
            (
                f"docker cp '{remote_payload}' '{container}:/tmp/browser_copilot_mirror.json' && "
                f"docker cp '{remote_import_script}' '{container}:/tmp/import_browser_copilot_mirror.py' && "
                f"docker exec '{container}' python "
                "/tmp/import_browser_copilot_mirror.py /tmp/browser_copilot_mirror.json"
            ),
        ],
        timeout=timeout,
    )
    print(result.stdout.strip() or "mirror_import_ok", flush=True)


def main() -> None:
    counts = export_payload()
    print(json.dumps({"exported": counts}, sort_keys=True), flush=True)
    mirror_to_server()


if __name__ == "__main__":
    main()
