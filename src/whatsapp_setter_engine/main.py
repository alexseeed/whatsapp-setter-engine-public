from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from contextlib import asynccontextmanager
from contextlib import suppress
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlmodel import Session

from .adapters.browser_copilot import PlaywrightBrowserCopilotClient
from .api.browser_copilot import router as browser_copilot_router
from .api.dashboard import (
    pull_smart_view_candidates_into_stage,
    run_auto_smart_view_outbound,
    router as dashboard_router,
)
from .api.deps import build_browser_copilot, build_orchestrator, get_orchestrator, get_session
from .api.sandbox import router as sandbox_router
from .config import get_settings
from .db import database_healthcheck, engine, init_db, is_sqlite_locked_error
from .schemas import TimelineIncomingPayload
from .services.bootstrap import seed_catalogs
from .services.orchestrator import SetterOrchestrator
from .services.system_state import get_browser_copilot_settings


async def _inbound_reply_worker(stop_event: asyncio.Event) -> None:
    settings = get_settings()
    while not stop_event.is_set():
        sleep_for = 2.0
        try:
            with Session(engine, autoflush=False) as session:
                orchestrator = build_orchestrator(session=session, settings=settings)
                processed = await orchestrator.process_due_inbound_jobs(max_jobs=3)
                session.commit()
                if processed:
                    sleep_for = 0.5
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"INBOUND_REPLY_WORKER_ERROR: {exc}", flush=True)
            sleep_for = 5.0

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=sleep_for)
        except asyncio.TimeoutError:
            continue


async def _browser_copilot_worker(stop_event: asyncio.Event) -> None:
    settings = get_settings()
    while not stop_event.is_set():
        sleep_for = float(settings.browser_copilot_poll_seconds)
        try:
            with Session(engine, autoflush=False) as session:
                browser_settings = get_browser_copilot_settings(session, settings)
                sleep_for = float(browser_settings.get("poll_seconds") or settings.browser_copilot_poll_seconds)
                platforms = browser_settings.get("platforms") or {}
                enabled_platforms = [
                    platform
                    for platform, platform_settings in platforms.items()
                    if isinstance(platform_settings, dict) and platform_settings.get("enabled")
                ]
                if enabled_platforms:
                    service = build_browser_copilot(session=session, settings=settings)
                    had_activity = False
                    for platform in enabled_platforms:
                        try:
                            result = await service.process_platform_cycle(
                                platform=platform,
                                sync_limit=settings.browser_copilot_max_threads_per_cycle,
                                respond_limit=settings.browser_copilot_max_threads_per_cycle,
                            )
                            session.commit()
                            if result.new_messages or result.sent_messages:
                                had_activity = True
                        except Exception as exc:
                            session.rollback()
                            print(
                                f"BROWSER_COPILOT_PLATFORM_ERROR[{platform}]: {exc}",
                                flush=True,
                            )
                    if had_activity:
                        sleep_for = min(sleep_for, 20.0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"BROWSER_COPILOT_WORKER_ERROR: {exc}", flush=True)
            sleep_for = 15.0

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=max(5.0, sleep_for))
        except asyncio.TimeoutError:
            continue


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    stop_event = asyncio.Event()
    inbound_worker_task = asyncio.create_task(_inbound_reply_worker(stop_event))
    browser_worker_task = asyncio.create_task(_browser_copilot_worker(stop_event))
    try:
        yield
    finally:
        stop_event.set()
        inbound_worker_task.cancel()
        browser_worker_task.cancel()
        with suppress(asyncio.CancelledError):
            await inbound_worker_task
        with suppress(asyncio.CancelledError):
            await browser_worker_task
        browser_client = PlaywrightBrowserCopilotClient(get_settings())
        with suppress(Exception):
            await browser_client.close_all()


app = FastAPI(title="WhatsApp Setter Engine", lifespan=lifespan)


@app.get("/", include_in_schema=False)
async def root_redirect():
    return RedirectResponse("/dashboard", status_code=302)


# ── Auth helpers ──────────────────────────────────────────────

