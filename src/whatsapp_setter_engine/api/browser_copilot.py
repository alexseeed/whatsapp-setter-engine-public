from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends
from sqlmodel import Session, select

from ..config import Settings, get_settings
from ..models import BrowserConversation, BrowserConversationMessage, BrowserPlatform
from ..schemas import BrowserCopilotRunResult, BrowserCopilotSettingsUpdate
from ..services.system_state import get_browser_copilot_settings, update_browser_copilot_settings
from .deps import get_browser_copilot, get_session


router = APIRouter()


def _normalize_platform(value: str) -> BrowserPlatform:
    normalized = (value or "").strip().lower()
    return BrowserPlatform(normalized)


def _message_payload(message: BrowserConversationMessage) -> dict[str, Any]:
    return {
        "id": message.id,
        "direction": message.direction.value if hasattr(message.direction, "value") else str(message.direction),
        "text": message.text,
        "parts": message.message_parts,
        "intent": message.intent.value if getattr(message.intent, "value", None) else None,
        "stage": message.stage,
        "created_at": message.created_at.isoformat() if message.created_at else None,
        "sender_identity": message.sender_identity,
        "meta": message.meta or {},
    }


def _conversation_payload(conversation: BrowserConversation, session: Session) -> dict[str, Any]:
    messages = session.exec(
        select(BrowserConversationMessage)
        .where(BrowserConversationMessage.conversation_id == conversation.id)
        .order_by(BrowserConversationMessage.created_at.desc())
        .limit(12)
    ).all()
    return {
        "id": conversation.id,
        "platform": conversation.platform.value if hasattr(conversation.platform, "value") else str(conversation.platform),
        "thread_key": conversation.thread_key,
        "display_name": conversation.display_name,
        "thread_url": conversation.thread_url,
        "profile_url": conversation.profile_url,
        "autosend_enabled": conversation.autosend_enabled,
        "followups_enabled": conversation.followups_enabled,
        "stopped": conversation.stopped,
        "handed_off": conversation.handed_off,
        "booked": conversation.booked,
        "archived": conversation.archived,
        "can_send": conversation.can_send,
        "last_stage": conversation.last_stage,
        "last_message_text": conversation.last_message_text,
        "last_inbound_at": conversation.last_inbound_at.isoformat() if conversation.last_inbound_at else None,
        "last_outbound_at": conversation.last_outbound_at.isoformat() if conversation.last_outbound_at else None,
        "last_synced_at": conversation.last_synced_at.isoformat() if conversation.last_synced_at else None,
        "touchpoints_count": conversation.touchpoints_count,
        "recent_outbound_texts": conversation.recent_outbound_texts,
        "extra_state": conversation.extra_state or {},
        "messages": [_message_payload(message) for message in reversed(messages)],
    }


