"""
Database connection and session management for iCognition Backend
"""

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy import text, create_engine
import asyncio
from typing import AsyncGenerator
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
import os

from app.core.config import settings
from app.utils.logging import get_logger

logger = get_logger(__name__)

# libpq-style query params that the asyncpg driver does NOT accept as connect args.
# (SSL is enabled via connect_args={"ssl": ...} instead — see _async_connect_args.)
_ASYNCPG_UNSUPPORTED_QUERY = {"sslmode", "channel_binding"}


def _host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def is_remote_host(url: str) -> bool:
    """True for a managed/remote DB (e.g. Neon) that requires TLS; False for local."""
    return _host_of(url) not in ("", "localhost", "127.0.0.1")


def _strip_query_keys(url: str, keys: set[str]) -> str:
    parts = urlsplit(url)
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in keys]
    return urlunsplit(parts._replace(query=urlencode(kept)))


def get_database_url() -> str:
    """Get the async (asyncpg) database URL, with driver-incompatible params stripped."""
    if settings.DATABASE_URL:
        url = settings.DATABASE_URL
        # Convert any postgresql URL to asyncpg format
        if url.startswith("postgresql://"):
            url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
        elif url.startswith("postgresql+pg8000://"):
            url = url.replace("postgresql+pg8000://", "postgresql+asyncpg://", 1)
        # asyncpg rejects sslmode/channel_binding as query params — strip them.
        return _strip_query_keys(url, _ASYNCPG_UNSUPPORTED_QUERY)

    # Build URL from individual components
    return f"postgresql+asyncpg://{settings.DB_USER}:{settings.DB_PASSWORD}@{settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}"


def _async_connect_args(url: str) -> dict:
    """asyncpg connect args. Enables TLS for remote (Neon) and tolerates cold starts."""
    if is_remote_host(url):
        args = {
            "timeout": 10.0,   # Neon scale-to-zero can take a few seconds to wake
            "ssl": True,       # Neon requires TLS
        }
        # If a PgBouncer (pooled) endpoint is used, disable asyncpg's prepared
        # statement cache so it works under transaction pooling.
        if "-pooler." in _host_of(url):
            args["statement_cache_size"] = 0
        return args
    return {"timeout": 3.0}  # Local: fail fast if DB is unreachable


_async_database_url = get_database_url()

# Create async engine with connection pooling
engine = create_async_engine(
    _async_database_url,
    echo=False,  # Set to True for SQL query logging
    future=True,
    pool_size=5,
    max_overflow=10,
    pool_timeout=5,
    pool_recycle=1800,  # Recycle connections after 30 minutes
    pool_pre_ping=True,  # Verify connections before use
    connect_args=_async_connect_args(_async_database_url),
)

# Create async session factory
async_session = async_sessionmaker(
    engine, 
    class_=AsyncSession, 
    expire_on_commit=False
)


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """
    Dependency to get database session
    Used with FastAPI's Depends()
    """
    async with async_session() as session:
        try:
            yield session
        except Exception as e:
            logger.error(f"Database session error: {e}")
            try:
                await asyncio.wait_for(session.rollback(), timeout=3.0)
            except Exception as rollback_err:
                logger.error(f"Error rolling back session: {rollback_err}")
            raise
        finally:
            try:
                await asyncio.wait_for(session.close(), timeout=3.0)
            except Exception as close_err:
                logger.error(f"Error closing session: {close_err}")


def get_sync_connection():
    """Get a synchronous database connection."""
    async_url = get_database_url()
    # Prefer psycopg (v3) driver for sync engine to avoid psycopg2 dependency
    if "+asyncpg" in async_url:
        sync_db_url = async_url.replace("+asyncpg", "+psycopg")
    else:
        # If no explicit driver, ensure we set psycopg
        sync_db_url = async_url
        if sync_db_url.startswith("postgresql://"):
            sync_db_url = sync_db_url.replace("postgresql://", "postgresql+psycopg://", 1)

    connect_args = {"sslmode": "require"} if is_remote_host(sync_db_url) else {}
    engine = create_engine(sync_db_url, connect_args=connect_args)
    return engine.connect()


async def init_database():
    """Initialize database connection and verify pgvector extension"""
    try:
        async with engine.begin() as conn:
            # Test connection
            result = await conn.execute(text("SELECT 1"))
            logger.info("✅ Database connection successful")
            
            # Verify pgvector extension
            result = await conn.execute(text("SELECT * FROM pg_extension WHERE extname = 'vector'"))
            extension = result.fetchone()
            
            if extension:
                logger.info(f"✅ pgvector extension found: {extension}")
            else:
                logger.warning("⚠️ pgvector extension not found, attempting to install...")
                await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                logger.info("✅ pgvector extension installed")
                
    except Exception as e:
        logger.error(f"❌ Database initialization failed: {e}")
        raise


async def close_database():
    """Close database connections"""
    try:
        await engine.dispose()
        logger.info("✅ Database connections closed")
    except Exception as e:
        logger.error(f"❌ Error closing database connections: {e}")


# Test database connection
async def test_connection():
    """Test database connection and pgvector functionality"""
    try:
        async with async_session() as session:
            # Test basic connection
            result = await session.execute(text("SELECT version()"))
            version = result.fetchone()[0]
            logger.info(f"📊 PostgreSQL version: {version}")
            
            # Test pgvector functionality
            await session.execute(text("""
                CREATE TABLE IF NOT EXISTS test_vector (
                    id SERIAL PRIMARY KEY,
                    embedding VECTOR(3)
                )
            """))
            
            await session.execute(text("""
                INSERT INTO test_vector (embedding) VALUES ('[1,2,3]'::vector)
                ON CONFLICT DO NOTHING
            """))
            
            result = await session.execute(text("""
                SELECT embedding <-> '[1,2,3]'::vector AS distance 
                FROM test_vector 
                LIMIT 1
            """))
            
            distance = result.fetchone()[0]
            logger.info(f"🔍 Vector similarity test: distance = {distance}")
            
            # Clean up test table
            await session.execute(text("DROP TABLE IF EXISTS test_vector"))
            await session.commit()
            
            logger.info("✅ Database connection test completed successfully")
            return True
            
    except Exception as e:
        logger.error(f"❌ Database connection test failed: {e}")
        return False