def _sign_token(payload: str, secret: str) -> str:
    """Create HMAC-signed session token: payload.signature"""
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def _verify_token(token: str, secret: str) -> str | None:
    """Verify and return payload, or None if invalid."""
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    if hmac.compare_digest(sig, expected):
        # Check expiry (payload = email:timestamp)
        parts = payload.split(":")
        if len(parts) >= 2:
            try:
                ts = int(parts[-1])
                if time.time() - ts < 30 * 86400:  # 30 days
                    return parts[0]
            except ValueError:
                pass
    return None


def _verify_platform_sso_token(token: str, secret: str) -> dict[str, Any] | None:
    if not token or "." not in token or not secret:
        return None
    encoded_payload, signature = token.rsplit(".", 1)
    expected = hmac.new(secret.encode(), encoded_payload.encode(), hashlib.sha256).digest()
    try:
        provided = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    except Exception:
        return None
    if not hmac.compare_digest(provided, expected):
        return None
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(encoded_payload + "=" * (-len(encoded_payload) % 4)).decode()
        )
    except Exception:
        return None
    now = int(time.time())
    if payload.get("iss") != "ac-platform" or int(payload.get("exp") or 0) < now:
        return None
    tools = payload.get("tools") or []
    if not payload.get("admin") and "whatsapp-setter" not in tools:
        return None
    email = str(payload.get("sub") or "").strip().lower()
    if not email.endswith("@example.com"):
        return None
    return payload


def _normalize_next_path(target: str | None) -> str:
    normalized = str(target or "").strip()
    if not normalized.startswith("/") or normalized.startswith("//") or normalized.startswith("/auth/"):
        return "/dashboard/production"
    return normalized


def _platform_sso_origin(settings) -> str:
    return str(settings.platform_base_url or "").strip().rstrip("/")


def _with_platform_sso_cors(response: Response, settings) -> Response:
    origin = _platform_sso_origin(settings)
    if origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Credentials"] = "true"
        response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "authorization, content-type"
        response.headers["Vary"] = "Origin"
    return response


# ── Auth middleware ──────────────────────────────────────────────

PUBLIC_PREFIXES = ("/healthz", "/jobs/", "/webhooks/", "/auth/", "/static/", "/openapi", "/docs", "/api/warmup/send-chat")


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    # Allow public routes
    if any(path.startswith(p) for p in PUBLIC_PREFIXES):
        return await call_next(request)

    settings = get_settings()
    if settings.platform_auth_required and not settings.platform_sso_shared_secret:
        return Response(content='{"error":"platform_sso_not_configured"}', status_code=503, media_type="application/json")

    if path.startswith(("/api/tracking/export", "/api/analytics")) and settings.internal_tracking_api_key:
        provided_key = (
            request.headers.get("x-api-key")
            or request.headers.get("x-internal-tracking-key")
            or ""
        )
        if hmac.compare_digest(provided_key, settings.internal_tracking_api_key):
            return await call_next(request)

    # If no password hash configured, skip auth (dev mode)
    if not settings.dashboard_password_hash and not settings.platform_auth_required:
        return await call_next(request)

    token = request.cookies.get("setter_session")
    email = _verify_token(token, settings.session_secret)
    if email and (settings.platform_auth_required or email == settings.dashboard_user_email):
        return await call_next(request)

    # Not authenticated
    if path.startswith("/api/"):
        return Response(content='{"error":"unauthorized"}', status_code=401,
                       media_type="application/json")
    if settings.platform_auth_required:
        next_path = _normalize_next_path(str(request.url.path) + (f"?{request.url.query}" if request.url.query else ""))
        return RedirectResponse(f"{settings.platform_base_url}/whatsapp-setter?next={next_path}", status_code=302)
    return RedirectResponse("/auth/login", status_code=302)


# ── Login page ──────────────────────────────────────────────

