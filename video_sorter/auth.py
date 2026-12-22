"""
Authentication for the sorter's web UI.

The sorter moves files, so once it listens on anything but loopback it needs a
real login — not the per-process token the UI already carries. That token is
embedded in the page served to whoever asks for it, which stops a malicious
website from driving the server but stops nobody who can reach the port.

Two separate secrets do two separate jobs here:

* a **session cookie**, HttpOnly so page scripts cannot read it, proves who you
  are;
* a **CSRF token**, embedded in the page and echoed in a header, proves the
  request came from the sorter's own page. JavaScript on another origin can
  neither read the cookie nor guess the token.

Passwords are stored as scrypt hashes. Nothing here ever writes a plaintext
password to disk.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .paths import config_dir

# scrypt parameters. n=2**15 costs roughly 0.1s on a developer machine and
# well under a second on the Celeron-class CPU in a typical NAS — slow enough
# to make offline guessing expensive, fast enough that logging in feels instant.
SCRYPT_N = 2 ** 15
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 128 * SCRYPT_N * SCRYPT_R * 2  # scrypt's own need, doubled.

SESSION_TTL_SECONDS = 12 * 60 * 60
SESSION_COOKIE = "sorter_session"
CSRF_HEADER = "X-Sorter-Token"

# Login throttling. Deliberately coarse: this guards a home NAS, not a bank.
MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60

DEFAULT_AUTH_PATH = config_dir() / "auth.json"

ENV_USERNAME = "VIDEO_SORTER_USERNAME"
ENV_PASSWORD_HASH = "VIDEO_SORTER_PASSWORD_HASH"
ENV_PASSWORD = "VIDEO_SORTER_PASSWORD"  # Convenience for Docker; hash preferred.


# ---------------------------------------------------------------------------
# Password hashing
# ---------------------------------------------------------------------------

# The field separator is ':' rather than the conventional '$' on purpose.
# A hash is routinely pasted into a shell, a .env file and a docker-compose
# environment block, and '$' is special in all three — Docker Compose
# interpolates it, so "scrypt$32768$8$..." silently arrives at the container
# as "scrypt2768..." and every login fails with no clue why. base64url keeps
# '+' and '/' out for the same reason: the whole hash stays copy-paste safe.
SEPARATOR = ":"
_LEGACY_SEPARATOR = "$"


def hash_password(password: str, *, salt: bytes | None = None) -> str:
    """Hash a password into a self-describing string.

    Format: ``scrypt:n:r:p:<salt b64url>:<hash b64url>``. The parameters travel
    with the hash so they can be raised later without invalidating passwords
    already stored.
    """
    if not password:
        raise ValueError("password must not be empty")
    salt = salt or secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"), salt=salt,
        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_DKLEN, maxmem=SCRYPT_MAXMEM,
    )
    return SEPARATOR.join((
        "scrypt", str(SCRYPT_N), str(SCRYPT_R), str(SCRYPT_P),
        _b64encode(salt), _b64encode(derived),
    ))


def verify_password(password: str, encoded: str) -> bool:
    """Check a password against a stored hash. False for anything malformed."""
    encoded = (encoded or "").strip()
    separator = SEPARATOR if SEPARATOR in encoded else _LEGACY_SEPARATOR
    try:
        scheme, n, r, p, salt_b64, hash_b64 = encoded.split(separator)
        if scheme != "scrypt":
            return False
        salt = _b64decode(salt_b64)
        expected = _b64decode(hash_b64)
        if not salt or not expected:
            return False
        derived = hashlib.scrypt(
            password.encode("utf-8"), salt=salt,
            n=int(n), r=int(r), p=int(p), dklen=len(expected),
            maxmem=128 * int(n) * int(r) * 2,
        )
    except (ValueError, TypeError, MemoryError):
        return False
    return hmac.compare_digest(derived, expected)


def _b64encode(raw: bytes) -> str:
    """base64url without padding — no '+', '/' or '=' to confuse a shell."""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    """Decode base64url or standard base64, with or without padding."""
    padded = text + "=" * (-len(text) % 4)
    try:
        return base64.urlsafe_b64decode(padded)
    except (ValueError, TypeError):
        try:
            return base64.b64decode(padded)
        except (ValueError, TypeError):
            return b""


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Credentials:
    """One username and the scrypt hash of its password."""

    username: str
    password_hash: str

    def check(self, username: str, password: str) -> bool:
        """Verify a login attempt.

        The password is verified even when the username is wrong, so a bad
        username and a bad password take the same time to reject and the
        response cannot be used to enumerate usernames.
        """
        user_ok = constant_time_equal(self.username, username or "")
        password_ok = verify_password(password or "", self.password_hash)
        return user_ok and password_ok

    # -- loading ----------------------------------------------------------

    @classmethod
    def from_file(cls, path: Path | str) -> "Credentials":
        path = Path(path)
        try:
            payload = json.loads(path.read_text())
        except FileNotFoundError as exc:
            raise CredentialsMissing(f"no credentials file at {path}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise CredentialsMissing(f"cannot read credentials at {path}: {exc}") from exc

        username = payload.get("username")
        password_hash = payload.get("password_hash")
        if not username or not password_hash:
            raise CredentialsMissing(f"credentials at {path} are incomplete")
        return cls(username=username, password_hash=password_hash)

    @classmethod
    def from_env(cls, env: dict | None = None) -> "Credentials | None":
        """Build credentials from environment variables, or None if unset.

        ``VIDEO_SORTER_PASSWORD_HASH`` is preferred. ``VIDEO_SORTER_PASSWORD``
        is accepted for convenience in a container, and hashed on startup —
        but it leaves the plaintext visible to anything that can read the
        process environment, so the caller warns about it.
        """
        env = os.environ if env is None else env
        username = env.get(ENV_USERNAME)
        if not username:
            return None
        password_hash = env.get(ENV_PASSWORD_HASH)
        if password_hash:
            return cls(username=username, password_hash=password_hash)
        password = env.get(ENV_PASSWORD)
        if password:
            return cls(username=username, password_hash=hash_password(password))
        return None

    @classmethod
    def load(cls, path: Path | str | None = None, env: dict | None = None) -> "Credentials":
        """Environment first, then the credentials file."""
        from_env = cls.from_env(env)
        if from_env is not None:
            return from_env
        return cls.from_file(path or DEFAULT_AUTH_PATH)

    # -- saving -----------------------------------------------------------

    def save(self, path: Path | str) -> Path:
        """Write the credentials file, readable only by its owner."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Create with 0600 from the outset rather than widening then narrowing,
        # so the hash is never briefly world-readable.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(
                {"username": self.username, "password_hash": self.password_hash},
                handle, indent=2,
            )
        os.chmod(path, 0o600)  # In case the file already existed.
        return path


