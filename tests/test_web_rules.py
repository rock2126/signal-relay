import pytest
import yaml
from fastapi.testclient import TestClient


@pytest.fixture()
def client():
    from main import app
    from src.web.auth import update_password
    update_password("test")
    c = TestClient(app)
    c.post("/admin/login", data={"password": "test"})
    return c


def test_get_rules_returns_all_types(client):
    resp = client.get("/admin/api/rules")
    assert resp.status_code == 200
    data = resp.json()
    assert "open_long" in data
    assert "open_short" in data
    assert isinstance(data["open_long"], list)


def test_rule_test_match(client):
    resp = client.post("/admin/api/rules/test", json={"text": "做多黄金 4500", "rule_type": "open_long"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["matched"] is True


def test_rule_test_no_match(client):
    resp = client.post("/admin/api/rules/test", json={"text": "今天天气不错", "rule_type": "open_long"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["matched"] is False


def test_rule_save_and_reload(client, tmp_path, monkeypatch):
    """Save rules to a temp config file, verify reload, never touch real config."""
    import src.web.gateway_api as api_mod

    temp_config = tmp_path / "config.yaml"
    seed = {
        "parser": {"rule": {"open_long_rules": ["原始规则"], "open_short_rules": [], "close_rules": [], "close_all_rules": []}},
        "message_sources": {"telegram": {"enabled": False}, "lark": {"enabled": False}},
        "executor": {"default_exchange": "mock", "bifu": {}, "mt5": {"enabled": False}, "headless": True, "user_data_dir": "./tmp", "timeout": 30000},
        "trading": {},
        "agent": {},
        "learning": {"enabled": False},
        "context": {},
        "skills": {},
        "server": {"host": "0.0.0.0", "port": 8080},
        "logging": {"level": "INFO", "file": "./logs/test.log"},
        "notification": {},
    }
    temp_config.write_text(yaml.dump(seed), encoding="utf-8")
    monkeypatch.setattr(api_mod, "CONFIG_PATH", temp_config)

    resp = client.get("/admin/api/rules")
    assert resp.status_code == 200

    new_rules = ["做多.*?(\\d+\\.?\\d*)"]
    resp = client.post("/admin/api/rules/save", json={"rule_type": "open_long", "rules": new_rules})
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"

    resp = client.get("/admin/api/rules")
    data = resp.json()
    assert data["open_long"] == new_rules