LOGIN_HTML = """<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Login — WhatsApp Setter</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: 'Inter', -apple-system, sans-serif;
    background: #111827; color: #e5e7eb;
    min-height: 100vh; display: flex; align-items: center; justify-content: center;
  }
  .login-card {
    background: #1f2937; border: 1px solid #374151; border-radius: 16px;
    padding: 40px 36px; width: 100%; max-width: 380px;
    box-shadow: 0 20px 60px rgba(0,0,0,0.4);
  }
  .login-logo { text-align: center; margin-bottom: 28px; }
  .login-logo img { height: 40px; border-radius: 6px; }
  .login-title { font-size: 1.2em; font-weight: 700; text-align: center; margin-bottom: 6px; color: #f9fafb; }
  .login-sub { font-size: 0.82em; text-align: center; color: #6b7280; margin-bottom: 28px; }
  .form-group { margin-bottom: 16px; }
  .form-label { display: block; font-size: 0.75em; font-weight: 600; color: #9ca3af; margin-bottom: 6px; text-transform: uppercase; letter-spacing: 0.5px; }
  .form-input {
    width: 100%; padding: 11px 14px; background: #111827; border: 1px solid #374151;
    border-radius: 8px; color: #e5e7eb; font-size: 0.88em; font-family: inherit;
    transition: border-color 0.15s;
  }
  .form-input:focus { border-color: #3b82f6; outline: none; }
  .form-input::placeholder { color: #4b5563; }
  .login-btn {
    width: 100%; padding: 12px; background: #3b82f6; color: #fff; border: none;
    border-radius: 8px; font-size: 0.88em; font-weight: 600; cursor: pointer;
    font-family: inherit; transition: all 0.15s; margin-top: 8px;
    box-shadow: 0 2px 8px rgba(59,130,246,0.3);
  }
  .login-btn:hover { background: #2563eb; box-shadow: 0 4px 12px rgba(59,130,246,0.4); }
  .error-msg { color: #ef4444; font-size: 0.8em; text-align: center; margin-top: 12px; display: none; }
  .error-msg.show { display: block; }
</style>
</head>
<body>
<div class="login-card">
  <div class="login-logo"><img src="/static/logo.png" alt="Logo"></div>
  <div class="login-title">WhatsApp Setter</div>
  <div class="login-sub">Melde dich an, um fortzufahren</div>
  <form id="login-form" method="POST" action="/auth/login">
    <div class="form-group">
      <label class="form-label">E-Mail</label>
      <input class="form-input" type="email" name="email" placeholder="deine@email.de" required autocomplete="email">
    </div>
    <div class="form-group">
      <label class="form-label">Passwort</label>
      <input class="form-input" type="password" name="password" placeholder="Passwort" required autocomplete="current-password">
    </div>
    <button type="submit" class="login-btn">Anmelden</button>
    <div class="error-msg" id="error">E-Mail oder Passwort falsch</div>
  </form>
</div>
<script>
  const params = new URLSearchParams(window.location.search);
  if (params.get('error') === '1') document.getElementById('error').classList.add('show');
</script>
</body>
</html>"""


@app.get("/auth/login", response_class=HTMLResponse)
async def login_page():
    settings = get_settings()
    if settings.platform_auth_required:
        return RedirectResponse(f"{settings.platform_base_url}/whatsapp-setter", status_code=302)
    return LOGIN_HTML


@app.post("/auth/login")
async def login_submit(request: Request):
    settings = get_settings()
    if settings.platform_auth_required:
        return RedirectResponse(f"{settings.platform_base_url}/whatsapp-setter", status_code=302)
    form = await request.form()
    email = (form.get("email") or "").strip().lower()
    password = form.get("password") or ""

    pwd_hash = hashlib.sha256(password.encode()).hexdigest()

    if email == settings.dashboard_user_email and pwd_hash == settings.dashboard_password_hash:
        # Create signed session token
        payload = f"{email}:{int(time.time())}"
        token = _sign_token(payload, settings.session_secret)
        response = RedirectResponse("/dashboard", status_code=302)
        response.set_cookie(
            "setter_session", token,
            max_age=30 * 86400,  # 30 days
            httponly=True,
            secure=True,
            samesite="lax",
        )
        return response
    return RedirectResponse("/auth/login?error=1", status_code=302)


@app.get("/auth/logout")
async def logout():
    settings = get_settings()
    target = f"{settings.platform_base_url}/api/auth/logout" if settings.platform_auth_required else "/auth/login"
    response = RedirectResponse(target, status_code=302)
    response.delete_cookie("setter_session")
    return response


