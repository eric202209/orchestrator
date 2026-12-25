import pytest


from app.tests.planner_timeout_test_helpers import _stub_read_only_discovery_provider


@pytest.fixture(autouse=True)
def _stub_discovery(monkeypatch):
    _stub_read_only_discovery_provider(monkeypatch)


from app.services.orchestration.policy import (
    ORCHESTRATION_TASK_SOFT_TIME_LIMIT_SECONDS,
    ORCHESTRATION_TASK_TIME_LIMIT_SECONDS,
    clamp_planning_timeout,
)

from app.tasks.worker import execute_orchestration_task


def test_low_resource_runtime_profile_caps_planning_timeout(monkeypatch):
    from app.services.orchestration import policy as policy_module

    monkeypatch.setattr(policy_module.settings, "RUNTIME_PROFILE", "low_resource")
    monkeypatch.setattr(
        policy_module.settings,
        "PLANNING_SYNTHESIS_TIMEOUT_SECONDS",
        90,
    )

    assert clamp_planning_timeout(300) == 90
    assert clamp_planning_timeout(1800) == 90
    assert clamp_planning_timeout(10) == 90


def test_compact_local_runtime_profile_caps_planning_timeout(monkeypatch):
    from app.services.orchestration import policy as policy_module

    monkeypatch.setattr(policy_module.settings, "RUNTIME_PROFILE", "compact_local")
    monkeypatch.setattr(
        policy_module.settings,
        "PLANNING_SYNTHESIS_TIMEOUT_SECONDS",
        90,
    )

    assert clamp_planning_timeout(300) == 90
    assert clamp_planning_timeout(1800) == 90
    assert clamp_planning_timeout(10) == 90


def test_medium_runtime_profile_caps_planning_timeout(monkeypatch):
    from app.services.orchestration import policy as policy_module

    monkeypatch.setattr(policy_module.settings, "RUNTIME_PROFILE", "medium")
    monkeypatch.setattr(
        policy_module.settings,
        "PLANNING_SYNTHESIS_TIMEOUT_SECONDS",
        120,
    )

    assert clamp_planning_timeout(300) == 120
    assert clamp_planning_timeout(1800) == 120


def test_standard_runtime_profile_keeps_existing_planning_timeout_bounds(monkeypatch):
    from app.services.orchestration import policy as policy_module

    monkeypatch.setattr(policy_module.settings, "RUNTIME_PROFILE", "standard")
    monkeypatch.setattr(
        policy_module.settings,
        "PLANNING_SYNTHESIS_TIMEOUT_SECONDS",
        90,
    )

    assert clamp_planning_timeout(10) == 180
    assert clamp_planning_timeout(240) == 240
    assert clamp_planning_timeout(1800) == 300


def test_worker_soft_time_limit_allows_planning_retries_and_execution_headroom():
    assert ORCHESTRATION_TASK_SOFT_TIME_LIMIT_SECONDS == 3300
    assert ORCHESTRATION_TASK_TIME_LIMIT_SECONDS == 3600
    assert execute_orchestration_task.soft_time_limit == 3300
    assert execute_orchestration_task.time_limit == 3600


def test_worker_task_requeues_orchestration_on_worker_loss():
    assert execute_orchestration_task.acks_late is True
    assert execute_orchestration_task.reject_on_worker_lost is True
    assert execute_orchestration_task.acks_on_failure_or_timeout is True
