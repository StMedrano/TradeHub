import asyncio
import base64
import hashlib
import hmac
import secrets
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx2
from fastapi import APIRouter, HTTPException
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import BaseModel, Field
from sqlalchemy import delete

from app.auth.web import digest
from app.config import settings
from app.db import SessionLocal
from app.identity import UserIdentity, current_user
from app.persistence.models import BrokerAuthorization
from app.robinhood.client import connection_lock
from app.robinhood.normalize import mcp_result_to_data
from app.robinhood.read_service import RobinhoodReadService, reset_robinhood_snapshot
from app.robinhood.web_storage import DatabaseOAuthStorage, decrypt, encrypt, remove_connection, save_connection


router = APIRouter(prefix="/api/robinhood/connection")
RESOURCE = "https://agent.robinhood.com/mcp/trading"
AUTHORIZE = "https://robinhood.com/oauth"
REGISTER = "https://agent.robinhood.com/oauth/trading/register"
TOKEN = "https://api.robinhood.com/oauth2/token/"
FLOW_SECONDS = 10 * 60


def web_redirect_uri() -> str:
    uri = settings.robinhood_web_redirect_uri or settings.tradehub_origin + "/robinhood/callback"
    parts = urlsplit(uri)
    if parts.query or parts.fragment or parts.username or parts.password:
        raise RuntimeError("Invalid Robinhood callback URI.")
    if uri == settings.tradehub_origin + "/robinhood/callback":
        return uri
    if parts.scheme == "http" and parts.hostname in {"localhost", "127.0.0.1", "::1"}:
        return uri
    raise RuntimeError("Robinhood callback must use the TradeHub origin or a loopback URL.")


def require_broker() -> None:
    if not settings.robinhood_mcp_enabled or not settings.broker_encryption_key:
        raise HTTPException(503, "Robinhood account linking is unavailable.")
    if settings.robinhood_mcp_url.rstrip("/") != RESOURCE:
        raise HTTPException(503, "Robinhood account linking requires the official Trading MCP endpoint.")


def principal() -> UserIdentity:
    identity = current_user.get()
    if identity is None:
        raise HTTPException(401, "Sign in to connect Robinhood.")
    return identity


@router.get("")
def connection():
    identity = principal()
    with SessionLocal() as db:
        pending = db.get(BrokerAuthorization, identity.id)
        choices = {}
        if (pending and pending.state_hash == "selection" and pending.session_hash == identity.session_hash
                and pending.expires_at > int(time.time())):
            choices = decrypt(pending.encrypted_flow)["accounts"]
    return {
        "accounts": account_choices(choices),
        "available": settings.robinhood_mcp_enabled and bool(settings.broker_encryption_key),
        "connected": DatabaseOAuthStorage().exists(),
    }


