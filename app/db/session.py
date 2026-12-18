

"""
app/db/session.py
-----------------
Async SQLAlchemy engine and session factory.

All database access goes through get_db() or get_db_context().
"""

from contextlib import asynccontextmanager
from typing import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


# ── Database connection ───────────────────────────────────────────────────

connect_args = {}

if settings.DATABASE_SSL:
    connect_args["ssl"] = "require"

engine = create_async_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    echo=settings.APP_DEBUG,
    pool_size=settings.DATABASE_POOL_SIZE,
    max_overflow=settings.DATABASE_MAX_OVERFLOW,
    pool_timeout=settings.DATABASE_POOL_TIMEOUT,
    pool_pre_ping=True,
)


# ── Session factory ────────────────────────────────────────────────────────

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
    autocommit=False,
)


# ── FastAPI database dependency ────────────────────────────────────────────

async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    Provides one asynchronous database session per request.

    Commits when the request completes successfully.
    Rolls back if an exception occurs.
    """

    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()

        except Exception:
            await session.rollback()
            logger.exception("Database transaction failed.")
            raise


# ── Background task database context ───────────────────────────────────────

@asynccontextmanager
async def get_db_context() -> AsyncGenerator[AsyncSession, None]:
    """
    Provides an asynchronous database session for Celery tasks
    and standalone scripts.
    """

    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()

        except Exception:
            await session.rollback()
            logger.exception("Background database transaction failed.")
            raise


# ── Shutdown ──────────────────────────────────────────────────────────────

async def close_db() -> None:
    """
    Dispose of the database connection pool during application shutdown.
    """
    await engine.dispose()
    logger.info("Database connection pool closed.")
