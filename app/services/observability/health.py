"""Shared health and version payloads."""

from __future__ import annotations

import os

from sqlalchemy import text

from app.config import settings
from app.database import SessionLocal, engine, get_pool_status
from app.services.agents.agent_backends import (
    get_backend_descriptor,
)
from app.services.agents.backend_concurrency import make_redis_client
from app.services.orchestration.worker_boundary import (
    normal_product_contained_execution_mode,
    protected_product_execution_mode,
)


TEST_RUNTIME_BACKENDS = frozenset({"stub_success", "stub_capacity"})


def _contained_execution_evidence() -> dict:
    """What is known about contained execution beyond its configuration.

    A retained run shows that containment worked at that time, with the code
    loaded then. It is not evidence of current readiness.
    """

    from app.services.orchestration.state.persistence import (
        latest_contained_execution,
    )

    evidence = {
        "current_readiness": "not_checked",
        "loaded_code_attestation": "not_available",
        "last_observed_execution": None,
    }
    try:
        with SessionLocal() as db:
            evidence["last_observed_execution"] = latest_contained_execution(db)
    except Exception as exc:
        evidence["last_observed_execution_error"] = type(exc).__name__
    return evidence


def execution_capability_payload() -> dict:
    """Describe control-plane readiness separately from generated-code safety.

    ``status`` is configuration only. ``evidence`` says what is known beyond
    it, without contacting the Launcher.
    """

    if not settings.EXECUTION_ENABLED:
        return {
            "status": "disabled",
            "reason": "execution_disabled",
            "action": "Set EXECUTION_ENABLED=true in the normal product environment and restart the supported startup entrypoint.",
        }

    if protected_product_execution_mode(os.environ):
        return {
            "status": "configured",
            "reason": "protected_execution_worker_contract_configured",
            "action": "Verify the authenticated C2 Gateway, Worker identity and containment readiness before accepting coding work.",
            "evidence": _contained_execution_evidence(),
        }

    if normal_product_contained_execution_mode(os.environ):
        return {
            "status": "configured",
            "reason": "normal_product_contained_execution_configured",
            "action": "Run one small Task that uses pytest to confirm that the sandbox answers.",
            "evidence": _contained_execution_evidence(),
        }

    return {
        "status": "unavailable",
        "reason": "protected_execution_boundary_unavailable",
        "action": "Install the code-execution sandbox as described in SETUP.md. Without it, code written by the model is never run.",
    }


def api_root_payload() -> dict:
    return {
        "name": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "status": "running",
        "docs": "/docs",
        "openapi": "/openapi.json",
    }


def _coding_backend() -> dict:
    """The backend that works on Tasks, which is not always AGENT_BACKEND."""

    from app.services.agents.agent_runtime import resolve_backend_name_for_role
    from app.services.agents.runtime_configuration import BackendRole
    from app.services.execution.workflow_lifecycle import (
        WorkflowEnforcementUnsupported,
        require_supported_provider_route,
    )

    with SessionLocal() as db:
        name = resolve_backend_name_for_role(db, BackendRole.EXECUTION)
    if settings.ENABLE_TEST_RUNTIME_BACKENDS and name in TEST_RUNTIME_BACKENDS:
        # Test-only backends are intentionally not registered as provider
        # descriptors.  They are nevertheless an admitted isolated runtime
        # mode and must not make the startup health endpoint misleading.
        return {
            "name": name,
            "display_name": "Test runtime backend",
            "status": "ready",
            "available": True,
            "ready": True,
            "errors": [],
            "warnings": ["test-only runtime backend"],
        }
    backend = get_backend_descriptor(name)
    reported = {
        "name": backend.name,
        "display_name": backend.display_name,
        "status": backend.health.status,
        "available": backend.health.available,
        "ready": backend.health.ready,
        "errors": list(backend.health.errors),
        "warnings": list(backend.health.warnings),
    }
    try:
        require_supported_provider_route(
            backend=backend.name, runtime_role=BackendRole.EXECUTION.value
        )
    except WorkflowEnforcementUnsupported as exc:
        # Every Task would be refused, whatever the backend itself reports.
        reported.update(status="unsupported", ready=False)
        reported["errors"].append(str(exc))
    return reported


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
        "capabilities": {
            "control_plane": {"status": "ready"},
            "generated_code_execution": execution_capability_payload(),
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
        make_redis_client().ping()
        checks["redis"] = "ok"
    except Exception as exc:
        checks["redis"] = "error"
        details["redis_error"] = str(exc)
        overall_status = "degraded"

    try:
        backend = _coding_backend()
        checks["backend"] = "ok" if backend["ready"] else "degraded"
        details["agent_backend"] = backend["name"]
        details["backend"] = backend
    except Exception as exc:
        checks["backend"] = "degraded"
        details["agent_backend"] = None
        details["backend_error"] = str(exc)

    payload = {
        "status": overall_status,
        "checks": checks,
        "details": details,
    }
    status_code = 200 if overall_status == "healthy" else 503
    return payload, status_code