@router.post("/start")
async def start_connection():
    require_broker()
    identity = principal()
    uri = web_redirect_uri()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    try:
        async with httpx2.AsyncClient(timeout=12, follow_redirects=False) as client:
            result = await client.post(REGISTER, json={
                "client_name": "TradeHub",
                "redirect_uris": [uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            })
            result.raise_for_status()
            registration = OAuthClientInformationFull.model_validate(result.json())
            if not registration.client_id or [str(url) for url in registration.redirect_uris or []] != [uri]:
                raise ValueError
            if registration.token_endpoint_auth_method not in (None, "none"):
                raise ValueError
    except (httpx2.HTTPError, ValueError) as error:
        raise HTTPException(502, "Robinhood could not start authorization for this callback.") from error

    async with connection_lock():
        store_pending(identity, digest(state), {
            "client": registration.model_dump(mode="json"),
            "verifier": verifier,
            "redirect_uri": uri,
        })
    url = AUTHORIZE + "?" + urlencode({
        "client_id": registration.client_id,
        "response_type": "code",
        "redirect_uri": uri,
        "scope": "internal",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": RESOURCE,
    })
    return {"authorization_url": url, "manual_callback": uri != settings.tradehub_origin + "/robinhood/callback"}


def store_pending(identity: UserIdentity, state_hash: str, flow: dict) -> None:
    with SessionLocal.begin() as db:
        db.merge(BrokerAuthorization(
            owner_id=identity.id, session_hash=identity.session_hash, state_hash=state_hash,
            encrypted_flow=encrypt(flow), expires_at=int(time.time()) + FLOW_SECONDS,
        ))


class Callback(BaseModel):
    callback_url: str = Field(min_length=1, max_length=8192)


def consume_callback(callback_url: str) -> tuple[dict, str]:
    identity = principal()
    received = urlsplit(callback_url)
    params = parse_qs(received.query, max_num_fields=24)
    values = [params.get(name, []) for name in ("code", "state", "iss")]
    code, state, issuer = values
    if len(code) != 1 or len(state) != 1 or issuer not in ([], [RESOURCE]):
        raise ValueError
    with SessionLocal.begin() as db:
        pending = db.get(BrokerAuthorization, identity.id)
        if (pending is None or pending.session_hash != identity.session_hash
                or pending.expires_at <= int(time.time())
                or not hmac.compare_digest(pending.state_hash, digest(state[0]))):
            raise ValueError
        flow = decrypt(pending.encrypted_flow)
        expected = urlsplit(flow["redirect_uri"])
        if received._replace(query="") != expected:
            raise ValueError
        consumed = db.execute(delete(BrokerAuthorization).where(
            BrokerAuthorization.owner_id == identity.id,
            BrokerAuthorization.session_hash == identity.session_hash,
            BrokerAuthorization.state_hash == pending.state_hash,
        )).rowcount
        if consumed != 1:
            raise ValueError
    return flow, code[0]


async def verified_agentic_accounts(token: OAuthToken) -> list[str]:
    async with httpx2.AsyncClient(
        headers={"Authorization": f"Bearer {token.access_token}"}, timeout=15, follow_redirects=False,
    ) as transport_client:
        transport = streamable_http_client(RESOURCE, http_client=transport_client)
        async with Client(transport) as client:
            result = await client.call_tool("get_accounts", {})
    return RobinhoodReadService.agentic_account_numbers(mcp_result_to_data(result))


@router.post("/complete")
async def finish_connection(body: Callback):
    require_broker()
    async with connection_lock():
        return await complete_connection(body.callback_url)


async def complete_connection(callback_url: str):
    try:
        flow, code = consume_callback(callback_url)
    except ValueError as error:
        raise HTTPException(400, "This Robinhood callback is invalid or expired. Start a new connection.") from error

    try:
        registration = OAuthClientInformationFull.model_validate(flow["client"])
        async with asyncio.timeout(35):
            async with httpx2.AsyncClient(timeout=12, follow_redirects=False) as client:
                response = await client.post(TOKEN, data={
                    "grant_type": "authorization_code",
                    "client_id": registration.client_id,
                    "redirect_uri": flow["redirect_uri"],
                    "code": code,
                    "code_verifier": flow["verifier"],
                    "resource": RESOURCE,
                })
                response.raise_for_status()
                tokens = OAuthToken.model_validate(response.json())
            accounts = await verified_agentic_accounts(tokens)
    except (httpx2.HTTPError, ValueError, TimeoutError, ExceptionGroup) as error:
        raise HTTPException(502, "Robinhood authorization could not be verified. Start a new connection.") from error
    if not accounts:
        raise HTTPException(409, "Robinhood did not return an authorized Agentic account.")
    if len(accounts) == 1:
        save_connection(registration, tokens, accounts[0])
        reset_robinhood_snapshot()
        return {"connected": True}

    choices = {secrets.token_urlsafe(16): number for number in accounts}
    store_pending(principal(), "selection", {
        "client": registration.model_dump(mode="json"),
        "tokens": tokens.model_dump(mode="json"),
        "accounts": choices,
    })
    return {"accounts": account_choices(choices)}


def account_choices(choices: dict[str, str]) -> list[dict[str, str]]:
    return [
        {"id": key, "label": f"Agentic account {index} · ••••{number[-4:]}"}
        for index, (key, number) in enumerate(choices.items(), start=1)
    ]


class AccountChoice(BaseModel):
    id: str = Field(min_length=1, max_length=100)


@router.post("/select")
async def select_account(choice: AccountChoice):
    require_broker()
    identity = principal()
    async with connection_lock():
        with SessionLocal.begin() as db:
            pending = db.get(BrokerAuthorization, identity.id, with_for_update=True)
            if (pending is None or pending.state_hash != "selection" or pending.session_hash != identity.session_hash
                    or pending.expires_at <= int(time.time())):
                raise HTTPException(409, "Start a new Robinhood connection.")
            flow = decrypt(pending.encrypted_flow)
            account_number = flow["accounts"].get(choice.id)
            if not account_number:
                raise HTTPException(400, "Choose one of the authorized accounts.")
            db.delete(pending)
        save_connection(
            OAuthClientInformationFull.model_validate(flow["client"]),
            OAuthToken.model_validate(flow["tokens"]), account_number,
        )
        reset_robinhood_snapshot()
    return {"connected": True}


@router.delete("")
async def disconnect():
    principal()
    async with connection_lock():
        remove_connection()
        reset_robinhood_snapshot()
    return {"connected": False}
