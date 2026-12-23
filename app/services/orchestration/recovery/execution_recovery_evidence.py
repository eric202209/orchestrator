"""Phase 13B-S1: Compact evidence packet for bounded execution recovery.

Contains only the dataclass. No LLM calls are made here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class ExecutionRecoveryEvidence:
    """Compact evidence packet assembled before an execution recovery attempt.

    Built entirely from already-available runtime data — no LLM calls required.
    Maximum total size: ~6000 chars (enforced by field-level truncation).
    """

    # Task identity
    task_title: str
    task_description: str

    # Failure location
    failed_command: str
    exit_code: Optional[int]

    # Output (pre-truncated to field caps)
    stdout_excerpt: str
    stderr_excerpt: str
    traceback_excerpt: str

    # Workspace state
    changed_files: List[str] = field(default_factory=list)
    git_diff_summary: str = ""  # populated in Phase 13B-full
    requested_symbols: List[str] = field(default_factory=list)  # from 10K-c

    # Guards (read-only context, not applied by recovery)
    active_human_guidance: List[str] = field(default_factory=list)  # 13B-full
    validator_rejection_reason: str = ""

    # Derived
    failure_class: str = "unknown"

    @property
    def is_empty(self) -> bool:
        """True when no actionable evidence exists for a recovery patch."""
        return not any(
            [
                self.stdout_excerpt.strip(),
                self.stderr_excerpt.strip(),
                self.traceback_excerpt.strip(),
                self.git_diff_summary.strip(),
            ]
        )

    @property
    def total_chars(self) -> int:
        return (
            len(self.stdout_excerpt)
            + len(self.stderr_excerpt)
            + len(self.traceback_excerpt)
            + len(self.git_diff_summary)
            + len(self.validator_rejection_reason)
        )
