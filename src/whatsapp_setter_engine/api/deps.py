from __future__ import annotations

from collections.abc import Generator

from fastapi import Depends
from sqlmodel import Session

from ..adapters.browser_copilot import PlaywrightBrowserCopilotClient
from ..adapters.calendly import CalendlyClient
from ..adapters.close import CloseClient
from ..adapters.llm import GeminiJsonClient
from ..adapters.timelines import TimelinesClient
from ..config import Settings, get_settings
from ..db import commit_with_retry, engine
from ..services.agentic_messaging import AgenticMessagingService
from ..services.browser_copilot import BrowserCopilotService
from ..services.orchestrator import SetterOrchestrator


def get_session() -> Generator[Session, None, None]:
    session = Session(engine, autoflush=False)
    try:
        yield session
        commit_with_retry(session)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def build_orchestrator(*, session: Session, settings: Settings | None = None) -> SetterOrchestrator:
    resolved_settings = settings or get_settings()
    close_client = CloseClient(resolved_settings.close_api_base, resolved_settings.close_api_key)
    timelines_client = TimelinesClient(resolved_settings.timelines_api_base, resolved_settings.timelines_api_key)
    calendly_client = CalendlyClient(resolved_settings.calendly_api_base, resolved_settings.calendly_api_key)
    llm_client = GeminiJsonClient(resolved_settings)
    agentic = AgenticMessagingService(llm_client)
    return SetterOrchestrator(
        session=session,
        settings=resolved_settings,
        close_client=close_client,
        timelines_client=timelines_client,
        calendly_client=calendly_client,
        agentic=agentic,
    )


def build_browser_copilot(*, session: Session, settings: Settings | None = None) -> BrowserCopilotService:
    resolved_settings = settings or get_settings()
    close_client = CloseClient(resolved_settings.close_api_base, resolved_settings.close_api_key)
    llm_client = GeminiJsonClient(resolved_settings)
    agentic = AgenticMessagingService(llm_client)
    browser_client = PlaywrightBrowserCopilotClient(resolved_settings)
    return BrowserCopilotService(
        session=session,
        settings=resolved_settings,
        close_client=close_client,
        agentic=agentic,
        browser_client=browser_client,
    )


def get_orchestrator(
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> SetterOrchestrator:
    return build_orchestrator(session=session, settings=settings)


def get_browser_copilot(
    session: Session = Depends(get_session),
    settings: Settings = Depends(get_settings),
) -> BrowserCopilotService:
    return build_browser_copilot(session=session, settings=settings)
