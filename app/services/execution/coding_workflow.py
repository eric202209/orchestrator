"""Which of the two coding workflows a Task and each of its attempts use.

The operator chooses per Task; without a choice it is the default. An
attempt keeps the workflow it was started with, in its immutable dispatch
invocation, and its continuations take it from there. Nothing falls back.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Task,
    TaskExecution,
    WorkflowBudget,
    WorkflowTaskExecutionBinding,
)

PLAN = "plan"
ITERATIVE = "iterative"
# For a Task without a choice. Finished attempts keep what they were started with,
# so this is the only value a change of the default needs here.
DEFAULT_WORKFLOW = PLAN
# Recorded in the budgets of finished attempts; the name is history, not a state.
ITERATIVE_POLICY_ID = "p52-iterative-experiment"
INVOCATION_KEY = "coding_workflow"

_BACKEND_HELP = {
    "direct_ollama": (
        "Ollama also answers in the OpenAI format: set "
        "EXECUTION_BACKEND=openai_chat_completions and "
        "OPENAI_CHAT_COMPLETIONS_BASE_URL to its /v1 address"
    ),
}
_OTHER_BACKEND_HELP = (
    "Set EXECUTION_BACKEND=openai_chat_completions with a server that supports tool "
    "calls, such as vLLM, llama.cpp, Ollama's /v1 address or a hosted service"
)


def _was_iterative(db: Session, task_execution_id: int) -> bool:
    """Attempts from before the choice was recorded have only their budget."""

    try:
        return (
            db.query(WorkflowBudget.policy_id)
            .join(
                WorkflowTaskExecutionBinding,
                WorkflowTaskExecutionBinding.workflow_uuid
                == WorkflowBudget.workflow_uuid,
            )
            .filter(WorkflowTaskExecutionBinding.task_execution_id == task_execution_id)
            .scalar()
            == ITERATIVE_POLICY_ID
        )
    except SQLAlchemyError:  # an installation without the budget tables
        return False


def task_workflow(db: Session, task: Task) -> str:
    """The workflow of the Task's next new attempt."""

    if task.coding_workflow:
        return task.coding_workflow
    latest = (
        db.query(TaskExecution.id)
        .filter(
            TaskExecution.task_id == task.id,
            TaskExecution.dispatch_invocation.isnot(None),
        )
        .order_by(TaskExecution.id.desc())
        .limit(1)
        .scalar()
    )
    if latest and _was_iterative(db, latest):
        return ITERATIVE
    return DEFAULT_WORKFLOW


def attempt_workflow(db: Session, attempt: TaskExecution) -> str:
    """The workflow this attempt was started with, whatever the Task says now."""

    invocation = attempt.dispatch_invocation
    if isinstance(invocation, dict):
        if INVOCATION_KEY in invocation:
            return invocation[INVOCATION_KEY]
        return ITERATIVE if _was_iterative(db, attempt.id) else PLAN
    # Not a managed attempt: what the operator chose still counts.
    task = db.query(Task).filter(Task.id == attempt.task_id).first()
    return task.coding_workflow or DEFAULT_WORKFLOW


def new_attempt_workflow(
    db: Session, task: Task, parent_task_execution_id: int | None
) -> str:
    parent = (
        db.get(TaskExecution, parent_task_execution_id)
        if parent_task_execution_id
        else None
    )
    return attempt_workflow(db, parent) if parent else task_workflow(db, task)


def unsupported_reason(
    db: Session, workflow: str, *, execution_profile: Any
) -> str | None:
    """Why this installation cannot run the workflow, with what to change."""

    if workflow != ITERATIVE:
        return None
    from app.services.agents.agent_backends import get_backend_descriptor
    from app.services.agents.agent_runtime import resolve_backend_name_for_role
    from app.services.agents.runtime_configuration import BackendRole

    refused = "The iterative workflow cannot run here: "
    if not settings.WORKFLOW_BUDGET_ENFORCEMENT_ENABLED:
        return refused + (
            "its request limits are not enforced. Set "
            "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED=true and the WORKFLOW_BUDGET values, "
            "or choose the Plan workflow."
        )
    if (execution_profile or "full_lifecycle") != "full_lifecycle":
        return refused + (
            f"it needs the execution profile full_lifecycle, not {execution_profile}."
        )
    name = resolve_backend_name_for_role(db, BackendRole.EXECUTION)
    descriptor = get_backend_descriptor(name)
    if not descriptor.capabilities.supports_tool_conversation:
        return refused + (
            f"the execution backend {name} has no conversation with tool calls. "
            f"{_BACKEND_HELP.get(name, _OTHER_BACKEND_HELP)}, "
            "or choose the Plan workflow."
        )
    return None
