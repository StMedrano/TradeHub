from sqlalchemy import MetaData, String, create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker, with_loader_criteria

from app.config import settings
from app.identity import LEGACY_OWNER, owner_id


connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, pool_pre_ping=True, connect_args=connect_args)


class Base(DeclarativeBase):
    metadata = MetaData(schema=settings.database_schema)


class Owned:
    owner_id: Mapped[str] = mapped_column(String(36), default=LEGACY_OWNER, index=True)


class WorkspaceSession(Session):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.workspace_owner = owner_id()

    def get(self, entity, ident, **kwargs):
        if isinstance(entity, type) and issubclass(entity, Owned):
            kwargs["populate_existing"] = True
        result = super().get(entity, ident, **kwargs)
        if isinstance(result, Owned) and result.owner_id != self.workspace_owner:
            return None
        return result


@event.listens_for(WorkspaceSession, "do_orm_execute")
def scope_workspace_queries(state):
    if state.is_select or state.is_update or state.is_delete:
        owner = state.session.workspace_owner
        state.statement = state.statement.options(
            with_loader_criteria(Owned, lambda row: row.owner_id == owner, include_aliases=True)
        )


@event.listens_for(WorkspaceSession, "before_flush")
def enforce_workspace_writes(session, _context, _instances):
    for row in session.new:
        if isinstance(row, Owned):
            if row.owner_id and row.owner_id != session.workspace_owner:
                raise ValueError("Workspace ownership mismatch.")
            row.owner_id = session.workspace_owner
    for row in session.dirty | session.deleted:
        if isinstance(row, Owned) and (
            row.owner_id != session.workspace_owner or inspect(row).attrs.owner_id.history.has_changes()
        ):
            raise ValueError("Workspace ownership mismatch.")


@event.listens_for(WorkspaceSession, "after_begin")
def apply_postgres_workspace(session, _transaction, connection):
    if connection.dialect.name == "postgresql":
        connection.execute(
            text("SELECT set_config('tradehub.owner_id', :owner, true)"),
            {"owner": session.workspace_owner},
        )


SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, class_=WorkspaceSession)


def init_db() -> None:
    from app.persistence import models  # noqa: F401
    if settings.database_auto_create:
        Base.metadata.create_all(bind=engine)
        return

    with engine.connect() as connection:
        for table in Base.metadata.sorted_tables:
            connection.execute(table.select().limit(0))
