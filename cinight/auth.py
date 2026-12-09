from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hmac
import secrets
import time
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Request, Response, status

from cinight.config import Settings, utc_now_iso
from cinight.db import Database


SESSION_COOKIE_NAME = "cinight_session"
SESSION_TTL_DAYS = 30
LOGIN_WINDOW_SECONDS = 900
LOGIN_MAX_FAILURES = 10


@dataclass
class CurrentUser:
    id: int
    jellyfin_user_id: str
    username: str
    is_admin: bool
    csrf_token: str
    session_id: str


class LoginRateLimiter:
    def __init__(self, max_attempts: int = LOGIN_MAX_FAILURES, window_seconds: int = LOGIN_WINDOW_SECONDS) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._failures[key]
        while q and now - q[0] > self.window_seconds:
            q.popleft()
        return q

    def check_allowed(self, key: str) -> bool:
        now = time.monotonic()
        return len(self._prune(key, now)) < self.max_attempts

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        q = self._prune(key, now)
        q.append(now)

    def clear(self, key: str) -> None:
        self._failures.pop(key, None)


def verify_same_origin(request: Request) -> None:
    sec_fetch = request.headers.get("sec-fetch-site")
    if sec_fetch and sec_fetch not in ("same-origin", "none"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-site request blocked")

    origin = request.headers.get("origin")
    if origin:
        parsed_origin = urlparse(origin)
        host = request.headers.get("host", "")
        origin_host = parsed_origin.netloc
        if origin_host and host and origin_host.lower() != host.lower():
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Origin mismatch")


async def create_session(db: Database, user_id: int) -> tuple[str, str]:
    session_id = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(24)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=SESSION_TTL_DAYS)
    async with db.connect() as conn:
        await conn.execute(
            "INSERT INTO sessions(session_id, user_id, csrf_token, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (
                session_id,
                user_id,
                csrf_token,
                now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        await conn.commit()
    return session_id, csrf_token


def set_session_cookie(response: Response, session_id: str, settings: Settings) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_id,
        max_age=SESSION_TTL_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


async def delete_session(db: Database, session_id: str) -> None:
    async with db.connect() as conn:
        await conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        await conn.commit()


async def resolve_session_user(request: Request) -> CurrentUser | None:
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if not session_id:
        return None
    db: Database = request.app.state.db
    now_iso = utc_now_iso()
    async with db.connect() as conn:
        row = await (
            await conn.execute(
                """
                SELECT s.session_id, s.csrf_token, s.expires_at,
                       u.id AS user_id, u.jellyfin_user_id, u.username, u.is_admin, u.is_disabled
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.session_id = ?
                """,
                (session_id,),
            )
        ).fetchone()
        if not row or row["expires_at"] < now_iso or row["is_disabled"] == 1:
            if row:
                await conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
                await conn.commit()
            return None
        return CurrentUser(
            id=row["user_id"],
            jellyfin_user_id=row["jellyfin_user_id"],
            username=row["username"],
            is_admin=bool(row["is_admin"]),
            csrf_token=row["csrf_token"],
            session_id=row["session_id"],
        )


async def require_api_user(request: Request) -> CurrentUser:
    user = await resolve_session_user(request)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return user


async def require_csrf(request: Request, user: CurrentUser = Depends(require_api_user)) -> CurrentUser:
    verify_same_origin(request)
    token = request.headers.get("x-csrf-token")
    if not token:
        content_type = request.headers.get("content-type", "")
        if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
            form = await request.form()
            token = str(form.get("csrf_token", ""))
    if not token or not hmac.compare_digest(token, user.csrf_token):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid CSRF token")
    return user


async def require_admin_user(user: CurrentUser = Depends(require_api_user)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user


async def require_admin_csrf(user: CurrentUser = Depends(require_csrf)) -> CurrentUser:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return user
