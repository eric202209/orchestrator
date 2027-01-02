"""P43-PRODUCT-23C: bounded correction for one real-provider evaluation (offline).

Evidence classes (see the PRODUCT-23C report):

* B1 retry refusal: the real ``FailureCoordinator`` with Celery task doubles
  and the real ``EnhancedErrorHandler`` retry classification;
* B2 Discovery search: the real ``search_text`` executor and the local ``rg``
  (the Worker image build itself is live-only).
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.models import TaskExecution, TaskStatus
from app.services.orchestration.coordinators.failure_coordinator import (
    FailureCoordinator,
)
from app.services.orchestration.error_handler import EnhancedErrorHandler
from app.services.orchestration.execution import project_observation
from app.services.orchestration.planning import read_only_discovery
from app.services.orchestration.worker_boundary import disposable_c2_execution_mode
from app.tests import test_p43_product22_c2_c3b_live_execution as c3b
from app.tests import test_phase14b2_failure_coordinator as fc

c2_env = c3b.c2_env
REPO = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO / "Dockerfile.worker"

C2_MODE = {
    "WORKER_ISOLATION_MODE": "disposable",
    "WORKER_ENVIRONMENT": "c2-c1-test",
    "WORKER_BRIDGE_MODE": "c2b-sandbox",
    "C2_DISPOSABLE_EXECUTION_ADMISSION": "c2-c3-single-sandbox-slice",
}


# --- B1: no automatic same-attempt retry in C2 mode --------------------------

# Product failure texts of each class. The real error handler classifies all
# three as transient, so outside C2 mode each is Celery-retried (max 3).
FAILURES = {
    "verification": "Step 2 verification failed: python -m pytest tests/test_ranges.py"
    " -q exited with status 1",
    "acceptance": "Completion acceptance failed: python -m pytest"
    " tests/test_rangekit_acceptance.py -q exited with status 1",
    "provider_transport": "OpenAI-compatible chat request failed: HTTP 503 from"
    " http://model-provider:8000/v1/chat/completions",
}


@pytest.fixture
def c2_mode(monkeypatch):
    for name, value in C2_MODE.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def normal_mode(monkeypatch):
    for name in C2_MODE:
        monkeypatch.delenv(name, raising=False)


def test_c2_execution_mode_is_exact():
    assert disposable_c2_execution_mode(C2_MODE)
    for name in C2_MODE:
        assert not disposable_c2_execution_mode({**C2_MODE, name: ""})
        assert not disposable_c2_execution_mode({**C2_MODE, name: "other"})
    assert not disposable_c2_execution_mode({})


def _fail(ctx, exc, self_task, queue=None):
    real = EnhancedErrorHandler()
    handler = type(
        "EH", (), {"should_retry": staticmethod(lambda e, c: real.should_retry(e))}
    )()
    object.__setattr__(ctx, "error_handler", handler)
    FailureCoordinator().handle_failure(
        self_task=self_task,
        ctx=ctx,
        exc=exc,
        get_latest_session_task_link_fn=lambda *a, **k: None,
        write_project_state_snapshot_fn=fc._NOOP,
        save_orchestration_checkpoint_fn=fc._NOOP,
        record_live_log_fn=fc._NOOP,
        queue_task_for_session_fn=queue,
    )


class _RecordingRetryTask(fc._RetryCapableSelfTask):
    def __init__(self):
        self.calls = 0

    def retry(self, exc, **kwargs):
        self.calls += 1
        return super().retry(exc, **kwargs)


@pytest.mark.parametrize("kind", sorted(FAILURES))
def test_failures_are_retried_outside_c2_mode(db_session, normal_mode, kind):
    """Baseline: the unchanged normal path still schedules a Celery retry."""

    ctx, session, _task, execution = fc._seed_ctx(db_session)
    task = _RecordingRetryTask()
    with pytest.raises(fc._RetryCapableSelfTask._RetrySignal):
        _fail(ctx, RuntimeError(FAILURES[kind]), task)
    db_session.refresh(session)
    db_session.refresh(execution)
    assert task.calls == 1
    assert session.status == "retry_pending"
    assert session.continuation_kind == "celery_retry"


@pytest.mark.parametrize("kind", sorted(FAILURES))
def test_c2_failures_are_terminal_without_celery_retry(db_session, c2_mode, kind):
    ctx, session, task_row, execution = fc._seed_ctx(db_session)
    task = _RecordingRetryTask()
    exc = RuntimeError(FAILURES[kind])
    with pytest.raises(RuntimeError) as raised:
        _fail(ctx, exc, task)
    assert raised.value is exc
    db_session.refresh(session)
    db_session.refresh(task_row)
    db_session.refresh(execution)
    assert task.calls == 0
    assert execution.status == TaskStatus.FAILED
    assert task_row.status == TaskStatus.FAILED
    assert session.status == "failed"
    assert session.continuation_kind is None
    assert db_session.query(TaskExecution).count() == 1


def test_c2_automatic_mode_never_queues_a_recovery_rerun(db_session, c2_mode):
    ctx, session, _task, execution = fc._seed_ctx(
        db_session, execution_mode="automatic", plan_position=1
    )
    queued = []
    with pytest.raises(RuntimeError):
        _fail(
            ctx,
            RuntimeError(FAILURES["verification"]),
            fc._TerminalSelfTask(),
            queue=lambda **kwargs: queued.append(kwargs),
        )
    db_session.refresh(execution)
    assert queued == []
    assert execution.status == TaskStatus.FAILED
    assert db_session.query(TaskExecution).count() == 1


def test_c2_terminal_outcome_equals_the_existing_exhausted_retry_path(
    db_session, db_session_factory, monkeypatch
):
    """The C2 refusal reuses the existing terminal path unchanged."""

    def outcome(env: dict) -> tuple:
        for name in C2_MODE:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        ctx, session, task_row, execution = fc._seed_ctx(db_session)
        self_task = _RecordingRetryTask() if env else fc._TerminalSelfTask()
        with pytest.raises(RuntimeError):
            _fail(ctx, RuntimeError(FAILURES["acceptance"]), self_task)
        for row in (session, task_row, execution):
            db_session.refresh(row)
        return (
            session.status,
            session.is_active,
            task_row.status,
            execution.status,
            execution.failure_category,
        )

    assert outcome(C2_MODE) == outcome({})


def test_e4_capacity_retry_cannot_apply_to_the_c2_backend():
    """The remaining automatic retry site is pre-claim capacity admission,
    governed only for backends with a parallel-session limit."""

    from app.services.agents.agent_backends import get_backend_descriptor

    descriptor = get_backend_descriptor("openai_chat_completions")
    assert descriptor.capabilities.max_parallel_sessions is None


# --- B2: ripgrep for Discovery ----------------------------------------------


def test_worker_image_installs_ripgrep_for_the_non_root_worker():
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert "apt-get install --no-install-recommends -y ca-certificates git ripgrep" in (
        text
    )
    assert text.count("ARG PYTHON_BASE_IMAGE=python:3.12-slim") == 1
    user_at = text.index("USER orchestrator-worker")
    assert text.index("RUN rg --version") > user_at
    assert "docker.sock" not in text and "privileged" not in text


@pytest.mark.skipif(shutil.which("rg") is None, reason="rg not installed locally")
def test_discovery_search_runs_rg_with_fixed_argv_and_no_shell(tmp_path, monkeypatch):
    root = tmp_path / "project"
    (root / "rangekit").mkdir(parents=True)
    (root / "rangekit" / "ranges.py").write_text(
        "def merge_ranges(ranges):\n    return ranges\n", encoding="utf-8"
    )
    calls = []
    real_run = subprocess.run

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(project_observation.subprocess, "run", run)
    request = read_only_discovery.parse_discovery_request(
        json.dumps(
            {
                "action": "search_text",
                "query": "def merge_ranges",
                "paths": ["rangekit"],
            }
        )
    )
    observation = read_only_discovery.execute_discovery_request(root, request)
    assert [(h.path, h.line_number) for h in observation.hits] == [
        ("rangekit/ranges.py", 1)
    ]
    ((argv, kwargs),) = calls
    assert argv[0] == shutil.which("rg") and kwargs["shell"] is False
    assert argv[-3:] == ["--", "def merge_ranges", "rangekit"]


def test_discovery_search_still_fails_closed_without_rg(tmp_path, monkeypatch):
    (tmp_path / "pkg").mkdir()
    monkeypatch.setattr(project_observation.shutil, "which", lambda name: None)
    request = read_only_discovery.DiscoveryRequest(
        action="search_text", query="x", paths=("pkg",)
    )
    with pytest.raises(
        read_only_discovery.DiscoveryContractError,
        match="discovery_search_execution_failed",
    ):
        read_only_discovery.execute_discovery_request(tmp_path, request)
