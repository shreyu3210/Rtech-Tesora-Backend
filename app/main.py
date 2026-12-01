"""
app/main.py
───────────
FastAPI application entry-point.

What lives here
───────────────
• FastAPI app creation with metadata
• CORS middleware (reads origins from config so it's env-driven)
• Base.metadata.create_all() on startup — creates any missing tables without
  dropping existing ones, so it's safe to call against the live MySQL database
  that the Next.js layer already populates.
• /health endpoint for load-balancer and deployment checks
• Router includes (stubbed — routers/ directory is ready to grow)
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import Base, engine


# ─────────────────────────────────────────────────────────────────────────────
# Lifespan: runs once at startup and shutdown
# ─────────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Create all ORM-defined tables that do not yet exist in the database.

    checkfirst=True (the default) means SQLAlchemy emits CREATE TABLE IF NOT
    EXISTS, so existing tables — including the `products` table managed by the
    Next.js app — are left completely untouched.
    """
    Base.metadata.create_all(bind=engine)
    yield
    # Nothing to clean up; connection pool is handled by SQLAlchemy


# ─────────────────────────────────────────────────────────────────────────────
# App instance
# ─────────────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="Rtech Tesora API",
    description=(
        "Backend API for Rtech Tesora — the official Indian distributor of "
        "Milor Milano fine jewelry. Handles product management, user/agent "
        "hierarchy, pricing rules, and order enquiries."
    ),
    version="0.1.0",
    docs_url="/docs",        # Swagger UI
    redoc_url="/redoc",      # ReDoc
    openapi_url="/openapi.json",
    lifespan=lifespan,
)


# ─────────────────────────────────────────────────────────────────────────────
# CORS
# ─────────────────────────────────────────────────────────────────────────────

app.add_middleware(
    CORSMiddleware,
    allow_origins=[],                         # allow_origin_regex handles all origins
    allow_origin_regex=".*",                  # temporary: allow any origin + credentials
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Total-Count"],         # useful for paginated list responses
)


# ─────────────────────────────────────────────────────────────────────────────
# Core routes
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/health", tags=["System"])
def health_check():
    """
    Lightweight liveness probe.

    Returns 200 as long as the application process is running.
    For a deeper DB-connectivity check, hit /health/db (to be added later).
    """
    return {
        "status": "ok",
        "service": "rtech-tesora-api",
        "version": app.version,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Router includes  (add routers here as they are built)
# ─────────────────────────────────────────────────────────────────────────────

from app.routers import auth, orders, products, users  # noqa: E402

app.include_router(auth.router, prefix="/api/v1")
app.include_router(users.router, prefix="/api/v1")
app.include_router(products.router, prefix="/api/v1")
app.include_router(orders.router, prefix="/api/v1")
