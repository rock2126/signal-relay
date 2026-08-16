import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    from main import app
    from src.web.auth import update_password
    update_password("test")
    c = TestClient(app)
    c.post("/admin/login", data={"password": "test"})
    return c


def test_full_config_read_flow(client):
    resp = client.get("/admin/api/config")
    assert resp.status_code == 200
    data = resp.json()
    assert "message_sources" in data
    assert "parser" in data
    assert "executor" in data
    assert "server" in data


def test_full_rule_test_flow(client):
    test_cases = [
        ("做多黄金 4500", "open_long", True),
        ("做空黄金 3000", "open_short", True),
        ("关仓", "close_all", True),
        ("今天天气怎么样", "open_long", False),
    ]
    for text, rule_type, expected in test_cases:
        resp = client.post("/admin/api/rules/test", json={"text": text, "rule_type": rule_type})
        assert resp.status_code == 200
        assert resp.json()["matched"] is expected, f"'{text}' should {'match' if expected else 'not match'} {rule_type}"


def test_pages_render(client):
    for path in ["/admin/", "/admin/config", "/admin/chat", "/admin/rules"]:
        resp = client.get(path)
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")


def _unauth_client():
    """Return a TestClient without Authorization header for testing auth rejection."""
    from main import app
    return TestClient(app)


class TestDashboard:
    """Dashboard page and API tests."""

    def test_page_loads(self, client):
        r = client.get("/admin/dashboard")
        assert r.status_code == 200
        text = r.text.lower()
        assert "看板" in r.text or "dashboard" in text

    def test_state_api(self, client):
        r = client.get("/admin/api/state")
        # 200 if agent running, 503 if not
        if r.status_code == 200:
            d = r.json()
            assert "connected" in d
            assert "heartbeat" in d
        else:
            assert r.status_code == 503

    def test_state_unauthorized(self):
        r = _unauth_client().get("/admin/api/state")
        assert r.status_code in (401, 403)

    def test_bridge_dir_api(self, client):
        r = client.get("/admin/api/bridge-dir")
        assert r.status_code == 200
        d = r.json()
        assert "path" in d

    def test_prompt_get(self, client):
        r = client.get("/admin/api/prompt")
        assert r.status_code == 200
        d = r.json()
        assert "system" in d or "examples" in d

    def test_config_reload(self, client):
        r = client.post("/admin/api/config/reload")
        # 200 if agent running, 503 if not
        assert r.status_code in (200, 503)


class TestSSE:
    """SSE streaming endpoint tests."""

    def test_sse_returns_eventstream(self, client):
        r = client.get("/admin/api/stream")
        # SSE may return 200 with event-stream or 503 if executor doesn't support SSE
        if r.status_code == 200:
            assert "text/event-stream" in r.headers.get("content-type", "")
        else:
            assert r.status_code == 503

    def test_sse_unauthorized(self):
        r = _unauth_client().get("/admin/api/stream")
        assert r.status_code in (401, 403)
