import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    from src.config.settings import load_settings
    from src.agent.core import RelayAgent
    from src.web.auth import update_password
    from main import app

    update_password("test")

    settings = load_settings()
    agent = RelayAgent(settings)
    agent.source_modes = {"telegram": "test", "lark": "test"}
    app.state.agent = agent

    c = TestClient(app)
    # Headless：无登录页，走本机免密通道（fixture 退出时恢复，避免泄漏到未认证测试）
    import src.web.auth as _auth
    _orig_is_local = _auth.is_local_request
    _auth.is_local_request = lambda host, xff=None: True
    yield c
    _auth.is_local_request = _orig_is_local


def test_chat_test_returns_parsed_signal(client):
    resp = client.post("/admin/api/chat/test", json={"message": "现在多 4500", "test_mode": True})
    assert resp.status_code == 200
    data = resp.json()
    assert data["signal_type"] == "open_long"
    assert data["entry_price"] == 4500
    assert data["executed"] is True


def test_chat_test_no_signal(client):
    resp = client.post("/admin/api/chat/test", json={"message": "今天天气不错"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["signal_type"] == "none"
    assert data["executed"] is False
