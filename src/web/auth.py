"""Admin authentication — session cookie + PBKDF2 password hash."""

import hashlib
import os
import secrets
import stat
import sys
from pathlib import Path

from fastapi import Request, HTTPException
from loguru import logger

ADMIN_HASH_PATH = Path("configs/admin_hash")
ADMIN_INITIAL_PW_PATH = Path("configs/admin_initial_password.txt")
SESSION_SECRET_PATH = Path("configs/session_secret")
SESSION_KEY = "admin_authenticated"
PBKDF2_ITERATIONS = 100_000

_XFF_WARNED = False


def get_session_secret() -> str:
    """Get or create a persistent session signing key."""
    if not SESSION_SECRET_PATH.exists():
        SESSION_SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
        SESSION_SECRET_PATH.write_text(secrets.token_hex(32), encoding="utf-8")
    return SESSION_SECRET_PATH.read_text(encoding="utf-8").strip()


def _hash_password(pw: str, salt: bytes | None = None) -> str:
    """PBKDF2-HMAC-SHA256, returns salt:hash hex string."""
    if salt is None:
        salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, PBKDF2_ITERATIONS)
    return salt.hex() + ":" + dk.hex()


def init_admin_password() -> str:
    """Generate a random initial password on first startup. Returns cleartext.

    Writes the cleartext to ``configs/admin_initial_password.txt`` with 0600 perms
    and prints a hint to stderr. Does NOT log the password via loguru — log files
    are often shipped to aggregators and shouldn't carry cleartext credentials.
    """
    if not ADMIN_HASH_PATH.exists():
        ADMIN_HASH_PATH.parent.mkdir(parents=True, exist_ok=True)
        pw = secrets.token_urlsafe(12)
        ADMIN_HASH_PATH.write_text(_hash_password(pw), encoding="utf-8")
        try:
            # Create with 0600 atomically (no world-readable window for the cleartext)
            fd = os.open(
                ADMIN_INITIAL_PW_PATH,
                os.O_CREAT | os.O_WRONLY | os.O_TRUNC,
                stat.S_IRUSR | stat.S_IWUSR,
            )
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(pw + "\n")
            print(
                f"[relay] Initial admin password written to {ADMIN_INITIAL_PW_PATH} "
                f"(mode 0600). Read it, then delete the file.",
                file=sys.stderr,
            )
        except OSError as e:
            # If we can't write the file, fall back to stderr only (still avoid loguru).
            print(
                f"[relay] Initial admin password: {pw} "
                f"(failed to persist to {ADMIN_INITIAL_PW_PATH}: {e})",
                file=sys.stderr,
            )
        logger.warning(
            f"Initial admin password generated; see {ADMIN_INITIAL_PW_PATH} or stderr."
        )
        return pw
    return ""


def verify_password(password: str) -> bool:
    """Check password against stored hash."""
    if not ADMIN_HASH_PATH.exists():
        return False
    stored = ADMIN_HASH_PATH.read_text(encoding="utf-8").strip()
    if ":" not in stored:
        return False
    salt_hex, _ = stored.split(":", 1)
    return secrets.compare_digest(_hash_password(password, bytes.fromhex(salt_hex)), stored)


def update_password(new: str) -> None:
    """Update the stored password hash."""
    ADMIN_HASH_PATH.write_text(_hash_password(new), encoding="utf-8")


def is_local_request(client_host: str, x_forwarded_for: str = None) -> bool:
    """Check if the request comes from localhost.

    By default, uses request.client.host directly (no reverse proxy assumed).
    Set TRUST_X_FORWARDED_FOR=1 to read the first IP from X-Forwarded-For instead.
    WARNING: Only enable TRUST_X_FORWARDED_FOR behind a trusted reverse proxy
    that strips client-supplied X-Forwarded-For; otherwise an attacker can spoof
    "127.0.0.1" and bypass localhost-only admin paths.
    """
    global _XFF_WARNED
    if os.getenv("TRUST_X_FORWARDED_FOR") == "1":
        if not _XFF_WARNED:
            logger.warning(
                "TRUST_X_FORWARDED_FOR=1 — localhost detection trusts X-Forwarded-For. "
                "Ensure your reverse proxy strips client-supplied headers; otherwise "
                "remote attackers can spoof localhost and bypass admin auth."
            )
            _XFF_WARNED = True
        if x_forwarded_for:
            client_host = x_forwarded_for.split(",")[0].strip()
    return client_host in ("127.0.0.1", "::1")


