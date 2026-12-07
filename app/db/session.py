from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings

# pool_pre_ping: drop dead connections after a database restart instead of failing the request.
# Pool size is a budget shared by every process: 3 api replicas x 2 uvicorn workers + 2 workers = 8
# processes x (5 + 5) = 80 connections at most, below PostgreSQL's default max_connections = 100.
# With 10 + 10 the total was 160, and under load PostgreSQL refused requests ("too many clients").
# When the pool is full, a request waits for a free connection (pool_timeout) instead of failing.
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency: one session per request, always closed."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
