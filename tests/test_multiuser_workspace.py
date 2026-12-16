import asyncio
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx2
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from mcp.shared.auth import OAuthToken

from app.auth import web as auth
from app.config import settings
from app.db import SessionLocal
from app.identity import UserIdentity, current_user
from app.main import app
from app.persistence.models import BrokerConnection, MarketScanRun, TradeProposal, UnderlyingPause
from app.robinhood import web as broker
from app.robinhood.client import RobinhoodTradingMCP
from app.robinhood.read_service import RobinhoodSnapshot, account_read_service, reset_robinhood_snapshot
from app.robinhood.web_storage import DatabaseOAuthStorage


ORIGIN = "http://localhost:8787"


@pytest.fixture
def users(monkeypatch):
    alice, bob = (UserIdentity(str(uuid4()), name + "@example.test", "") for name in ("alice", "bob"))
    identities = {account.email: account for account in (alice, bob)}
    monkeypatch.setattr(settings, "legacy_single_user", False)
    monkeypatch.setattr(settings, "tradehub_origin", ORIGIN)
    monkeypatch.setattr(settings, "supabase_url", "https://auth.example.test")
    monkeypatch.setattr(settings, "supabase_publishable_key", "test-publishable-key")
    monkeypatch.setattr(settings, "robinhood_mcp_enabled", True)
    monkeypatch.setattr(settings, "broker_encryption_key", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "robinhood_web_redirect_uri", "")

    async def authenticate(path, credentials):
        assert path == "token?grant_type=password"
        assert credentials.password == "test-password"
        identity = identities[credentials.email]
        return {"access_token": "supabase-fixture", "user": {"id": identity.id, "email": identity.email}}

    monkeypatch.setattr(auth, "auth_request", authenticate)
    return alice, bob


def login(client, identity):
    return client.post("/api/auth/login", json={"email": identity.email, "password": "test-password"},
                       headers={"Origin": ORIGIN})


def seed_workspace(identity, name, equity):
    ctx = current_user.set(identity)
    try:
        with SessionLocal.begin() as db:
            db.add(TradeProposal(
                id=name, underlying="TEST", strategy="cash_secured_put", contracts=1,
                known_max_loss=20, status="pending_approval",
            ))
            db.add(UnderlyingPause(symbol="TEST", reason=name))
            db.add(MarketScanRun(id=name, status="queued", risk_capital_mode="simulation", risk_equity=10000))
        account_read_service().snapshot = RobinhoodSnapshot(connection_state="connected", equity=equity)
    finally:
        current_user.reset(ctx)


def test_signin_is_required_and_workspace_reads_and_writes_are_isolated(users):
    alice, bob = users
    alice_id, bob_id = "alice-" + alice.id, "bob-" + bob.id
    with TestClient(app, base_url=ORIGIN) as first, TestClient(app, base_url=ORIGIN) as second:
        assert first.get("/api/auth/session").json()["user"] is None
        assert first.get("/api/health").status_code == 200
        assert first.get("/api/dashboard/summary").status_code == 401
        assert first.get("/api/robinhood/connection").status_code == 401
        assert first.post("/api/auth/login", json={}).status_code == 403
        assert login(first, alice).json()["user"]["id"] == alice.id
        assert login(second, bob).json()["user"]["id"] == bob.id
        seed_workspace(alice, alice_id, 1234)
        seed_workspace(bob, bob_id, 8901)
        assert [item["id"] for item in first.get("/api/approvals").json()] == [alice_id]
        assert [item["id"] for item in second.get("/api/approvals").json()] == [bob_id]
        assert first.get("/api/market-scanner/runs/" + bob_id).status_code == 404
        assert first.get("/api/pauses").json()[0]["reason"] == alice_id
        assert second.get("/api/pauses").json()[0]["reason"] == bob_id
        assert first.get("/api/dashboard/summary").json()["equity"] == 1234
        assert second.get("/api/dashboard/summary").json()["equity"] == 8901

        assert first.post("/api/approvals/" + alice_id + "/approve", json={"actor": "spoofed"}).status_code == 403
        headers = {"Origin": ORIGIN}
        assert first.post("/api/approvals/" + bob_id + "/approve", headers=headers,
                          json={"actor": "spoofed"}).status_code == 404
        assert first.post("/api/approvals/" + alice_id + "/approve", headers=headers,
                          json={"actor": "spoofed"}).status_code == 200
        activity = first.get("/api/activity").json()
        assert alice.id in activity[0]["message"] and "spoofed" not in activity[0]["message"]
        assert second.get("/api/activity").json() == []
        assert first.post("/api/auth/logout", headers=headers).status_code == 200
        assert first.get("/api/approvals").status_code == 401
        assert second.get("/api/approvals").status_code == 200


