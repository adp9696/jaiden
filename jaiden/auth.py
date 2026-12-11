"""Accounts for saas mode: argon2 passwords, cookie sessions, CSRF origin checks, rate limits, reset emails."""
from __future__ import annotations

import hashlib
import logging
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from typing import Any

import httpx
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import HTTPException, Request, Response

from jaiden import config
from jaiden.store import db

log = logging.getLogger("jaiden.auth")
COOKIE = "jaiden_session"
SESSION_SECONDS = 30 * 24 * 3600
RESET_SECONDS = 3600
MIN_PASSWORD = 10
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_hasher = PasswordHasher()
# A real hash to verify against when the email doesn't exist, so login timing doesn't reveal accounts.
_DUMMY_HASH = _hasher.hash("not-a-real-password-" + secrets.token_hex(8))


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


# ------------------------------------------------------------------ rate limiting
DISPOSABLE_DOMAINS = {
    "mailinator.com", "guerrillamail.com", "guerrillamail.net", "10minutemail.com", "10minutemail.net", "tempmail.com",
    "temp-mail.org", "trashmail.com", "yopmail.com", "sharklasers.com", "getnada.com", "dispostable.com", "maildrop.cc",
    "throwawaymail.com", "fakeinbox.com", "mailnesia.com", "mintemail.com", "tempr.email", "moakt.com", "emailondeck.com",
}


