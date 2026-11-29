from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

from app.core.config import get_settings

_settings = get_settings()

# NullPool: every session opens its own connection and closes it when the session closes, so no
# idle connection is held between requests or scheduled jobs. Neon's docs say long-lived
# connections can keep a compute from scaling to zero; the cost is one connection setup per
# request (same AWS region as Render, tens of milliseconds).
engine = create_engine(
    _settings.database_url,
    poolclass=NullPool,
    pool_pre_ping=True,
    future=True,
    connect_args={"options": "-c timezone=UTC"},
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
