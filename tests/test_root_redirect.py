from fastapi.testclient import TestClient

from whatsapp_setter_engine.main import app


def test_root_redirects_to_dashboard():
    client = TestClient(app)

    response = client.get("/", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["location"] == "/dashboard"
