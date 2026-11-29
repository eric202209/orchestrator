"""P44-CORE-01-R1 R1-C: a typed refusal ends its attempt for good.

The CORE-01 refusal terminal returns ``{"status": "failed", "reason":
"verification_*"}``. The Worker pauses the Session for every reason other
than ``verification_failed`` (the existing branch, shared with
``max_attempts_reached`` and ``debug_parse_error``) and revokes autonomous
continuation for an E3 dispatch. What keeps the paused Session from
re-running the refused action on the old attempt is that the attempt itself
is terminal: its TaskExecution is FAILED, so the Sandbox attempt authority
(used for every C2 verification and structured file operation) refuses it.
A resume mints a new TaskExecution and Session generation.
"""

from __future__ import annotations

import pytest

from app.models import Session as SessionModel, TaskExecution, TaskStatus
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxAuthorityError,
    SandboxExecutionContext,
    SandboxGatewayOutcome,
    resolve_attempt_authority,
)
from app.tests.test_p44_core01_typed_refusal_routing import (
    PYTEST,
    _gateway,
    _loop,
    _run,
    c2_env,  # noqa: F401  (fixture)
)


@pytest.mark.parametrize(
    ("outcome", "reason", "category"),
    [
        (
            SandboxGatewayOutcome(False, "host_unavailable"),
            "verification_infrastructure_unavailable",
            "runtime_error",
        ),
        (
            SandboxGatewayOutcome(False, "stale_attempt"),
            "verification_authority_refused",
            "runtime_error",
        ),
    ],
)
def test_c2_refusal_leaves_a_terminal_attempt_without_authority(
    db_session, tmp_path, monkeypatch, c2_env, outcome, reason, category  # noqa: F811
):
    gateway = _gateway(monkeypatch, [outcome])
    ctx, execution, runtime, debug_runtime, restores, _ = _loop(
        db_session, tmp_path, monkeypatch, verification=PYTEST
    )

    result = _run(ctx)

    assert result["status"] == "failed"
    assert result["reason"] == reason
    # No retry, recovery or repair call; the workspace is restored once.
    assert len(gateway.calls) == 1
    assert runtime.prompts == [] and debug_runtime.prompts == []
    assert restores == [reason]

    db_session.expire_all()
    attempt = db_session.get(TaskExecution, execution.id)
    session = db_session.get(SessionModel, ctx.session_id)
    assert attempt.status == TaskStatus.FAILED
    assert attempt.failure_category == category
    # The loop persists a failed Session; the Worker's existing branch then
    # pauses it (operator-resumable, not autonomously continued).
    assert session.status == "failed"
    assert not session.is_active

    # The old attempt can no longer execute or mutate through the route.
    with pytest.raises(SandboxAuthorityError, match="task_execution_not_running"):
        resolve_attempt_authority(
            SandboxExecutionContext(
                db=db_session,
                task_execution_id=execution.id,
                session_id=ctx.session_id,
                task_id=ctx.task_id,
                session_instance_id=session.instance_id,
            )
        )
