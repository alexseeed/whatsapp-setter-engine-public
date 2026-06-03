import base64
import hashlib
import hmac
import json
import time

from fastapi.testclient import TestClient

import whatsapp_setter_engine.main as main_module
from whatsapp_setter_engine.config import Settings
from whatsapp_setter_engine.main import app


def _platform_token(payload: dict, secret: str) -> str:
    encoded_payload = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    signature = (
        base64.urlsafe_b64encode(
            hmac.new(secret.encode(), encoded_payload.encode(), hashlib.sha256).digest()
        )
        .decode()
        .rstrip("=")
    )
    return f"{encoded_payload}.{signature}"


def _platform_settings() -> Settings:
    return Settings(
        app_env="development",
        session_secret="local-session-secret",
        dashboard_password_hash="configured",
        platform_auth_required=True,
        platform_base_url="https://app.example.com",
        platform_sso_shared_secret="shared-platform-secret",
    )


def test_platform_exchange_accepts_valid_ac_platform_token(monkeypatch):
    settings = _platform_settings()
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    token = _platform_token(
        {
            "v": 1,
            "iss": "ac-platform",
            "sub": "admin@example.com",
            "name": "Taylor Admin",
            "admin": False,
            "tools": ["whatsapp-setter"],
            "iat": int(time.time()),
            "exp": int(time.time()) + 120,
        },
        settings.platform_sso_shared_secret,
    )

    client = TestClient(app)
    response = client.get(
        f"/auth/platform/exchange?token={token}&next=/dashboard/production",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"] == "/dashboard/production"
    assert "setter_session=" in response.headers["set-cookie"]
    assert response.headers["access-control-allow-origin"] == "https://app.example.com"
    assert response.headers["access-control-allow-credentials"] == "true"


def test_platform_exchange_accepts_cors_preflight(monkeypatch):
    settings = _platform_settings()
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)

    client = TestClient(app)
    response = client.options(
        "/auth/platform/exchange?token=ignored&next=/dashboard/production",
        headers={
            "Origin": "https://app.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )

    assert response.status_code == 204
    assert response.headers["access-control-allow-origin"] == "https://app.example.com"
    assert response.headers["access-control-allow-credentials"] == "true"
    assert "GET" in response.headers["access-control-allow-methods"]


def test_platform_exchange_rejects_invalid_token(monkeypatch):
    settings = _platform_settings()
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)

    client = TestClient(app)
    response = client.get(
        "/auth/platform/exchange?token=bad-token&next=/dashboard/production",
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"] == "https://app.example.com/login"
