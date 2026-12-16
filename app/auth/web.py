import base64
import hashlib
import json
import secrets
import time
from urllib.parse import urlsplit
from uuid import UUID

import httpx2
from cryptography.fernet import Fernet
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete

from app.config import settings
from app.db import SessionLocal
from app.identity import LEGACY_OWNER, UserIdentity, current_user
from app.persistence.models import BrowserSession


router = APIRouter(prefix="/api/auth")
SESSION_SECONDS = 8 * 60 * 60


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def secure_origin() -> bool:
    return urlsplit(settings.tradehub_origin).scheme == "https"


def cookie_name() -> str:
    return "__Host-tradehub" if secure_origin() else "tradehub_local"


def validate_web_settings() -> None:
    origin = urlsplit(settings.tradehub_origin)
    loopback = origin.hostname in {"localhost", "127.0.0.1", "::1"}
    if not origin.hostname or origin.username or origin.password or origin.query or origin.fragment or origin.path:
        raise RuntimeError("TRADEHUB_ORIGIN must be the exact browser origin, without a trailing slash.")
    if origin.scheme != "https" and not (origin.scheme == "http" and loopback):
        raise RuntimeError("TradeHub sign-in requires HTTPS outside localhost.")
    if bool(settings.supabase_url) != bool(settings.supabase_publishable_key):
        raise RuntimeError("Set both SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY.")
    if settings.supabase_url:
        auth_url = urlsplit(settings.supabase_url)
        if (not auth_url.hostname or auth_url.scheme not in {"https", "http"}
                or auth_url.username or auth_url.password or auth_url.query or auth_url.fragment):
            raise RuntimeError("Set SUPABASE_URL to the Supabase API origin.")
        if auth_url.scheme != "https" and settings.app_env == "production" and auth_url.hostname not in {
            "localhost", "127.0.0.1", "::1",
        }:
            raise RuntimeError("Production sign-in requires HTTPS to Supabase Auth.")
        key = settings.supabase_publishable_key
        if key.startswith("sb_secret_") or _key_role(key) == "service_role":
            raise RuntimeError("Use a Supabase publishable or anon key for sign-in.")
    if settings.broker_encryption_key:
        try:
            Fernet(settings.broker_encryption_key.encode("ascii"))
        except (ValueError, UnicodeError) as error:
            raise RuntimeError("BROKER_ENCRYPTION_KEY must be a Fernet key.") from error


def _key_role(key: str) -> str | None:
    try:
        _, payload, _ = key.split(".")
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return claims.get("role") if isinstance(claims, dict) else None
    except (ValueError, UnicodeError):
        return None


def get_identity(request: Request) -> UserIdentity | None:
    token = request.cookies.get(cookie_name())
    if not token or len(token) != 43:
        return None
    with SessionLocal() as db:
        row = db.get(BrowserSession, digest(token))
        if row is None or row.expires_at <= int(time.time()):
            return None
        return UserIdentity(row.user_id, row.email, row.token_hash)


class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=256)


async def auth_request(path: str, credentials: Credentials) -> dict:
    if not settings.supabase_url or not settings.supabase_publishable_key:
        raise HTTPException(503, "TradeHub sign-in has not been configured.")
    url = f"{settings.supabase_url.rstrip('/')}/auth/v1/{path}"
    headers = {"apikey": settings.supabase_publishable_key}
    try:
        async with httpx2.AsyncClient(timeout=12, follow_redirects=False) as client:
            result = await client.post(url, headers=headers, json={
                "email": credentials.email.strip(),
                "password": credentials.password,
            })
        if result.status_code == 429:
            raise HTTPException(429, "Too many attempts. Try again later.")
        if result.status_code >= 500:
            raise HTTPException(503, "Sign-in service unavailable.")
        if result.is_error:
            raise HTTPException(400, "Sign-in failed. Check your credentials and email confirmation.")
        return result.json()
    except (httpx2.HTTPError, ValueError) as error:
        raise HTTPException(503, "Sign-in service unavailable.") from error


def create_session(request: Request, response: Response, provider_user: dict) -> dict:
    try:
        user_id = str(UUID(provider_user["id"]))
        email = provider_user["email"]
        if user_id == LEGACY_OWNER or not isinstance(email, str) or not email or len(email) > 320:
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise HTTPException(502, "Sign-in returned an invalid account.") from error
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with SessionLocal.begin() as db:
        db.execute(delete(BrowserSession).where(BrowserSession.expires_at <= now))
        old_token = request.cookies.get(cookie_name())
        if old_token and len(old_token) == 43:
            db.execute(delete(BrowserSession).where(BrowserSession.token_hash == digest(old_token)))
        db.add(BrowserSession(
            token_hash=digest(token), user_id=user_id, email=email,
            expires_at=now + SESSION_SECONDS,
        ))
    response.set_cookie(cookie_name(), token, max_age=SESSION_SECONDS,
                        secure=secure_origin(), httponly=True, samesite="lax", path="/")
    return {"user": {"id": user_id, "email": email}, "allow_signup": settings.allow_signup}


@router.get("/session")
def session_state():
    user = current_user.get()
    return {
        "user": {"id": user.id, "email": user.email} if user else None,
        "allow_signup": settings.allow_signup and bool(settings.supabase_url),
        "legacy": settings.legacy_single_user,
        "configured": bool(settings.supabase_url and settings.supabase_publishable_key),
    }


@router.post("/login")
async def login(credentials: Credentials, request: Request, response: Response):
    result = await auth_request("token?grant_type=password", credentials)
    if not result.get("access_token") or not isinstance(result.get("user"), dict):
        raise HTTPException(502, "Sign-in returned an invalid session.")
    return create_session(request, response, result["user"])


@router.post("/signup")
async def signup(credentials: Credentials, request: Request, response: Response):
    if not settings.allow_signup:
        raise HTTPException(403, "Registration is closed.")
    if len(credentials.password) < 8:
        raise HTTPException(400, "Use a password with at least eight characters.")
    result = await auth_request("signup", credentials)
    if result.get("access_token") and isinstance(result.get("user"), dict):
        return create_session(request, response, result["user"])
    return {"user": None, "confirmation_required": True}


@router.post("/logout")
def logout(response: Response):
    user = current_user.get()
    if user:
        with SessionLocal.begin() as db:
            db.execute(delete(BrowserSession).where(BrowserSession.token_hash == user.session_hash))
    response.delete_cookie(cookie_name(), secure=secure_origin(), httponly=True, samesite="lax", path="/")
    return {"user": None}