class CredentialsMissing(Exception):
    """No usable credentials were found."""


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

@dataclass
class Session:
    username: str
    csrf_token: str
    expires_at: float


class SessionStore:
    """In-memory sessions. Restarting the server logs everyone out, which for
    a tool like this is a feature rather than a limitation."""

    def __init__(self, ttl_seconds: float = SESSION_TTL_SECONDS, max_sessions: int = 64):
        self.ttl = ttl_seconds
        self.max_sessions = max_sessions
        self._sessions: dict[str, Session] = {}
        self._lock = threading.Lock()

    def create(self, username: str) -> tuple[str, str]:
        """Start a session. Returns ``(session_id, csrf_token)``."""
        session_id = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(24)
        with self._lock:
            self._prune_locked()
            if len(self._sessions) >= self.max_sessions:
                # Drop the oldest rather than refuse a legitimate login.
                oldest = min(self._sessions, key=lambda k: self._sessions[k].expires_at)
                del self._sessions[oldest]
            self._sessions[session_id] = Session(
                username=username, csrf_token=csrf_token,
                expires_at=time.time() + self.ttl,
            )
        return session_id, csrf_token

    def get(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        with self._lock:
            self._prune_locked()
            return self._sessions.get(session_id)

    def validate_csrf(self, session_id: str | None, token: str | None) -> bool:
        session = self.get(session_id)
        if session is None or not token:
            return False
        return constant_time_equal(session.csrf_token, token)

    def revoke(self, session_id: str | None) -> None:
        if not session_id:
            return
        with self._lock:
            self._sessions.pop(session_id, None)

    def _prune_locked(self) -> None:
        now = time.time()
        for key in [k for k, s in self._sessions.items() if s.expires_at <= now]:
            del self._sessions[key]


# ---------------------------------------------------------------------------
# Login throttling
# ---------------------------------------------------------------------------

class LoginThrottle:
    """Lock a client out after repeated failures, to blunt password guessing."""

    def __init__(self, max_failures: int = MAX_FAILURES, lockout: float = LOCKOUT_SECONDS):
        self.max_failures = max_failures
        self.lockout = lockout
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def locked_for(self, client: str) -> float:
        """Seconds remaining in this client's lockout, 0 when not locked."""
        with self._lock:
            recent = self._recent_locked(client)
            if len(recent) < self.max_failures:
                return 0.0
            return max(0.0, recent[-1] + self.lockout - time.time())

    def record_failure(self, client: str) -> None:
        with self._lock:
            recent = self._recent_locked(client)
            recent.append(time.time())
            self._failures[client] = recent

    def record_success(self, client: str) -> None:
        with self._lock:
            self._failures.pop(client, None)

    def _recent_locked(self, client: str) -> list[float]:
        cutoff = time.time() - self.lockout
        recent = [t for t in self._failures.get(client, []) if t > cutoff]
        if recent:
            self._failures[client] = recent
        else:
            # Nothing recent: forget the client rather than keep an empty
            # record for every address that ever reached the login.
            self._failures.pop(client, None)
        return recent


def constant_time_equal(left: str, right: str) -> bool:
    """Compare two strings without leaking where they differ.

    hmac.compare_digest refuses str arguments containing non-ASCII characters
    — it raises rather than returning False — so a username such as "José",
    or any accented character typed into the login form, would crash the
    request. Comparing the UTF-8 bytes accepts every string.
    """
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def parse_cookies(header: str | None) -> dict[str, str]:
    """Parse a Cookie header without pulling in http.cookies' quoting rules."""
    cookies: dict[str, str] = {}
    for part in (header or "").split(";"):
        name, separator, value = part.partition("=")
        if separator:
            cookies[name.strip()] = value.strip()
    return cookies