def test_oauth_is_bound_to_user_and_browser_and_keeps_tokens_private(users, monkeypatch):
    alice, bob = users
    token_codes = []

    def responder(request):
        if str(request.url) == broker.REGISTER:
            import json
            body = json.loads(request.content)
            assert body["grant_types"] == ["authorization_code", "refresh_token"]
            return httpx2.Response(201, json={**body, "client_id": "registered-client"})
        assert str(request.url) == broker.TOKEN
        fields = parse_qs(request.content.decode())
        assert fields["resource"] == [broker.RESOURCE]
        challenge = fields["code_verifier"][0]
        assert len(challenge) >= 43
        token_codes.append(fields["code"][0])
        return httpx2.Response(200, json={
            "access_token": "secret-" + fields["code"][0],
            "refresh_token": "refresh-" + fields["code"][0],
            "expires_in": 600,
        })

    client_class = httpx2.AsyncClient
    monkeypatch.setattr(broker.httpx2, "AsyncClient", lambda **kwargs: client_class(
        transport=httpx2.MockTransport(responder), **kwargs,
    ))

    async def verify(token):
        if token.access_token == "secret-alice":
            return ["ALICE-ACCOUNT-0123", "ALICE-ACCOUNT-0456"]
        return ["BOB-ACCOUNT-0789"]

    monkeypatch.setattr(broker, "verified_agentic_accounts", verify)

    async def broker_read(_self, name, args):
        identity = current_user.get()
        account = "ALICE-ACCOUNT-0456" if identity.id == alice.id else "BOB-ACCOUNT-0789"
        if name == "get_accounts":
            return {"accounts": [
                {"account_number": "PERSONAL", "agentic_allowed": False},
                {"account_number": "ALICE-ACCOUNT-0123", "agentic_allowed": identity.id == alice.id},
                {"account_number": account, "agentic_allowed": True},
            ]}
        assert args["account_number"] == account
        if name == "get_portfolio":
            total = "4567" if identity.id == alice.id else "9876"
            return {"data": {"equity_value": "1", "total_value": total, "buying_power": {"buying_power": "234"}}}
        if name.endswith("positions"):
            return {"positions": []}
        return {"orders": []}

    async def catalog(_self):
        return {}

    monkeypatch.setattr(RobinhoodTradingMCP, "call", broker_read)
    monkeypatch.setattr(RobinhoodTradingMCP, "tool_catalog", catalog)
    headers = {"Origin": ORIGIN}
    with TestClient(app, base_url=ORIGIN) as first, TestClient(app, base_url=ORIGIN) as second:
        assert login(first, alice).status_code == 200
        assert login(second, bob).status_code == 200

        def start(client, code):
            connected = client.post("/api/robinhood/connection/start", headers=headers)
            assert connected.status_code == 200, connected.text
            oauth = parse_qs(urlsplit(connected.json()["authorization_url"]).query)
            assert oauth["code_challenge_method"] == ["S256"]
            callback = oauth["redirect_uri"][0] + "?" + urlencode({
                "code": code, "state": oauth["state"][0], "iss": broker.RESOURCE,
            })
            return {"callback_url": callback}

        complete = "/api/robinhood/connection/complete"
        alice_callback = start(first, "alice")
        bob_callback = start(second, "bob")
        assert second.post(complete, headers=headers, json=alice_callback).status_code == 400
        assert first.post(complete, headers=headers, json={"callback_url": alice_callback["callback_url"].replace(
            ORIGIN, "http://unexpected.example.test"
        )}).status_code == 400
        response = first.post(complete, headers=headers, json=alice_callback)
        assert response.status_code == 200, response.text
        assert "secret-alice" not in response.text and "ALICE-ACCOUNT" not in response.text
        choices = response.json()["accounts"]
        assert len(choices) == 2
        selection = "/api/robinhood/connection/select"
        assert second.post(selection, headers=headers, json={"id": choices[1]["id"]}).status_code == 409
        assert first.post(selection, headers=headers, json={"id": choices[1]["id"]}).json() == {"connected": True}
        assert first.post(complete, headers=headers, json=alice_callback).status_code == 400
        assert second.post(complete, headers=headers, json=bob_callback).json() == {"connected": True}
        assert token_codes == ["alice", "bob"]
        sync = "/api/robinhood/sync"
        assert first.post(sync, headers=headers).json()["connection_state"] == "connected"
        assert second.post(sync, headers=headers).json()["connection_state"] == "connected"
        assert first.get("/api/dashboard/summary").json()["equity"] == 4567
        assert second.get("/api/dashboard/summary").json()["equity"] == 9876

        for identity, expected in [(alice, "ALICE-ACCOUNT-0456"), (bob, "BOB-ACCOUNT-0789")]:
            ctx = current_user.set(identity)
            try:
                storage = DatabaseOAuthStorage()
                assert storage.account_number() == expected
                if identity == alice:
                    asyncio.run(storage.set_tokens(OAuthToken(access_token="rotated", expires_in=300)))
                    tokens = asyncio.run(storage.get_tokens())
                    assert tokens.access_token == "rotated" and tokens.refresh_token == "refresh-alice"
                else:
                    assert asyncio.run(storage.get_tokens()).access_token == "secret-bob"
                with SessionLocal() as db:
                    row = db.get(BrokerConnection, identity.id)
                    assert expected not in row.encrypted_credentials
                    assert "refresh-" not in row.encrypted_credentials
            finally:
                reset_robinhood_snapshot()
                current_user.reset(ctx)
        assert first.delete("/api/robinhood/connection", headers=headers).json() == {"connected": False}
        assert second.get("/api/robinhood/connection").json()["connected"] is True
