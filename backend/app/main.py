"""
FarmCart — Main Application Entrypoint
Primary Maintainer: Lakshya Raj Malviya (Backend Lead)
Extended for Phase 4:
  - Fixed settings import & controlled startup lifecycle
  - Restart-resilient background escrow auto-release processor
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import models
from .config import settings
from .database import engine, SessionLocal, get_db
from .routers import auth, produce, orders, logistics, payments, analytics, disputes
from .services.payment_engine import process_eligible_escrow_releases

logger = logging.getLogger("farmcart.main")

# Ensure all database tables exist upon server startup only if explicitly configured
if getattr(settings, "auto_create_tables", False):
    models.Base.metadata.create_all(bind=engine)


async def _escrow_release_loop():
    """Periodic background worker that releases eligible escrowed payments after 24h."""
    interval = max(10, int(getattr(settings, "escrow_auto_release_interval_seconds", 60)))
    while True:
        try:
            summary = await asyncio.to_thread(
                process_eligible_escrow_releases,
                None,
                SessionLocal,
            )
            if summary.get("released") or summary.get("failed"):
                logger.info("Escrow auto-release cycle: %s", summary)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Escrow auto-release background loop error: %s", exc)
        await asyncio.sleep(interval)


@asynccontextmanager
async def lifespan(app: FastAPI):
    task = None
    if getattr(settings, "escrow_auto_release_enabled", True):
        task = asyncio.create_task(_escrow_release_loop())
    try:
        yield
    finally:
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass


app = FastAPI(
    title="FarmCart API",
    description="Direct Farm-to-Consumer Marketplace: Farmer/FPO -> Marketplace -> Smart Order Engine -> Logistics -> Delivery -> Payment Settlement",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS Policy configuration with explicit origins and credential support
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    allow_headers=["*"],
)

# Core Business & Domain Routers
app.include_router(auth.router)
app.include_router(produce.router)
app.include_router(orders.router)
app.include_router(logistics.router)
app.include_router(payments.router)
app.include_router(analytics.router)
app.include_router(disputes.router)

# Serve static frontend assets if directory exists
frontend_candidates = [
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend")),
    os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "frontend")),
    "/frontend",
]
for frontend_path in frontend_candidates:
    if os.path.isdir(frontend_path):
        app.mount("/frontend", StaticFiles(directory=frontend_path, html=True), name="frontend")
        break


@app.get("/")
def root_status():
    """Root landing metadata & entry point directory."""
    return {
        "status": "ok",
        "service": "FarmCart API",
        "tagline": "Direct Farm-to-Consumer Marketplace",
        "health": "/health",
        "docs": "/docs",
        "frontend": "/frontend/",
    }


@app.get("/health")
def health_check(db: Session = Depends(get_db)):
    """Verify service and PostgreSQL/SQLite database connectivity for load balancers & monitors."""
    try:
        db.execute(text("SELECT 1"))
        return {
            "status": "ok",
            "service": "FarmCart API",
            "database": "connected",
            "dialect": "postgresql" if settings.is_postgres else "sqlite",
            "environment": settings.environment,
        }
    except Exception as exc:
        logger.error("Health check database probe failed: %s", exc)
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "service": "FarmCart API",
                "database": "unreachable",
            },
        )
