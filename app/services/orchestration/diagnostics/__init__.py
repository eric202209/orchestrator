"""Diagnostics capsules and failure classifiers for orchestration."""

from .debug_feedback import (
    DebugFeedbackEnvelope,
    build_debug_feedback_envelope,
    classify_debug_failure,
)
from .evidence_capsule import WorkspaceEvidenceCapsule, collect_workspace_evidence

__all__ = [
    "DebugFeedbackEnvelope",
    "WorkspaceEvidenceCapsule",
    "build_debug_feedback_envelope",
    "classify_debug_failure",
    "collect_workspace_evidence",
]
