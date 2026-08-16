import json
import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    from main import app
    from src.web.auth import update_password
    update_password("test")
    c = TestClient(app)
    # Headless：无登录页，走本机免密通道
    import src.web.auth as _auth
    _auth.is_local_request = lambda host, xff=None: True
    return c


def test_get_config_returns_json(client):
    resp = client.get("/admin/api/config")
    assert resp.status_code == 200
    data = resp.json()
    assert "executor" in data
    assert "mt5" in data["executor"]
    assert data["executor"]["mt5"]["password"] == "****"
