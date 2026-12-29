"""Phase 37 SC2-C1 runtime import regressions (real imports, sqlite only)."""

from __future__ import annotations

import importlib

import pytest

from app.celery_app import celery_app
from app.services.orchestration.worker_identity import (
    EXPECTED_TASK_REGISTRATIONS,
    classify_task_registrations,
)
from app.tasks import worker as worker_tasks

FORMER_EXPORT_TARGETS = (
    "input_manifest",
    "operator_review",
    "operator_review_persistence",
    "plan_commit_service",
    "planner_service",
    "planning_brief",
    "planning_brief_stage_support",
    "planning_session_service",
    "protocol_persistence",
    "providers",
    "structured_task_plan",
    "structured_task_plan_stage_support",
)


def test_planning_package_has_no_lazy_exports():
    package = importlib.import_module("app.services.planning")
    for name in ("__getattr__", "_EXPORTS", "__all__", "PlanCommitService"):
        assert not hasattr(package, name), name


@pytest.mark.parametrize("module", FORMER_EXPORT_TARGETS)
def test_former_export_target_modules_import_concretely(module):
    imported = importlib.import_module(f"app.services.planning.{module}")
    assert imported.__name__ == f"app.services.planning.{module}"


RETIRED_TASK = "app.tasks.worker.receive_execution_task_dispatch"


def _registered():
    celery_app.loader.import_default_modules()
    return set(celery_app.tasks)


def test_worker_execution_task_is_registered():
    task = worker_tasks.execute_orchestration_task
    assert task.name == "app.tasks.worker.execute_orchestration_task"
    assert worker_tasks.celery_app.tasks[task.name].name == task.name
    assert task.acks_late is True
    assert task.reject_on_worker_lost is True


def test_registered_tasks_equal_the_reviewed_inventory():
    registered = _registered()
    assert {
        name for name in registered if name.startswith("app.")
    } == EXPECTED_TASK_REGISTRATIONS
    result = classify_task_registrations(registered)
    assert result.unexpected_application_tasks == ()
    assert result.missing_application_tasks == ()


def test_retired_and_missing_tasks_are_identity_contradictions():
    assert RETIRED_TASK not in EXPECTED_TASK_REGISTRATIONS
    registered = _registered()
    widened = classify_task_registrations(registered | {RETIRED_TASK})
    assert widened.unexpected_application_tasks == (RETIRED_TASK,)
    required = "app.tasks.worker.execute_orchestration_task"
    narrowed = classify_task_registrations(registered - {required})
    assert narrowed.missing_application_tasks == (required,)