@app.get("/auth/platform/exchange")
async def platform_exchange(token: str = "", next: str = "/dashboard/production"):
    settings = get_settings()
    identity = _verify_platform_sso_token(token, settings.platform_sso_shared_secret)
    if not identity:
        return _with_platform_sso_cors(
            RedirectResponse(f"{settings.platform_base_url}/login", status_code=302),
            settings,
        )

    payload = f"{identity['sub']}:{int(time.time())}"
    session_token = _sign_token(payload, settings.session_secret)
    response = RedirectResponse(_normalize_next_path(next), status_code=302)
    response.set_cookie(
        "setter_session",
        session_token,
        max_age=30 * 86400,
        httponly=True,
        secure=True,
        samesite="lax",
    )
    return _with_platform_sso_cors(response, settings)


@app.options("/auth/platform/exchange")
async def platform_exchange_options():
    settings = get_settings()
    return _with_platform_sso_cors(Response(status_code=204), settings)


# ── Include routers ──────────────────────────────────────────────

app.include_router(dashboard_router)
app.include_router(browser_copilot_router)
app.include_router(sandbox_router)


# ── Public endpoints ──────────────────────────────────────────────

@app.get("/healthz")
async def healthz():
    try:
        status = database_healthcheck()
    except Exception as exc:
        print(f"HEALTHCHECK_ERROR: {exc}", flush=True)
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "database": "unavailable",
                "detail": "database health check failed",
            },
        )
    status_code = 200 if status["critical_tables_ok"] else 503
    return JSONResponse(
        status_code=status_code,
        content={
            "status": "ok" if status["critical_tables_ok"] else "error",
            **status,
        },
    )


@app.post("/jobs/sync/close-smart-view")
async def sync_close_smart_view(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    return await pull_smart_view_candidates_into_stage(
        orchestrator=orchestrator,
        session=session,
    )


@app.post("/jobs/smart-view/auto-run")
async def auto_run_smart_view(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
    session: Session = Depends(get_session),
) -> dict[str, Any]:
    return await run_auto_smart_view_outbound(
        orchestrator=orchestrator,
        session=session,
    )


@app.post("/jobs/bootstrap/catalogs")
async def bootstrap_catalogs(session: Session = Depends(get_session)) -> dict[str, int]:
    return seed_catalogs(session)


@app.post("/jobs/outbound/run")
async def run_outbound(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
):
    return await orchestrator.run_outbound()


@app.post("/jobs/dispatch-due")
async def dispatch_due(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
):
    return await orchestrator.dispatch_due_messages()


@app.post("/jobs/inbound/process")
async def process_inbound_jobs(
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
) -> dict[str, int]:
    processed = await orchestrator.process_due_inbound_jobs()
    return {"processed": processed}


@app.post("/jobs/reports/end-of-day")
async def send_end_of_day_report(
    day: str | None = None,
    force: bool = False,
    orchestrator: SetterOrchestrator = Depends(get_orchestrator),
) -> dict[str, Any]:
    return await orchestrator.send_end_of_day_report(day=day, force=force)


def _extract_audio_url(message: dict) -> str | None:
    """Try various Timelines attachment formats to find an audio URL."""
    for att in (message.get("attachments") or []):
        if isinstance(att, dict):
            url = att.get("temporary_download_url") or att.get("url") or att.get("media_url") or att.get("link")
            content_type = (att.get("content_type") or att.get("type") or "").lower()
            if url and ("audio" in content_type or "voice" in content_type
                        or url.endswith((".ogg", ".opus", ".mp3", ".m4a", ".wav"))):
                return url
            if url:  # fallback: any attachment when text is empty
                return url
    # Timelines also puts URL directly on message as "attachment_url"
    direct_url = message.get("attachment_url") or message.get("media_url") or message.get("audio_url")
    if direct_url:
        return direct_url
    return None


async def _transcribe_audio(audio_url: str, api_key: str) -> str:
    """Download audio from *audio_url* and transcribe it via Gemini."""
    async with httpx.AsyncClient() as client:
        audio_resp = await client.get(audio_url, timeout=30)
        audio_resp.raise_for_status()
        audio_bytes = audio_resp.content
        mime_type = audio_resp.headers.get("content-type", "audio/ogg")
        # Fix: S3 returns binary/octet-stream for .oga files
        if mime_type in ("binary/octet-stream", "application/octet-stream"):
            if ".oga" in audio_url or ".ogg" in audio_url or ".opus" in audio_url:
                mime_type = "audio/ogg"
            else:
                mime_type = "audio/ogg"  # Default to audio/ogg for voice messages

        b64_audio = base64.b64encode(audio_bytes).decode()
        settings = get_settings()
        model = settings.gemini_model or "gemini-2.5-flash"
        gemini_resp = await client.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}",
            json={
                "contents": [{
                    "parts": [
                        {"inline_data": {"mime_type": mime_type, "data": b64_audio}},
                        {"text": "Transcribe this voice message to text. Return ONLY the transcribed text, nothing else. The language is German."},
                    ]
                }]
            },
            timeout=60,
        )
        gemini_resp.raise_for_status()
        result = gemini_resp.json()
        text = (
            result.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
        )
        return text.strip()