@router.get("/api/browser-copilot/settings")
def browser_copilot_settings(
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    return get_browser_copilot_settings(session, settings)


@router.post("/api/browser-copilot/settings")
def save_browser_copilot_settings(
    body: BrowserCopilotSettingsUpdate,
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, Any]:
    platform_updates = {
        platform: update.model_dump(exclude_none=True)
        for platform, update in (body.platforms or {}).items()
    }
    return update_browser_copilot_settings(
        session,
        poll_seconds=body.poll_seconds,
        platform_updates=platform_updates,
    )


@router.get("/api/browser-copilot/conversations")
def list_browser_copilot_conversations(
    platform: Optional[str] = None,
    session: Session = Depends(get_session),
) -> list[dict[str, Any]]:
    query = select(BrowserConversation).where(BrowserConversation.archived.is_(False))
    if platform:
        query = query.where(BrowserConversation.platform == _normalize_platform(platform))
    conversations = session.exec(
        query.order_by(BrowserConversation.last_inbound_at.desc(), BrowserConversation.updated_at.desc())
    ).all()
    return [_conversation_payload(conversation, session) for conversation in conversations]


@router.get("/api/browser-copilot/conversations/{conversation_id}/messages")
def browser_copilot_messages(
    conversation_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    conversation = session.get(BrowserConversation, conversation_id)
    if not conversation:
        return {"messages": []}
    messages = session.exec(
        select(BrowserConversationMessage)
        .where(BrowserConversationMessage.conversation_id == conversation_id)
        .order_by(BrowserConversationMessage.created_at.asc())
        .limit(40)
    ).all()
    return {
        "conversation_id": conversation_id,
        "messages": [_message_payload(message) for message in messages],
    }


@router.post("/api/browser-copilot/conversations/{conversation_id}/pause")
def pause_browser_copilot_conversation(
    conversation_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    conversation = session.get(BrowserConversation, conversation_id)
    if not conversation:
        return {"error": "Conversation not found"}
    conversation.autosend_enabled = False
    conversation.updated_at = datetime.now(timezone.utc)
    return {"status": "paused", "conversation_id": conversation_id}


@router.post("/api/browser-copilot/conversations/{conversation_id}/resume")
def resume_browser_copilot_conversation(
    conversation_id: int,
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    conversation = session.get(BrowserConversation, conversation_id)
    if not conversation:
        return {"error": "Conversation not found"}
    conversation.autosend_enabled = True
    conversation.handed_off = False
    conversation.updated_at = datetime.now(timezone.utc)
    conversation.extra_state = {
        **(conversation.extra_state or {}),
        "manual_handoff_at": None,
        "manual_handoff_reason": None,
    }
    return {"status": "resumed", "conversation_id": conversation_id}


@router.post("/api/browser-copilot/conversations/{conversation_id}/direct-reply")
async def direct_reply_browser_copilot_conversation(
    conversation_id: int,
    service=Depends(get_browser_copilot),
) -> dict[str, Any]:
    return await service.send_direct_reply(conversation_id=conversation_id)


@router.post("/api/browser-copilot/conversations/{conversation_id}/send-text")
async def send_text_browser_copilot_conversation(
    conversation_id: int,
    text: str = Body(..., embed=True),
    service=Depends(get_browser_copilot),
) -> dict[str, Any]:
    return await service.send_direct_text(conversation_id=conversation_id, text=text)


@router.post("/jobs/browser-copilot/{platform}/sync")
async def sync_browser_platform(
    platform: str,
    limit: Optional[int] = None,
    service=Depends(get_browser_copilot),
) -> BrowserCopilotRunResult:
    synced, new_messages, reasons = await service.sync_platform_threads(
        platform=platform,
        limit=limit or service.settings.browser_copilot_max_threads_per_cycle,
    )
    return BrowserCopilotRunResult(
        platform=platform,
        synced_threads=synced,
        new_messages=new_messages,
        reasons=reasons,
    )


@router.post("/api/browser-copilot/{platform}/launch")
async def launch_browser_platform(
    platform: str,
    service=Depends(get_browser_copilot),
) -> dict[str, Any]:
    normalized = _normalize_platform(platform).value
    return await service.browser_client.launch_platform_inbox(normalized)


@router.get("/api/browser-copilot/{platform}/status")
async def browser_platform_status(
    platform: str,
    service=Depends(get_browser_copilot),
) -> dict[str, Any]:
    normalized = _normalize_platform(platform).value
    return await service.browser_client.inspect_platform_state(normalized)


@router.post("/api/browser-copilot/{platform}/close")
async def close_browser_platform(
    platform: str,
    service=Depends(get_browser_copilot),
) -> dict[str, Any]:
    normalized = _normalize_platform(platform).value
    return await service.browser_client.close_platform(normalized)


@router.get("/api/browser-copilot/{platform}/probe")
async def probe_browser_platform(
    platform: str,
    limit: int = 25,
    service=Depends(get_browser_copilot),
) -> list[dict[str, Any]]:
    normalized = _normalize_platform(platform).value
    page = await service.browser_client._ensure_page(normalized)
    return await service.browser_client._collect_thread_candidates(page, normalized, limit=limit)


@router.get("/api/browser-copilot/{platform}/debug")
async def debug_browser_platform(
    platform: str,
    service=Depends(get_browser_copilot),
) -> dict[str, Any]:
    normalized = _normalize_platform(platform).value
    page = await service.browser_client._ensure_page(normalized)
    title = await page.title()
    body_text = await page.locator("body").inner_text()
    return {
        "platform": normalized,
        "url": page.url,
        "title": title,
        "body_preview": body_text[:800],
    }


@router.get("/api/browser-copilot/{platform}/selectors")
async def debug_browser_platform_selectors(
    platform: str,
    service=Depends(get_browser_copilot),
) -> dict[str, Any]:
    normalized = _normalize_platform(platform).value
    page = await service.browser_client._ensure_page(normalized)
    samples = await page.evaluate(
        """platform => {
            const selectorsByPlatform = {
                linkedin: [
                    "a[href*='/messaging/thread/']",
                    "li a[href*='/messaging/thread/']",
                    "[data-view-name*='message'] a[href*='/messaging/thread/']",
                    "li.msg-conversation-listitem",
                    "[data-view-name*='messaging-list-item']",
                    "[data-view-name*='message-list-item']",
                    "li[class*='msg-conversation']",
                    "button[aria-label*='conversation']",
                    "a[href*='/messaging/']",
                ],
                skool: [
                    "div.styled__UsernameWrapper-sc-5xhq84-10",
                ],
            };
            const selectors = selectorsByPlatform[platform] || [];
            return selectors.map(selector => {
                const nodes = Array.from(document.querySelectorAll(selector)).slice(0, 3);
                return {
                    selector,
                    count: document.querySelectorAll(selector).length,
                    samples: nodes.map(node => ({
                        text: (node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 240),
                        href: node.href || node.getAttribute?.('href') || null,
                        ariaLabel: node.getAttribute?.('aria-label') || null,
                        className: (node.className || '').toString().slice(0, 240),
                        tagName: node.tagName || null,
                    })),
                };
            });
        }""",
        normalized,
    )
    return {
        "platform": normalized,
        "url": page.url,
        "samples": samples,
    }


@router.get("/api/browser-copilot/{platform}/current-thread")
async def debug_browser_platform_current_thread(
    platform: str,
    service=Depends(get_browser_copilot),
) -> dict[str, Any]:
    normalized = _normalize_platform(platform).value
    page = await service.browser_client._ensure_page(normalized)
    display_name = await service.browser_client._extract_display_name(page, normalized)
    profile_url = await service.browser_client._extract_profile_url(page, normalized)
    messages = await service.browser_client._extract_messages(page, normalized)
    return {
        "platform": normalized,
        "url": page.url,
        "display_name": display_name,
        "profile_url": profile_url,
        "messages": [message.model_dump() for message in messages[-8:]],
    }


@router.get("/api/browser-copilot/{platform}/composer")
async def debug_browser_platform_composer(
    platform: str,
    service=Depends(get_browser_copilot),
) -> dict[str, Any]:
    normalized = _normalize_platform(platform).value
    page = await service.browser_client._ensure_page(normalized)
    composer = await service.browser_client._first_visible_locator(
        page,
        service.browser_client._composer_selectors(normalized),
    )
    send_button = await service.browser_client._first_visible_locator(
        page,
        service.browser_client._send_button_selectors(normalized),
    )
    composer_payload: dict[str, Any] | None = None
    if composer is not None:
        composer_payload = await composer.evaluate(
            """el => ({
                tagName: (el.tagName || '').toLowerCase(),
                text: String(el.value ?? el.innerText ?? el.textContent ?? '').replace(/\\s+/g, ' ').trim(),
                html: String(el.innerHTML || ''),
                contenteditable: el.getAttribute('contenteditable'),
                role: el.getAttribute('role'),
                className: String(el.className || ''),
            })"""
        )
    send_payload: dict[str, Any] | None = None
    if send_button is not None:
        send_payload = await send_button.evaluate(
            """el => ({
                text: String(el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim(),
                disabled: !!el.disabled,
                ariaDisabled: el.getAttribute('aria-disabled'),
                className: String(el.className || ''),
            })"""
        )
    return {
        "platform": normalized,
        "url": page.url,
        "composer": composer_payload,
        "send_button": send_payload,
    }


@router.post("/jobs/browser-copilot/{platform}/run")
async def run_browser_platform(
    platform: str,
    service=Depends(get_browser_copilot),
) -> BrowserCopilotRunResult:
    return await service.process_platform_cycle(
        platform=platform,
        sync_limit=service.settings.browser_copilot_max_threads_per_cycle,
        respond_limit=service.settings.browser_copilot_max_threads_per_cycle,
        allow_disabled_reply_run=True,
    )
