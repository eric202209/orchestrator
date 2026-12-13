"""Read-only compatibility surface for the retired Execution Recovery route."""

from __future__ import annotations

from typing import Any


class ExecutionRecoveryService:
    """Keep legacy callers fail-closed without side effects."""

    @staticmethod
    def attempt_recovery(**_kwargs: Any) -> dict[str, str]:
        return {"status": "skipped", "reason": "legacy_execution_recovery_retired"}
