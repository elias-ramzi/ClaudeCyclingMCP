"""Who may use the web app.

One hook, `authorised(request)`, so the backend can change without touching the
routes: today a LAN token, later a GitHub sign-in when the app moves to a server.

Bound to localhost, there is no token: anyone who can reach 127.0.0.1 already
has the database file. Bound to the LAN (`--lan`), every request needs the
token, presented once as `?t=` and then carried by an HttpOnly cookie, because
the home network includes every guest's phone.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from pathlib import Path

from starlette.requests import Request

COOKIE = "cuisine_session"


def token_path() -> Path:
    # Beside the database by default, so a CLAUDE_CYCLING_DB pointing at a
    # scratch copy also gets a scratch token rather than reusing the real one.
    from ..store import db_path

    return db_path().parent / "web-token"


def load_or_create_token(path: Path | None = None) -> str:
    """The LAN token, created on first use with owner-only permissions."""
    target = path or token_path()
    if target.exists():
        token = target.read_text(encoding="utf-8").strip()
        if token:
            return token
    target.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(24)
    # Created 0600 from the start, not chmod-ed after: there is no window in
    # which another local user can read it.
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    return token


def session_value(token: str) -> str:
    """What the cookie carries: a digest of the token, never the token itself."""
    return hmac.new(token.encode(), b"cuisine-session", hashlib.sha256).hexdigest()


def authorised(request: Request, token: str | None) -> bool:
    if token is None:
        return True
    cookie = request.cookies.get(COOKIE, "")
    return hmac.compare_digest(cookie, session_value(token))


def presented_token_ok(request: Request, token: str | None) -> bool:
    if token is None:
        return False
    presented = request.query_params.get("t", "")
    return bool(presented) and hmac.compare_digest(presented, token)
