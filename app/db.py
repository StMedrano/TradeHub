from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from app.config import settings

connect_args = {"check_same_thread": False} if settings.database_url.startswith("sqlite") else {}
engine = create_engine(settings.database_url, pool_pre_ping=True, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

class Base(DeclarativeBase):
    metadata = MetaData(schema=settings.database_schema)

def init_db() -> None:
    from app.persistence import models  # noqa: F401
    if settings.database_auto_create:
        Base.metadata.create_all(bind=engine)
        return

    with engine.connect() as connection:
        for table in Base.metadata.sorted_tables:
            connection.execute(table.select().limit(0))
