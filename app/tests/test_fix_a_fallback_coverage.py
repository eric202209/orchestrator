from __future__ import annotations

from app.services.orchestration.phases.planning_support import (
    _PlanningRetryState,
    _planning_root_cause_from_immediate_repair_issues,
)


def _repaired_state() -> _PlanningRetryState:
    state = _PlanningRetryState()
    state.repair_prompt_used = True
    return state


# ---------------------------------------------------------------------------
# 1. empty_replace_old_text_steps repair eligibility
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 2. Stale/empty replace fires with compatible co-issues
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 3. Incompatible issue combinations terminalize (return None from replace path)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 4. Validator-path second repair preserves blocking context
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 5. Repair budget is unchanged
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 6. Root cause mapping updated for empty_replace
# ---------------------------------------------------------------------------


def test_root_cause_from_immediate_issues_maps_empty_replace_to_stale_replace():
    assert (
        _planning_root_cause_from_immediate_repair_issues(
            {"empty_replace_old_text_steps": [1]}
        )
        == "stale_replace"
    )


def test_root_cause_from_immediate_issues_maps_stale_replace_to_stale_replace():
    assert (
        _planning_root_cause_from_immediate_repair_issues(
            {"stale_replace_ops_steps": [1]}
        )
        == "stale_replace"
    )


# ---------------------------------------------------------------------------
# 7. Regression: existing non-replace mixed classes still terminalize
# ---------------------------------------------------------------------------
