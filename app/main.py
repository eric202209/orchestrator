"""AI Dev Agent Orchestrator - FastAPI Application"""

from contextlib import asynccontextmanager
import logging
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import time

from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import (
    settings,
    validate_runtime_secrets,
    warn_local_openclaw_timeout,
)
from app.api.v1.router import api_router
from app.api.v1.endpoints.auth import router as auth_router
from app.dashboard import BuiltDashboardMiddleware
from app.database import init_db, get_db_session
from app.dev_api_only import (
    DevelopmentAPIOnlyMiddleware,
    validate_api_only_settings,
)
from app.services.observability import flush_langfuse
from app.services.observability import runtime_queue_metrics
from app.services.workspace.checkpoint_service import CheckpointService
from app.services.planning.planning_session_service import PlanningSessionService
from app.services.observability.health import health_payload
from app.services.workspace.system_settings import emit_runtime_lane_warning

logger = logging.getLogger(__name__)


def _redact_broker_url(url: str) -> str:
    """Strip broker credentials before writing URLs to logs."""

    parts = urlsplit(url or "")
    netloc = parts.hostname or ""
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application startup and shutdown lifecycle"""
    # Startup
    validate_runtime_secrets()
    if settings.DEV_API_ONLY:
        # Use only previously initialized/authorized state. No migrations,
        # checkpoint cleanup, planning recovery, or startup publication.
        validate_api_only_settings()
        logger.warning("Development API-only mode: execution disabled")
        yield
        return
    if not settings.EXECUTION_ENABLED:
        # This is still the normal application and normal writable ORM/API
        # surface. Only execution-side startup work is suppressed so a
        # migrated historical copy cannot initialize, recover, or publish old
        # work.
        logger.warning(
            "Execution-disabled control-plane startup: recovery and background "
            "startup mutation are disabled; schema initialization is skipped"
        )
        yield
        return
    init_db()
    cleanup_db = None
    try:
        cleanup_db = get_db_session()
        cleanup_result = CheckpointService(cleanup_db).cleanup_orphaned_checkpoints()
        cleanup_db.commit()
        if cleanup_result.get("error"):
            logger.warning(
                "Checkpoint startup orphan cleanup reported errors: %s",
                cleanup_result.get("error"),
            )
        if cleanup_result.get("orphaned_session_ids"):
            logger.info(
                "Checkpoint startup cleanup removed orphaned artifacts: sessions=%s files=%s dirs=%s",
                cleanup_result.get("orphaned_session_ids"),
                cleanup_result.get("deleted_files", 0),
                cleanup_result.get("deleted_dirs", 0),
            )
    except Exception as exc:
        logger.warning("Checkpoint startup cleanup skipped due to error: %s", exc)
        if cleanup_db is not None:
            cleanup_db.rollback()
    finally:
        if cleanup_db is not None:
            cleanup_db.close()

    planning_db = None
    try:
        planning_db = get_db_session()
        recovered = PlanningSessionService(planning_db).recover_active_sessions()
        if recovered:
            logger.info(
                "Requeued active planning sessions after startup: %s", recovered
            )
    except Exception as exc:
        logger.warning("Planning session recovery skipped due to error: %s", exc)
    finally:
        if planning_db is not None:
            planning_db.close()

    emit_runtime_lane_warning()
    warn_local_openclaw_timeout()

    logger.info("=" * 50)
    logger.info("Orchestrator API starting up")
    logger.info("Version: %s", settings.VERSION)
    logger.info(
        "Backend: %s | Model family: %s",
        settings.AGENT_BACKEND,
        settings.AGENT_MODEL,
    )
    logger.info("Celery broker: %s", _redact_broker_url(settings.CELERY_BROKER_URL))
    logger.info("=" * 50)

    yield

    # Shutdown
    logger.info("=" * 50)
    logger.info("🛑 Orchestrator API shutting down...")
    logger.info("Cleaning up WebSocket connections and resources...")
    flush_langfuse()
    logger.info("=" * 50)


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    description="AI Development Agent Orchestrator API",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,  # Add lifespan handler for graceful shutdown
)

# Add standard FastAPI CORS middleware (handles all requests including POST)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)
app.add_middleware(DevelopmentAPIOnlyMiddleware)
if settings.DASHBOARD_DIST_DIR and not settings.DEV_API_ONLY:
    if (Path(settings.DASHBOARD_DIST_DIR) / "index.html").is_file():
        app.add_middleware(
            BuiltDashboardMiddleware, dist_dir=settings.DASHBOARD_DIST_DIR
        )
    else:
        logger.warning(
            "DASHBOARD_DIST_DIR has no index.html; the dashboard is not served"
        )


# Phase 19E: read-only total-request-wall-time sample for a small set of
# routes already known to be latency-sensitive (Knowledge, Analytics). This
# measures time from ASGI receipt to response, which includes any wait for a
# free threadpool worker before the sync route handler even starts running —
# the gap between this and the in-handler `runtime_queue_metrics` sample is
# queueing delay, not query cost. Adds no behavior, only a timer.
_WALL_TIME_METRIC_PREFIXES = {
    "/api/v1/knowledge": "knowledge_total_wall",
    "/api/v1/analytics": "analytics_total_wall",
}


@app.middleware("http")
async def _runtime_wall_time_sampler(request: Request, call_next):
    metric = next(
        (
            name
            for prefix, name in _WALL_TIME_METRIC_PREFIXES.items()
            if request.url.path.startswith(prefix)
        ),
        None,
    )
    if metric is None:
        return await call_next(request)
    started = time.monotonic()
    response = await call_next(request)
    runtime_queue_metrics.record(metric, time.monotonic() - started)
    return response


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """Ensure CORS headers are included in error responses"""
    logger.error(f"HTTP Exception: {exc.status_code} - {exc.detail}")
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
    )


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    """Handle uncaught exceptions with CORS headers"""
    logger.error(f"Uncaught Exception: {str(exc)}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


# Include routers (API_V1_STR = "/api/v1")
app.include_router(api_router, prefix=settings.API_V1_STR, tags=["API"])
# Browser clients have previously cached API bases without `/api/v1`. Keep
# auth endpoints available at `/auth/*` so stale bundles can still log in and
# refresh user state after a backend/frontend restart.
app.include_router(auth_router, prefix="/auth", tags=["authentication-compat"])


@app.get("/")
async def root():
    return {
        "name": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "status": "running",
    }


@app.get("/health")
async def health_check():
    payload, status_code = health_payload()
    if status_code == 200:
        return payload

    return JSONResponse(status_code=status_code, content=payload)
