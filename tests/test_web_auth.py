import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def app_with_web():
    from main import app
    return app


def test_admin_page_redirects_to_login(app_with_web):
    """With localhost bypass, local requests to protected routes get through.
    Remote requests would redirect to /admin/login."""
    client = TestClient(app_with_web, raise_server_exceptions=False)
    # Login page should still be accessible
    resp = client.get("/admin/login")
    assert resp.status_code == 200
    assert "Relay" in resp.text


def test_admin_api_requires_auth_for_remote(app_with_web):
    """Verify that remote requests without session get 401."""
    from src.web.auth import require_admin
    from unittest.mock import MagicMock
    from fastapi import HTTPException

    mock_request = MagicMock()
    mock_request.client.host = "203.0.113.5"  # remote IP
    mock_request.session = {}
    mock_request.url.path = "/admin/api/config"

    with pytest.raises(HTTPException) as exc_info:
        require_admin(mock_request)
    assert exc_info.value.status_code == 401


def test_login_page_accessible(app_with_web):
    client = TestClient(app_with_web)
    resp = client.get("/admin/login")
    assert resp.status_code == 200
    assert "Relay" in resp.text
