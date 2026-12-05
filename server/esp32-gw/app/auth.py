"""Login state for esp32-gw: scrypt passwords, signed session cookies, throttle.

Stdlib only and no aiohttp, so tools/hash_password.py and tools/selftest.py can
import it standalone. A session is stateless: the cookie carries its own expiry
and an HMAC, so rotating GW_SESSION_SECRET is how every session gets revoked.
"""

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Optional
from urllib.parse import urlsplit

SESSION_COOKIE = "gw_sess"
SESSION_TTL_S = 30 * 24 * 3600          # also the cookie's Max-Age
SCRYPT_N, SCRYPT_R, SCRYPT_P = 16384, 8, 1
MAX_FAILURES = 10
FAILURE_WINDOW_S = 15 * 60
FAIL_DELAY_S = 0.5                      # fixed pause on every failed attempt


def b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, salt: bytes = b"") -> str:
    """Format `scrypt$N$r$p$b64salt$b64hash` — the only shape verify accepts."""
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R,
                            p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${b64e(salt)}${b64e(digest)}"


def hash_format_ok(stored: str) -> bool:
    """Cheap boot-time check so a typo cannot leave auth on with no way in."""
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
    except ValueError:
        return False
    return (scheme == "scrypt" and n.isdigit() and r.isdigit() and p.isdigit()
            and bool(salt) and bool(digest))


def verify_password(password: str, stored: str) -> bool:
    """Constant-time compare against the stored hash; any malformed input is a no."""
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        salt_b, want = b64d(salt), b64d(digest)
        got = hashlib.scrypt(password.encode(), salt=salt_b, n=int(n), r=int(r),
                             p=int(p), dklen=len(want))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


def sign_session(secret: str, exp: int) -> str:
    """base64url(payload) "." base64url(HMAC-SHA256(secret, payload))."""
    body = b64e(json.dumps({"v": 1, "exp": int(exp)}, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return body + "." + b64e(sig)


def session_exp(secret: str, cookie: str) -> Optional[int]:
    """Expiry timestamp of a valid cookie, else None (expired counts as absent)."""
    try:
        body, sig = cookie.split(".", 1)
        want = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
        if not hmac.compare_digest(b64d(sig), want):
            return None
        data = json.loads(b64d(body))
        exp = int(data["exp"])
    except (ValueError, KeyError, TypeError):
        return None
    if data.get("v") != 1 or exp <= int(time.time()):
        return None
    return exp


def origin_ok(origin: Optional[str], host: str, behind_tunnel: bool) -> bool:
    """Same-origin POST only.

    Browsers behind the tunnel always send Origin, so a missing one there is a
    cross-site probe; on the bench a curl without Origin is normal and allowed.
    """
    if not origin:
        return not behind_tunnel
    try:
        return urlsplit(origin).netloc.lower() == host.lower()
    except ValueError:
        return False


class Auth:
    """Config plus the in-memory per-IP failure counter.

    `enabled` False means GW_AUTH_PASSWORD_HASH was unset: every handler keeps
    the legacy open-viewer behaviour.
    """

    def __init__(self, email: str = "", password_hash: str = "", secret: str = "") -> None:
        self.email = email
        self.password_hash = password_hash
        self.secret = secret
        self.enabled = bool(password_hash)
        self._failures: dict[str, tuple[int, float]] = {}

    def check(self, email: str, password: str) -> bool:
        # Both halves always run: a wrong email must not skip scrypt, or the
        # response time says which half was wrong.
        email_ok = hmac.compare_digest(email.strip().encode(), self.email.encode())
        password_ok = verify_password(password, self.password_hash)
        return email_ok and password_ok

    def throttled(self, ip: str) -> bool:
        count, start = self._failures.get(ip, (0, 0.0))
        return count >= MAX_FAILURES and time.monotonic() - start <= FAILURE_WINDOW_S

    def note_failure(self, ip: str) -> None:
        now = time.monotonic()
        if len(self._failures) > 512:
            self._failures = {k: v for k, v in self._failures.items()
                              if now - v[1] <= FAILURE_WINDOW_S}
        count, start = self._failures.get(ip, (0, now))
        if now - start > FAILURE_WINDOW_S:
            count, start = 0, now
        self._failures[ip] = (count + 1, start)

    def note_success(self, ip: str) -> None:
        self._failures.pop(ip, None)
