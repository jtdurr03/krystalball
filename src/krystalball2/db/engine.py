# src/krystalball2/db/engine.py
"""
SQLAlchemy engine/session helpers for KrystalBall2 (SQLite).

- SQLite file path comes from AppConfig.paths.db_path
- Enables foreign keys + WAL mode (better safety/concurrency)
- Provides init_db() to create tables
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from krystalball2.config import AppConfig
from krystalball2.db.models import Base


def _sqlite_url(db_path: Path) -> str:
    # sqlite URI wants forward slashes; Path.as_posix() yields D:/... on Windows.
    p = db_path.resolve()
    return f"sqlite+pysqlite:///{p.as_posix()}"


def create_engine_from_config(cfg: AppConfig) -> Engine:
    cfg.ensure_dirs()
    url = _sqlite_url(cfg.paths.db_path)

    engine = sa.create_engine(
        url,
        future=True,
        pool_pre_ping=True,
        connect_args={"check_same_thread": False},
    )

    _apply_sqlite_pragmas(engine)
    return engine


def _apply_sqlite_pragmas(engine: Engine) -> None:
    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_connection, connection_record) -> None:  # pragma: no cover
        # These pragmas execute per-connection.
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON;")
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA temp_store=MEMORY;")
        finally:
            cursor.close()


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
        future=True,
        class_=Session,
    )


def init_db(cfg: AppConfig, engine: Optional[Engine] = None) -> Engine:
    """
    Create all tables if they don't exist.
    Returns the engine used.
    """
    if engine is None:
        engine = create_engine_from_config(cfg)

    # Ensure parent directory exists (especially important on fresh installs)
    cfg.paths.db_path.parent.mkdir(parents=True, exist_ok=True)

    Base.metadata.create_all(engine)
    return engine


@contextmanager
def session_scope(session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """
    Context manager that commits on success and rolls back on exceptions.
    """
    session = session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
