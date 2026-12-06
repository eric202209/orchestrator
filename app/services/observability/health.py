"""Shared health and version payloads."""

from __future__ import annotations

import os
from urllib.parse import urlparse

from sqlalchemy import text

from app.config import settings
from app.database import engine, get_pool_status
from app.services.agents.agent_backends import (
    UnsupportedAgentBackendError,
    get_backend_descriptor,
)
from app.services.orchestration.worker_boundary import (
    normal_product_contained_execution_mode,
    protected_product_execution_mode,
)


TEST_RUNTIME_BACKENDS = frozenset({"stub_success", "stub_capacity"})


def _execution_capability_payload() -> dict:
    """Describe control-plane readiness separately from generated-code safety."""

    if not settings.EXECUTION_ENABLED:
        return {
            "status": "disabled",
            "reason": "execution_disabled",
            "action": "Set EXECUTION_ENABLED=true in the normal product environment and restart the supported startup entrypoint.",
            "live_verified": False,
        }

    if protected_product_execution_mode(os.environ):
        return {
            "status": "configured",
            "reason": "protected_execution_worker_contract_configured",
            "action": "Verify the authenticated C2 Gateway, Worker identity and containment readiness before accepting coding work.",
            "live_verified": False,
        }

    if normal_product_contained_execution_mode(os.environ):
        return {
            "status": "configured",
            "reason": "normal_product_contained_execution_configured",
            "action": "Verify the authenticated C2 Gateway and Host Launcher containment before accepting coding work.",
            "live_verified": False,
        }

    return {
        "status": "unavailable",
        "reason": "protected_execution_boundary_unavailable",
        "action": "Provision or connect the existing authenticated C2 Gateway and protected Worker; local generated-code fallback is not permitted.",
        "live_verified": False,
    }


def api_root_payload() -> dict:
    return {
        "name": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "status": "running",
        "docs": "/docs",
        "openapi": "/openapi.json",
    }


def health_payload() -> tuple[dict, int]:
    checks = {
        "api": "ok",
        "database": "unknown",
        "redis": "unknown",
        "backend": "unknown",
    }
    details = {
        "version": settings.VERSION,
        "runtime_profile": settings.RUNTIME_PROFILE,
        "agent_backend": settings.AGENT_BACKEND,
        "capabilities": {
            "control_plane": {"status": "ready"},
            "generated_code_execution": _execution_capability_payload(),
        },
    }
    overall_status = "healthy"

    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = "error"
        details["database_error"] = str(exc)
        overall_status = "degraded"

    try:
        # Reflects only this process's own pool -- API and each Celery worker
        # process each hold a separate engine/pool onto the same sqlite file.
        details["database_pool"] = get_pool_status()
    except Exception as exc:
        details["database_pool_error"] = str(exc)

    try:
        import redis

        broker_url = urlparse(settings.CELERY_BROKER_URL)
        redis_client = redis.Redis(
            host=broker_url.hostname or "localhost",
            port=broker_url.port or 6379,
            db=int((broker_url.path or "/0").lstrip("/") or "0"),
            password=os.environ.get("CELERY_BROKER_PASSWORD") or broker_url.password,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        redis_client.ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = "error"
        details["redis_error"] = str(exc)
        overall_status = "degraded"

    if (
        settings.ENABLE_TEST_RUNTIME_BACKENDS
        and settings.AGENT_BACKEND in TEST_RUNTIME_BACKENDS
    ):
        # Test-only backends are intentionally not registered as provider
        # descriptors.  They are nevertheless an admitted isolated runtime
        # mode and must not make the startup health endpoint misleading.
        checks["backend"] = "ok"
        details["backend"] = {
            "name": settings.AGENT_BACKEND,
            "display_name": "Test runtime backend",
            "status": "ready",
            "available": True,
            "ready": True,
            "errors": [],
            "warnings": ["test-only runtime backend"],
        }
    else:
        try:
            backend = get_backend_descriptor(settings.AGENT_BACKEND)
            checks["backend"] = "ok" if backend.health.ready else "degraded"
            details["backend"] = {
                "name": backend.name,
                "display_name": backend.display_name,
                "status": backend.health.status,
                "available": backend.health.available,
                "ready": backend.health.ready,
                "errors": backend.health.errors,
                "warnings": backend.health.warnings,
            }
        except UnsupportedAgentBackendError as exc:
            checks["backend"] = "degraded"
            details["backend_error"] = str(exc)

    payload = {
        "status": overall_status,
        "checks": checks,
        "details": details,
    }
    status_code = 200 if overall_status == "healthy" else 503
    return payload, status_code
