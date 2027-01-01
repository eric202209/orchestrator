"""Review policy for task execution change sets.

This module owns governance outcomes. Validators and change-set builders provide
facts; this module maps those facts to auto-promote or hold-for-review behavior.
"""

from __future__ import annotations

from datetime import UTC, datetime
from collections.abc import Mapping
from typing import Any, Optional

CHANGE_SET_REVIEW_POLICY_VERSION = "phase9m.change_set_review.v1"
_SUPPORTED_WORKSPACE_REVIEW_POLICIES = {
    "auto_publish_all",
    "hold_nontrivial",
    "hold_all",
}
_LOW_RISK_WORKFLOW_PROFILES = {
    "docs_only",
    "docs_static",
    "static_content",
    "static_site",
}
_SOURCE_RISK_WARNING_FLAGS = {
    "config_files_changed",
    "deleted_files",
    "dependency_files_changed",
    "more_than_10_changed_files",
    "secret_path_write",
    "security_high_risk_command",
}


def _contract_mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _int_or_zero(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _string_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value if str(item).strip()]
    return [str(value)]


def known_failure_refusal(evidence: Any) -> Optional[str]:
    """Why a candidate that is known to fail its checks cannot be published.

    ``evidence`` is a review decision, or the validation evidence of the
    Completion verdict. It counts the tests the candidate added, those that pass
    on the original project, and type errors that the original project does not
    have. Not among them: older failures, results that
    could not be established, and an original test the candidate itself changed.
    The reviewer decides about these.
    """

    behavior = _contract_mapping(
        _contract_mapping(evidence).get("task_behavior_verification")
    )
    kinds = ("new_failures", "own_failing_tests")
    failing = [test for kind in kinds for test in _string_list(behavior.get(kind))]
    types = _type_error_refusal(_contract_mapping(behavior.get("type_check")))
    if not failing:
        return types
    left_out = _contract_mapping(behavior.get("not_named"))
    count = len(failing) + sum(_int_or_zero(left_out.get(kind)) for kind in kinds)
    # One name per function: a parameter can be a whole document.
    named = list(dict.fromkeys(test.partition("[")[0] for test in failing))
    return (
        f"{count} test(s) fail that this change added or that pass without it: "
        f"{', '.join(named[:5])}. Use Request Changes to have the change "
        "corrected, or the test if the Task asks for the new behavior"
        + (f". Also: {types}" if types else "")
    )


def _type_error_refusal(type_check: dict[str, Any]) -> Optional[str]:
    errors = [_contract_mapping(item) for item in type_check.get("new_errors") or ()]
    if not errors:
        return None
    count = max(_int_or_zero(type_check.get("new_count")), len(errors))
    named = dict.fromkeys(
        f"{item.get('path')}:{item.get('line')} (TS{item.get('code')})"
        for item in errors
    )
    return (
        f"{count} type error(s) that the original project does not have: "
        f"{', '.join(list(named)[:5])}. Use Request Changes to have them corrected"
    )


def evaluator_refusal(review_decision: Any) -> Optional[str]:
    if _contract_mapping(review_decision).get("evaluator_pending"):
        return "Evaluator assessment is still pending for this change set"
    return None


def acceptance_refusal(review_decision: Any) -> Optional[str]:
    """What in its own review record prevents accepting a candidate, or None.

    For every interface to show. Accept checks the same again, and also the state
    of the Task and the project.
    """

    return evaluator_refusal(review_decision) or known_failure_refusal(review_decision)


def _normalize_workspace_review_policy(value: str) -> str:
    policy = str(value or "").strip() or "hold_nontrivial"
    if policy not in _SUPPORTED_WORKSPACE_REVIEW_POLICIES:
        return "hold_nontrivial"
    return policy


def _normalize_evaluator_evidence(value: Optional[dict[str, Any]]) -> dict[str, Any]:
    if not value:
        return {}
    return {
        key: value[key]
        for key in sorted(value)
        if key in {"confidence", "verdict", "risk_notes", "artifact_refs"}
    }


