"""Tests for OrchestrationContext Protocol."""

from __future__ import annotations


from app.services.orchestration.context.assembly import (
    OrchestrationContext,
)
from app.services.orchestration.types import OrchestrationRunContext


class TestOrchestrationContextProtocol:
    def test_orchestration_run_context_satisfies_protocol(self):
        """OrchestrationRunContext instance must satisfy OrchestrationContext at runtime."""
        from unittest.mock import MagicMock

        ctx = OrchestrationRunContext(
            db=MagicMock(),
            session=MagicMock(),
            project=MagicMock(),
            task=MagicMock(),
            session_task_link=MagicMock(),
            session_id=1,
            task_id=1,
            prompt="x",
            timeout_seconds=60,
            execution_profile="balanced",
            validation_profile="standard",
            runs_in_canonical_baseline=False,
            orchestration_state=MagicMock(),
            runtime_service=MagicMock(),
            task_service=MagicMock(),
            logger=MagicMock(),
            emit_live=MagicMock(),
            error_handler=MagicMock(),
        )
        assert isinstance(ctx, OrchestrationContext)

    def test_protocol_fields(self):
        """Protocol requires the 5 fields context_assembly uses."""
        required = {
            "orchestration_state",
            "db",
            "execution_profile",
            "prompt",
            "workflow_profile",
        }
        proto_members = set(OrchestrationContext.__protocol_attrs__)
        assert required <= proto_members

    def test_workflow_profile_default_on_run_context(self):
        """workflow_profile defaults to 'default' on OrchestrationRunContext."""
        import types as stdlib_types
        from unittest.mock import MagicMock

        ctx = OrchestrationRunContext(
            db=MagicMock(),
            session=MagicMock(),
            project=MagicMock(),
            task=MagicMock(),
            session_task_link=MagicMock(),
            session_id=1,
            task_id=1,
            prompt="do thing",
            timeout_seconds=60,
            execution_profile="balanced",
            validation_profile="standard",
            runs_in_canonical_baseline=False,
            orchestration_state=MagicMock(),
            runtime_service=MagicMock(),
            task_service=MagicMock(),
            logger=MagicMock(),
            emit_live=MagicMock(),
            error_handler=MagicMock(),
        )
        assert ctx.workflow_profile == "default"

    def test_workflow_profile_assignable(self):
        """workflow_profile can be set to a non-default value."""
        from unittest.mock import MagicMock

        ctx = OrchestrationRunContext(
            db=MagicMock(),
            session=MagicMock(),
            project=MagicMock(),
            task=MagicMock(),
            session_task_link=MagicMock(),
            session_id=1,
            task_id=1,
            prompt="x",
            timeout_seconds=60,
            execution_profile="fast",
            validation_profile="standard",
            runs_in_canonical_baseline=False,
            orchestration_state=MagicMock(),
            runtime_service=MagicMock(),
            task_service=MagicMock(),
            logger=MagicMock(),
            emit_live=MagicMock(),
            error_handler=MagicMock(),
        )
        ctx.workflow_profile = "greenfield"
        assert ctx.workflow_profile == "greenfield"
