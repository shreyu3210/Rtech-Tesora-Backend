"""
app/database.py
───────────────
SQLAlchemy engine + session factory, wired for cPanel/Hostinger shared MySQL.

Key tuning choices
──────────────────
• pool_pre_ping=True  — issues a lightweight "SELECT 1" before every checked-out
  connection so stale/timed-out connections are silently recycled instead of
  blowing up at request time.
• pool_recycle=170    — connection is forcibly recycled after 170 s.  cPanel
  MySQL typically kills idle connections at 180 s (wait_timeout), so staying
  10 s under that threshold prevents "MySQL server has gone away" errors.
• pool_size / max_overflow — conservative defaults suitable for a shared host
  where concurrent DB connections are limited.
"""

from typing import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings


# ── Engine ────────────────────────────────────────────────────────────────────
engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,     # detects dead connections before use
    pool_recycle=170,       # recycle before cPanel's 180-s idle timeout
    pool_size=5,            # connections kept open in the pool
    max_overflow=10,        # extra connections allowed above pool_size
    echo=False,             # set True temporarily for SQL debug logging
)

# ── Session factory ───────────────────────────────────────────────────────────
SessionLocal = sessionmaker(
    bind=engine,
    autocommit=False,
    autoflush=False,
    expire_on_commit=False,  # keep ORM objects usable after commit (Pydantic friendly)
)


# ── Declarative base (all models inherit from this) ───────────────────────────
class Base(DeclarativeBase):
    pass


# ── FastAPI dependency ────────────────────────────────────────────────────────
def get_db() -> Generator[Session, None, None]:
    """
    Yield a database session for the duration of a single request and
    ensure the session is closed (returned to the pool) afterwards,
    even if an exception is raised.

    Usage in a route::

        @router.get("/items")
        def list_items(db: Session = Depends(get_db)):
            ...
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