def decide_change_set_review(
    change_set: Optional[dict[str, Any]],
    *,
    workspace_review_policy: str,
    workflow_profile: Optional[str] = None,
    evaluator_evidence: Optional[dict[str, Any]] = None,
    template_review_policy: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Return the governance decision for a task execution change set.

    The legacy fields are intentionally preserved because API/UI and persisted
    ``TaskExecutionChangeSet.review_decision`` consumers already read them.
    Evaluator evidence is shadow-only in this phase.
    """

    payload = change_set or {}
    policy = _normalize_workspace_review_policy(workspace_review_policy)
    warning_flags = _string_list(payload.get("warning_flags"))
    changed_count = _int_or_zero(payload.get("changed_count"))
    workflow_profile_name = str(workflow_profile or "").strip() or None
    evaluator = _normalize_evaluator_evidence(evaluator_evidence)
    review_required_before_contract = held_for_review = policy == "hold_all" or (
        policy == "hold_nontrivial" and bool(warning_flags)
    )

    reason = None
    if held_for_review:
        reason = (
            "hold_all_review_required"
            if policy == "hold_all"
            else "nontrivial_change_set_review_required"
        )

    warning_allowed_by_profile = (
        held_for_review
        and policy == "hold_nontrivial"
        and workflow_profile_name in _LOW_RISK_WORKFLOW_PROFILES
        and not set(warning_flags).intersection(_SOURCE_RISK_WARNING_FLAGS)
    )
    if warning_allowed_by_profile:
        held_for_review = False
        reason = "low_risk_profile_warning_allowed"

    # Template review policy overrides — applied after workspace policy.
    # hold_if conditions have highest priority; auto_promote_if can release a hold.
    template_signal: dict[str, Any] = {}
    if template_review_policy:
        from app.services.orchestration.workflow_templates import (
            _AUTO_PROMOTE_CONDITIONS,
            _HOLD_CONDITIONS,
        )

        wf_set = set(warning_flags)
        hold_if = template_review_policy.get("hold_if") or []
        auto_promote_if = template_review_policy.get("auto_promote_if") or []
        auto_promote_eligible = template_review_policy.get(
            "auto_promote_eligible", True
        )
        allowed_ops = template_review_policy.get("allowed_ops") or []

        # auto_promote_eligible=False: always hold regardless of conditions.
        if auto_promote_eligible is False:
            held_for_review = True
            warning_allowed_by_profile = False
            reason = "template_auto_promote_not_eligible"
            template_signal = {
                "triggered_hold_conditions": ["auto_promote_eligible_false"],
                "failed_auto_promote_conditions": [],
            }
        else:
            # Unknown condition names fail-closed: unknown hold_if → triggers hold;
            # unknown auto_promote_if → blocks auto-promote.
            triggered_hold = [
                c for c in hold_if if _HOLD_CONDITIONS.get(c, lambda _: True)(wf_set)
            ]
            failed_promote = [
                c
                for c in auto_promote_if
                if not _AUTO_PROMOTE_CONDITIONS.get(c, lambda _: False)(wf_set)
            ]
            template_signal = {
                "triggered_hold_conditions": triggered_hold,
                "failed_auto_promote_conditions": failed_promote,
            }
            if triggered_hold:
                held_for_review = True
                warning_allowed_by_profile = False
                reason = "template_hold_condition_triggered"
            elif not failed_promote and held_for_review and policy == "hold_nontrivial":
                held_for_review = False
                reason = "template_auto_promote_conditions_met"

        # allowed_ops enforcement: read-only templates must not produce mutations.
        # Always surface the violation even when already held for another reason,
        # so the operator signal is never hidden behind a generic hold.
        _read_only_template = bool(allowed_ops) and set(allowed_ops) == {"read_file"}
        if _read_only_template and changed_count > 0:
            held_for_review = True
            warning_allowed_by_profile = False
            reason = "template_allowed_ops_violation"
            template_signal = {
                **template_signal,
                "allowed_ops_violation": True,
            }

    # P50-CORE-19-R1: deleting published files needs an operator's
    # candidate-bound consent, which no automatic path can supply. Hold every
    # deleting Candidate whole, whatever the workspace policy, profile or
    # template would otherwise release.
    if not held_for_review and (
        _string_list(payload.get("deleted_files")) or "deleted_files" in warning_flags
    ):
        held_for_review = True
        warning_allowed_by_profile = False
        reason = "deletion_consent_required"
    outcome = "hold_for_review" if held_for_review else "auto_promote"
    if warning_allowed_by_profile:
        outcome = "allow_with_warning"
    blocking_findings = warning_flags if held_for_review else []

    return {
        "workspace_review_policy": policy,
        "held_for_review": held_for_review,
        "reason": reason,
        "changed_count": changed_count,
        "warning_flags": warning_flags,
        "outcome": outcome,
        "policy_version": CHANGE_SET_REVIEW_POLICY_VERSION,
        "workflow_profile": workflow_profile_name,
        "blocking_findings": blocking_findings,
        "warning_findings": warning_flags,
        "evidence_refs": [],
        "evaluator_evidence": evaluator,
        "evaluator_influence": "shadow" if evaluator else "none",
        "template_signal": template_signal,
        # Kept for readers of stored decisions. A planning contract describes the
        # work; it has no say in review or publication.
        "contract_resolution": "absent",
        "policy_source": "workspace_review_policy",
        "registered_contract_id": None,
        "registered_contract_version": None,
        "registered_scenario_id": None,
        "registered_review_expectation": None,
        "registered_publication_expectation": None,
        "review_required_before_contract": review_required_before_contract,
        "stronger_safety_override": False,
        "publication_required": None,
        "publication_allowed": True,
        "publication_eligible": not held_for_review,
    }


def build_operator_override_metadata(
    *,
    action: str,
    reason: str,
    task_execution_id: int,
    change_set: Optional[dict[str, Any]],
    operator: Optional[str] = None,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build durable metadata for manual governance transitions."""

    payload = change_set or {}
    review_decision = payload.get("review_decision") or {}
    metadata = {
        "schema": "openclaw.review_policy.operator_override.v1",
        "action": action,
        "override_reason": reason,
        "operator": operator,
        "task_execution_id": task_execution_id,
        "change_set_id": payload.get("change_set_id"),
        "previous_outcome": review_decision.get("outcome"),
        "previous_held_for_review": review_decision.get("held_for_review"),
        "previous_reason": review_decision.get("reason"),
        "previous_review_decision": review_decision,
        "policy_version": review_decision.get("policy_version"),
        "overridden_at": datetime.now(UTC).isoformat(),
    }
    if extra:
        metadata.update(extra)
    return metadata
