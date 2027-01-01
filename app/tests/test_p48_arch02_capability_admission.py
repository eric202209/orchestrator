"""P48-ARCH-02: generated-code execution capability admission before Planning.

A Task whose profile needs generated-code execution is refused, before
Discovery or Planning sends a request, when the deployment is already known to
lack a contained route. The execution route keeps its own enforcement; a
configured route is admitted without contacting the Launcher, and later
infrastructure failures stay typed at the route.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from app.models import Session as SessionModel, Task, TaskStatus
from app.services.orchestration.execution.sandbox_gateway import (
    LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE,
    generated_code_execution_unavailable_reason,
    trusted_local_workspace_execution,
)
from app.services.orchestration.phases.planning_support import MAX_PLANNING_RETRIES
from app.services.orchestration.validation.rules.core_execution_capability import (
    local_executor_command_examples,
)
from app.services.sandbox_bridge import docker_executor
from app.services.sandbox_bridge.contract import PYTEST_PROFILE
from app.services.tasks.attempt_facts import explain_failure
from app.tests.test_p46c01_c3_planning_circuit_breaker import _Product

_ROUTE_ENV = (
    "WORKER_ISOLATION_MODE",
    "WORKER_ENVIRONMENT",
    "WORKER_BRIDGE_MODE",
    "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION",
    "C2_DISPOSABLE_EXECUTION_ADMISSION",
    "C2_PROTECTED_PRODUCT_EXECUTION_ADMISSION",
    "SANDBOX_BRIDGE_SOCKET",
    "SANDBOX_BRIDGE_KEY_FILE",
)


@pytest.fixture
def no_route(monkeypatch):
    for name in _ROUTE_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def normal_route(no_route, monkeypatch):
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv(
        "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION", "normal-product-gateway-v1"
    )
    monkeypatch.setenv("EXECUTION_ENABLED", "true")


def _configure_bridge(monkeypatch, tmp_path: Path, *, key_mode: int = 0o600) -> Path:
    key = tmp_path / "bridge.key"
    key.write_text("ab" * 32 + "\n", encoding="utf-8")
    key.chmod(key_mode)
    monkeypatch.setenv("SANDBOX_BRIDGE_KEY_FILE", str(key))
    # No Launcher listens here: admission must not need one.
    monkeypatch.setenv("SANDBOX_BRIDGE_SOCKET", str(tmp_path / "absent.sock"))
    return key


# --- The single availability owner -------------------------------------------


@pytest.mark.production_execution_boundary
def test_no_contained_route_is_known_unavailable(no_route):
    assert (
        generated_code_execution_unavailable_reason()
        == LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE
    )


def test_trusted_test_grant_is_available(no_route):
    # The conftest grant is active: provider-free fixtures keep running locally.
    assert generated_code_execution_unavailable_reason() is None


@pytest.mark.production_execution_boundary
def test_selected_route_without_bridge_configuration_is_unavailable(normal_route):
    assert generated_code_execution_unavailable_reason() == (
        "sandbox_bridge_unconfigured"
    )


@pytest.mark.production_execution_boundary
def test_selected_route_with_unsafe_key_is_unavailable(
    normal_route, monkeypatch, tmp_path
):
    _configure_bridge(monkeypatch, tmp_path, key_mode=0o644)
    assert generated_code_execution_unavailable_reason() == (
        "sandbox_bridge_key_unavailable"
    )


@pytest.mark.production_execution_boundary
def test_configured_route_is_admitted_without_contacting_the_launcher(
    normal_route, monkeypatch, tmp_path
):
    _configure_bridge(monkeypatch, tmp_path)
    connects = []
    real_connect = socket.socket.connect
    monkeypatch.setattr(
        socket.socket,
        "connect",
        lambda self, address: connects.append(address) or real_connect(self, address),
    )
    assert generated_code_execution_unavailable_reason() is None
    assert connects == []


def test_trusted_grant_never_substitutes_for_a_selected_route(normal_route):
    # Inside the contained mode the Gateway is the only route, grant or not.
    with trusted_local_workspace_execution():
        assert generated_code_execution_unavailable_reason() == (
            "sandbox_bridge_unconfigured"
        )


# --- Planning contract accuracy ----------------------------------------------


@pytest.mark.production_execution_boundary
def test_contract_without_containment_advertises_no_code_execution(no_route, tmp_path):
    (tmp_path / "tests").mkdir()
    inspections, verifications = local_executor_command_examples(tmp_path)
    assert inspections
    assert verifications == []


def test_contract_with_trusted_grant_keeps_its_verification_forms(no_route, tmp_path):
    (tmp_path / "tests").mkdir()
    _, verifications = local_executor_command_examples(tmp_path)
    assert verifications


# --- Deployment: architecture follows the immutable image --------------------


def test_docker_profiles_force_no_platform(tmp_path):
    executor = docker_executor.DockerExecutor(tmp_path)
    for argv in (
        executor._argv("p43-sbx-" + "0" * 32, tmp_path),
        executor._argv("p43-sbx-" + "1" * 32, tmp_path, PYTEST_PROFILE),
    ):
        assert "--platform" not in argv
        assert "--pull=never" in argv and "--network=none" in argv
    assert docker_executor.pinned_pytest_image() in executor._argv(
        "p43-sbx-" + "2" * 32, tmp_path, PYTEST_PROFILE
    )


# --- Product route: canonical Task API dispatch, Worker, FailureCoordinator ---


@pytest.fixture
def product(api_app, db_session_factory, isolated_workspace_root, monkeypatch):
    harness = _Product(
        api_app, db_session_factory, isolated_workspace_root, monkeypatch
    )
    yield harness
    harness.client.close()
    harness.db.close()


def _capability_refusals(attempt) -> list[dict]:
    return [
        row
        for row in attempt.metadata
        if row.get("event_type") == "execution_capability_refused"
    ]


@pytest.mark.production_execution_boundary
def test_coding_task_without_containment_is_refused_before_any_request(
    product, no_route
):
    refused = product.attempt()

    assert refused.calls == []
    assert refused.retries == []
    assert refused.status == TaskStatus.FAILED
    [record] = _capability_refusals(refused)
    assert record["reason"] == LOCAL_EXECUTION_CONTAINMENT_UNAVAILABLE
    assert record["execution_profile"] == "full_lifecycle"
    session = product.db.get(SessionModel, refused.session_id)
    assert session.status not in {"running", "recovering", "retry_pending"}
    # Not a fault of the model server, and no repeat can change it.
    assert refused.category == "backend_configuration_invalid"
    task = product.db.get(Task, product.task_id)
    assert "not set up to run code" in explain_failure(
        refused.category, task.error_message
    )


@pytest.mark.production_execution_boundary
def test_refusals_do_not_open_the_planning_breaker(product, no_route):
    for _ in range(MAX_PLANNING_RETRIES + 1):
        refused = product.attempt()
        assert refused.calls == [] and _capability_refusals(refused)
    assert product.count(refused.session_id) == 0

    # Once execution is available the same Task runs normally.
    with trusted_local_workspace_execution():
        delivered = product.attempt()
    assert not _capability_refusals(delivered)
    assert "planner_or_execution_reasoning" in delivered.calls
    assert delivered.status == TaskStatus.DONE


@pytest.mark.production_execution_boundary
def test_unconfigured_selected_route_is_refused_before_any_request(
    product, normal_route
):
    refused = product.attempt()

    assert refused.calls == [] and refused.retries == []
    [record] = _capability_refusals(refused)
    assert record["reason"] == "sandbox_bridge_unconfigured"


@pytest.mark.production_execution_boundary
def test_inspection_only_task_is_not_refused_without_containment(product, no_route):
    task = product.db.get(Task, product.task_id)
    task.execution_profile = "review_only"
    product.db.commit()

    attempt = product.attempt()

    assert not _capability_refusals(attempt)
    assert "planner_or_execution_reasoning" in attempt.calls


@pytest.mark.production_execution_boundary
def test_admission_is_not_an_execution_grant(
    product, normal_route, monkeypatch, tmp_path
):
    """A configured route admits Planning; the execution boundary still decides
    alone. Here it refuses work outside its authority: terminal, no retry, no
    repair, no local fallback."""

    _configure_bridge(monkeypatch, tmp_path)

    attempt = product.attempt()

    assert not _capability_refusals(attempt)
    assert "planner_or_execution_reasoning" in attempt.calls
    assert attempt.status == TaskStatus.FAILED
    assert not [call for call in attempt.calls if "repair" in call]
    assert attempt.retries == []
    assert any(
        row.get("event_type") == "planner_execution_start" for row in attempt.metadata
    )