# ── Magic Link ──────────────────────────────────────────────
import time as _time
from typing import Optional as _Optional, Tuple as _Tuple

_MAGIC_TOKENS: dict[str, float] = {}
_RATE_LIMITS: dict[str, list[float]] = {}
_RATE_LIMIT_WINDOW = 3600  # 1 hour
_RATE_LIMIT_MAX = 5
_TOKEN_TTL = 300  # 5 minutes


def _gc_magic_tokens(now: float) -> None:
    """Drop expired magic tokens. Cheap incremental sweep on every consume/generate."""
    expired = [tok for tok, exp in _MAGIC_TOKENS.items() if now > exp]
    for tok in expired:
        _MAGIC_TOKENS.pop(tok, None)


def _gc_rate_limits(now: float) -> None:
    """Drop idle IP entries whose latest hit is outside the rate-limit window."""
    cutoff = now - _RATE_LIMIT_WINDOW
    idle = [ip for ip, ts in _RATE_LIMITS.items() if not ts or ts[-1] < cutoff]
    for ip in idle:
        _RATE_LIMITS.pop(ip, None)


def _check_rate_limit(client_host: str) -> bool:
    """Returns True if rate limited."""
    now = _time.time()
    _gc_rate_limits(now)
    timestamps = _RATE_LIMITS.setdefault(client_host, [])
    _RATE_LIMITS[client_host] = [t for t in timestamps if now - t < _RATE_LIMIT_WINDOW]
    if len(_RATE_LIMITS[client_host]) >= _RATE_LIMIT_MAX:
        return True
    _RATE_LIMITS[client_host].append(now)
    return False


def generate_magic_link(client_host: str, base_url: str,
                        ttl_seconds: int = _TOKEN_TTL) -> _Tuple[_Optional[str], _Optional[str]]:
    """Generate a single-use magic link token.

    Returns (full_url, token) or (None, None) if rate limited.
    """
    if _check_rate_limit(client_host):
        return None, None

    now = _time.time()
    _gc_magic_tokens(now)
    token = secrets.token_urlsafe(48)  # 64 URL-safe chars
    _MAGIC_TOKENS[token] = now + ttl_seconds
    base = base_url.rstrip("/")
    full_url = f"{base}/admin/login/{token}"
    return full_url, token


def consume_magic_link(token: str) -> bool:
    """Validate and consume a magic link token. Returns True if valid."""
    now = _time.time()
    _gc_magic_tokens(now)
    if token not in _MAGIC_TOKENS:
        return False
    expires_at = _MAGIC_TOKENS[token]
    del _MAGIC_TOKENS[token]  # single-use
    if now > expires_at:
        return False
    return True


# ── Session ─────────────────────────────────────────────────
def require_admin(request: Request) -> bool:
    """Dependency: redirect page routes, return 401 for API.

    Localhost requests (127.0.0.1/::1) are auto-authenticated via session cookie set.
    """
    # Local bypass: set session for localhost requests
    if request.client and is_local_request(request.client.host):
        if not request.session.get(SESSION_KEY):
            request.session[SESSION_KEY] = True
        return True

    if not request.session.get(SESSION_KEY):
        if request.url.path.startswith("/admin/api"):
            raise HTTPException(status_code=401, detail="Not authenticated")
        raise HTTPException(
            status_code=307,
            headers={"Location": "/admin/login"},
            detail="Not authenticated",
        )
    return True