def _is_timelines_outbound_message(message: dict[str, object]) -> bool:
    direction = str(message.get("direction") or "").strip().lower()
    if direction in {"sent", "outgoing", "outbound"}:
        return True
    raw_from_me = message.get("from_me")
    if isinstance(raw_from_me, bool):
        return raw_from_me
    data = message.get("data") or {}
    if isinstance(data, dict) and isinstance(data.get("whatsapp_from_me"), bool):
        return bool(data.get("whatsapp_from_me"))
    return False


def _extract_timelines_phone(request_body: dict, *, outbound: bool) -> str:
    chat = request_body.get("chat") or {}
    message = request_body.get("message") or {}
    sender = message.get("sender") or {}
    recipient = message.get("recipient") or {}

    if outbound:
        phone = (
            recipient.get("phone")
            or chat.get("phone")
            or request_body.get("phone")
            or sender.get("phone")
        )
    else:
        phone = (
            sender.get("phone")
            or chat.get("phone")
            or request_body.get("phone")
            or recipient.get("phone")
        )
    phone = str(phone or "").strip()
    if phone and not phone.startswith("+"):
        phone = f"+{phone}"
    return phone


@app.post("/webhooks/timelines/incoming")
async def timelines_incoming(
    request_body: dict = None,
):
    # Timelines webhook format has nested structure:
    # {"event_type": "message:received:new", "chat": {...}, "message": {...}}
    request_body = request_body or {}
    chat = request_body.get("chat") or {}
    message = request_body.get("message") or {}
    outbound = _is_timelines_outbound_message(message)
    phone = _extract_timelines_phone(request_body, outbound=outbound)

    text = message.get("text") or request_body.get("text") or ""

    # --- Voice-message transcription ---
    if not text.strip():
        # Log the full message structure so we can see what Timelines sends
        print(
            f"EMPTY_TEXT webhook - message keys: {list(message.keys())}, "
            f"full message: {json.dumps(message, default=str)[:500]}",
            flush=True,
        )
        audio_url = _extract_audio_url(message)
        if audio_url:
            settings = get_settings()
            try:
                print(f"VOICE_MSG: Transcribing audio from {audio_url[:120]}", flush=True)
                transcription = await _transcribe_audio(audio_url, settings.google_api_key)
                if transcription:
                    text = f"[Sprachnachricht] {transcription}"
                    print(f"VOICE_MSG: Transcribed to: {text[:120]}", flush=True)
                else:
                    print("VOICE_MSG: Transcription returned empty text", flush=True)
            except Exception as exc:
                print(f"VOICE_MSG: Transcription failed: {exc}", flush=True)

    payload = TimelineIncomingPayload(
        message_uid=message.get("message_uid") or request_body.get("message_uid"),
        phone=phone,
        text=text,
        chat_id=str(chat.get("chat_id") or request_body.get("chat_id") or ""),
        from_me=outbound,
        payload=request_body,
    )
    for attempt in range(5):
        with Session(engine, autoflush=False) as session:
            orchestrator = build_orchestrator(session=session, settings=get_settings())
            try:
                return await orchestrator.process_timelines_incoming(payload)
            except Exception as exc:
                session.rollback()
                if not is_sqlite_locked_error(exc) or attempt == 4:
                    raise
                await asyncio.sleep(0.4 * (2 ** attempt))
    return {"status": "retry_exhausted"}