class RateLimiter:
    """In-memory sliding window: at most `limit` hits per `window` seconds per key (one server process)."""

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque[float]] = defaultdict(deque)
        self.lock = threading.Lock()

    def hit(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            q = self.hits[key]
            while q and q[0] < now - self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def reset(self) -> None:
        with self.lock:
            self.hits.clear()


login_limiter = RateLimiter(10, 15 * 60)    # per IP and per email
signup_limiter = RateLimiter(5, 24 * 60 * 60)   # per IP per day (free accounts cost real money to serve)
waitlist_limiter = RateLimiter(8, 60 * 60)   # per IP per hour
reset_limiter = RateLimiter(5, 60 * 60)     # per IP and per email


def client_ip(request: Request) -> str:
    # The last X-Forwarded-For entry is the one our host's proxy added; earlier ones can be forged by the client.
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[-1].strip() if fwd else (request.client.host if request.client else "?")


def _limit(limiter: RateLimiter, *keys: str) -> None:
    if not all(limiter.hit(k) for k in keys if k):
        raise HTTPException(429, "Too many attempts. Please wait a few minutes and try again.")


# ------------------------------------------------------------------ CSRF
def check_origin(request: Request) -> None:
    """Reject cross-site state-changing requests. Cookies are SameSite=Lax too; this is the second layer."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    origin = request.headers.get("origin") or ""
    if not origin:
        ref = request.headers.get("referer") or ""
        origin = "/".join(ref.split("/")[:3]) if ref else ""
    allowed = {config.APP_URL, str(request.base_url).rstrip("/")}
    if origin not in allowed:
        raise HTTPException(403, "Request blocked: it didn't come from Jaiden's own pages.")


# ------------------------------------------------------------------ sessions
def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="lax",
                        secure=config.APP_URL.startswith("https://"), path="/")


def start_session(response: Response, user_id: str) -> None:
    token = secrets.token_urlsafe(32)
    db.add_auth_session(_sha(token), user_id, time.time() + SESSION_SECONDS)
    _set_cookie(response, token)


def end_session(request: Request, response: Response) -> None:
    token = request.cookies.get(COOKIE)
    if token:
        db.delete_auth_session(_sha(token))
    response.delete_cookie(COOKIE, path="/")


def user_from_request(request: Request) -> dict[str, Any] | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    h = _sha(token)
    s = db.get_auth_session(h)
    if not s or s["expires_at"] < time.time():
        if s:
            db.delete_auth_session(h)
        return None
    if s["expires_at"] - time.time() < SESSION_SECONDS - 24 * 3600:  # slide at most once a day
        db.touch_auth_session(h, time.time() + SESSION_SECONDS)
    return db.get_user(s["user_id"])


# ------------------------------------------------------------------ accounts
def _check_password(pw: str) -> None:
    if len(pw or "") < MIN_PASSWORD:
        raise HTTPException(400, f"Use a password of at least {MIN_PASSWORD} characters.")
    if len(pw) > 256:
        raise HTTPException(400, "That password is too long.")


def signup(request: Request, response: Response, email: str, password: str, age_ok: bool) -> dict[str, Any]:
    _limit(signup_limiter, client_ip(request))
    email = normalize_email(email)
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "Enter a valid email address.")
    if not age_ok:
        raise HTTPException(400, "You must be 21 or older and accept the Terms to use Jaiden.")
    if email.rsplit("@", 1)[-1] in DISPOSABLE_DOMAINS:
        raise HTTPException(400, "Please sign up with a permanent email address.")
    _check_password(password)
    if db.get_user_by_email(email):
        raise HTTPException(409, "An account with that email already exists. Try logging in.")
    user = db.create_user(uuid.uuid4().hex, email, _hasher.hash(password), is_admin=email in config.ADMIN_EMAILS)
    start_session(response, user["id"])
    return user


def login(request: Request, response: Response, email: str, password: str) -> dict[str, Any]:
    email = normalize_email(email)
    _limit(login_limiter, client_ip(request), email)
    user = db.get_user_by_email(email)
    try:
        _hasher.verify(user["password_hash"] if user else _DUMMY_HASH, password or "")
        ok = user is not None
    except (VerificationError, InvalidHashError):
        ok = False
    if not ok:
        raise HTTPException(401, "That email and password don't match.")
    if _hasher.check_needs_rehash(user["password_hash"]):
        db.update_user(user["id"], password_hash=_hasher.hash(password))
    if email in config.ADMIN_EMAILS and not user["is_admin"]:
        user = db.update_user(user["id"], is_admin=1)
    start_session(response, user["id"])
    return user


def request_reset(request: Request, email: str) -> None:
    """Always succeeds from the caller's view, so it can't be used to discover which emails have accounts."""
    email = normalize_email(email)
    _limit(reset_limiter, client_ip(request), email)
    user = db.get_user_by_email(email)
    if not user:
        return
    token = secrets.token_urlsafe(32)
    db.add_password_reset(_sha(token), user["id"], time.time() + RESET_SECONDS)
    link = f"{config.APP_URL}/login#reset={token}"
    send_email(email, "Reset your Jaiden password",
               f"<p>Someone asked to reset the password for your Jaiden account.</p>"
               f"<p><a href=\"{link}\">Choose a new password</a> (this link works once, for one hour).</p>"
               f"<p>If this wasn't you, you can ignore this email.</p>",
               fallback_note=f"password reset link for {email}: {link}")


def reset_password(response: Response, token: str, password: str) -> dict[str, Any]:
    _check_password(password)
    user_id = db.use_password_reset(_sha(token or ""))
    if not user_id:
        raise HTTPException(400, "That reset link is invalid or has expired. Request a new one.")
    db.update_user(user_id, password_hash=_hasher.hash(password))
    db.delete_user_sessions(user_id)  # sign out everywhere else
    start_session(response, user_id)
    return db.get_user(user_id)  # type: ignore[return-value]


def send_email(to: str, subject: str, html: str, fallback_note: str = "") -> bool:
    if not config.RESEND_API_KEY:
        log.warning("RESEND_API_KEY not set; not emailing. %s", fallback_note)
        return False
    try:
        r = httpx.post("https://api.resend.com/emails", timeout=15,
                       headers={"Authorization": f"Bearer {config.RESEND_API_KEY}"},
                       json={"from": config.EMAIL_FROM, "to": [to], "subject": subject, "html": html})
        r.raise_for_status()
        return True
    except httpx.HTTPError as e:
        log.error("email to %s failed: %s", to, e)
        return False


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {"id": user["id"], "email": user["email"], "is_admin": bool(user.get("is_admin"))}
