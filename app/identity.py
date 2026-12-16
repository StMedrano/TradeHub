from contextvars import ContextVar
from dataclasses import dataclass

LEGACY_OWNER = "00000000-0000-0000-0000-000000000000"


@dataclass(frozen=True)
class UserIdentity:
    id: str
    email: str
    session_hash: str


current_user: ContextVar[UserIdentity | None] = ContextVar("current_user", default=None)


def owner_id() -> str:
    user = current_user.get()
    return user.id if user else LEGACY_OWNER


def audit_actor(legacy_actor: str) -> str:
    user = current_user.get()
    return user.id if user else legacy_actor
