import json
import time
from uuid import uuid4

from cryptography.fernet import Fernet
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from sqlalchemy import delete

from app.config import settings
from app.db import SessionLocal
from app.identity import owner_id
from app.persistence.models import BrokerAuthorization, BrokerConnection


def encrypt(data: dict) -> str:
    cipher = Fernet(settings.broker_encryption_key.encode("ascii"))
    return cipher.encrypt(json.dumps(data).encode()).decode()


def decrypt(value: str) -> dict:
    cipher = Fernet(settings.broker_encryption_key.encode("ascii"))
    return json.loads(cipher.decrypt(value.encode()))


class DatabaseOAuthStorage:
    def __init__(self):
        self.owner = owner_id()
        self.connection_id: str | None = None

    def exists(self) -> bool:
        with SessionLocal() as db:
            row = db.get(BrokerConnection, self.owner)
            if row is None:
                return False
            self.connection_id = row.connection_id
            return True

    def _read(self) -> dict:
        with SessionLocal() as db:
            row = db.get(BrokerConnection, self.owner)
            if row is None or (self.connection_id and row.connection_id != self.connection_id):
                return {}
            self.connection_id = row.connection_id
            return decrypt(row.encrypted_credentials)

    async def get_tokens(self) -> OAuthToken | None:
        data = self._read()
        if not data:
            return None
        raw = data["tokens"]
        if data.get("expires_at") is not None:
            raw["expires_in"] = max(0, data["expires_at"] - int(time.time()))
        return OAuthToken.model_validate(raw)

    async def set_tokens(self, tokens: OAuthToken) -> None:
        with SessionLocal.begin() as db:
            row = db.get(BrokerConnection, self.owner, with_for_update=True)
            if row is None or row.connection_id != self.connection_id:
                raise RuntimeError("Robinhood connection changed. Retry your request.")
            data = decrypt(row.encrypted_credentials)
            raw = tokens.model_dump(mode="json")
            if not raw["refresh_token"]:
                raw["refresh_token"] = data["tokens"].get("refresh_token")
            data["tokens"] = raw
            data["expires_at"] = _expiry(tokens)
            row.encrypted_credentials = encrypt(data)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        data = self._read()
        return OAuthClientInformationFull.model_validate(data["client"]) if data else None

    async def set_client_info(self, _client_info: OAuthClientInformationFull) -> None:
        raise RuntimeError("Reconnect Robinhood from your account settings.")

    def account_number(self) -> str | None:
        return self._read().get("account_number")


def _expiry(tokens: OAuthToken) -> int | None:
    return int(time.time()) + tokens.expires_in if tokens.expires_in is not None else None


def save_connection(client: OAuthClientInformationFull, tokens: OAuthToken, account_number: str):
    with SessionLocal.begin() as db:
        db.merge(BrokerConnection(
            owner_id=owner_id(), connection_id=str(uuid4()),
            encrypted_credentials=encrypt({
                "client": client.model_dump(mode="json"),
                "tokens": tokens.model_dump(mode="json"),
                "expires_at": _expiry(tokens),
                "account_number": account_number,
            }),
        ))


def remove_connection():
    with SessionLocal.begin() as db:
        db.execute(delete(BrokerAuthorization))
        db.execute(delete(BrokerConnection))
