import pytest
from src.web.auth import is_local_request


class TestLocalBypass:
    def test_is_local_request_localhost(self):
        assert is_local_request("127.0.0.1") is True
        assert is_local_request("::1") is True

    def test_is_local_request_remote(self):
        assert is_local_request("192.168.1.100") is False
        assert is_local_request("10.0.0.5") is False

    def test_is_local_request_with_xff(self, monkeypatch):
        monkeypatch.setenv("TRUST_X_FORWARDED_FOR", "1")
        assert is_local_request("127.0.0.1", x_forwarded_for="127.0.0.1") is True
        assert is_local_request("10.0.0.1", x_forwarded_for="203.0.113.5") is False

    def test_remote_request_requires_auth(self):
        """Remote requests without session should get 401."""
        from src.web.auth import require_admin
        from unittest.mock import MagicMock
        from fastapi import HTTPException

        mock_request = MagicMock()
        mock_request.client.host = "203.0.113.5"
        mock_request.session = {}
        mock_request.url.path = "/admin/api/config"

        with pytest.raises(HTTPException) as exc_info:
            require_admin(mock_request)
        assert exc_info.value.status_code == 401


class TestMagicLink:
    def test_generate_magic_link(self):
        from src.web.auth import generate_magic_link, _RATE_LIMITS, _MAGIC_TOKENS
        _RATE_LIMITS.clear()
        _MAGIC_TOKENS.clear()

        url, token = generate_magic_link("127.0.0.1", "http://127.0.0.1:8080/")
        assert url is not None
        assert url.startswith("http://")
        assert "/admin/login/" in url
        assert len(token) == 64

    def test_consume_valid_token(self):
        from src.web.auth import generate_magic_link, consume_magic_link, _MAGIC_TOKENS, _RATE_LIMITS
        _MAGIC_TOKENS.clear()
        _RATE_LIMITS.clear()

        url, token = generate_magic_link("127.0.0.1", "http://127.0.0.1:8080/")
        assert consume_magic_link(token) is True
        assert token not in _MAGIC_TOKENS  # single-use

    def test_consume_expired_token(self):
        import time
        from src.web.auth import generate_magic_link, consume_magic_link, _MAGIC_TOKENS, _RATE_LIMITS
        _MAGIC_TOKENS.clear()
        _RATE_LIMITS.clear()

        url, token = generate_magic_link("127.0.0.1", "http://127.0.0.1:8080/", ttl_seconds=0)
        time.sleep(0.1)
        assert consume_magic_link(token) is False

    def test_consume_nonexistent_token(self):
        from src.web.auth import consume_magic_link
        assert consume_magic_link("fake_token") is False

    def test_rate_limit(self):
        from src.web.auth import generate_magic_link, _RATE_LIMITS, _MAGIC_TOKENS
        _RATE_LIMITS.clear()
        _MAGIC_TOKENS.clear()

        for i in range(5):
            url, token = generate_magic_link("10.0.0.1", f"http://10.0.0.1:8080/{i}/")
            assert token is not None

        url, token = generate_magic_link("10.0.0.1", "http://10.0.0.1:8080/6/")
        assert token is None
        assert url is None
