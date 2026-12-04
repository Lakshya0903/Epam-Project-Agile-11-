"""
Database Engine & Session Lifecycle Configuration
Supports PostgreSQL (primary deployment database) and SQLite (optional local dev).
"""

import os
import shutil
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker, declarative_base, Session

from .config import settings

# Backward-compatibility check: migrate legacy farm2market.db to farmcart.db if needed
if settings.database_url.startswith("sqlite"):
    raw_path = settings.database_url.replace("sqlite:///", "")
    if raw_path != ":memory:":
        if not os.path.isabs(raw_path):
            raw_path = os.path.abspath(raw_path)
        if not os.path.exists(raw_path):
            db_dir = os.path.dirname(raw_path)
            legacy_path = os.path.join(db_dir, "farm2market.db")
            if os.path.exists(legacy_path):
                shutil.copy2(legacy_path, raw_path)


def build_engine(database_url: str):
    """Create a SQLAlchemy engine configured appropriately for PostgreSQL or SQLite."""
    is_sqlite = database_url.startswith("sqlite")
    if is_sqlite:
        return create_engine(
            database_url,
            pool_pre_ping=True,
            connect_args={"check_same_thread": False},
        )
    return create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
    )


engine = build_engine(settings.database_url)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


@event.listens_for(Engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    """Enable SQLite foreign key enforcement strictly on SQLite DBAPI connections."""
    if type(dbapi_connection).__module__.startswith("sqlite3"):
        try:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
        except Exception:
            pass


def supports_row_locking(db: Session) -> bool:
    """Return True when the active SQL dialect supports SELECT ... FOR UPDATE."""
    bind = db.get_bind()
    return bind is not None and bind.dialect.name != "sqlite"


def apply_row_lock(query, db: Session, skip_locked: bool = False):
    """Apply SELECT ... FOR UPDATE on dialects that support it (e.g., PostgreSQL)."""
    if supports_row_locking(db):
        return query.with_for_update(skip_locked=skip_locked)
    return query


def get_db():
    """FastAPI database session dependency with safe exception rollback."""
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
