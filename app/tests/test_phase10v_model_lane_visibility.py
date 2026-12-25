"""Phase 10V: Model-lane routing and operator recovery UX tests."""

from __future__ import annotations

from pathlib import Path

from app.services.orchestration.phases.planning_support import (
    _extract_stale_old_text_from_plan,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.normalization import (
    normalize_stale_replace_ops_to_small_file_writes,
)
from app.services.session.session_inspection_service import (
    _RECOVERY_ACTION_MAP,
    _extract_model_lane_limitation,
    _stronger_lane_summary,
    _stronger_lane_available,
)
from app.config import settings


# --- V1: Operator visibility ---


def test_recovery_action_map_has_model_lane_limitation_entry():
    assert "model_lane_limitation" in _RECOVERY_ACTION_MAP
    actions = _RECOVERY_ACTION_MAP["model_lane_limitation"]
    action_names = [a["action"] for a in actions]
    assert "diagnostics" in action_names
    assert "retry_stronger_lane" in action_names
    assert "rollback" in action_names


def test_model_lane_limitation_action_requires_stronger_lane_flag():
    actions = _RECOVERY_ACTION_MAP["model_lane_limitation"]
    retry = next(a for a in actions if a["action"] == "retry_stronger_lane")
    assert retry.get("requires_stronger_lane") is True


def test_review_manually_is_primary_in_model_lane_action_map():
    actions = _RECOVERY_ACTION_MAP["model_lane_limitation"]
    primary = next(a for a in actions if a["variant"] == "primary")
    assert primary["action"] == "diagnostics"


def test_extract_model_lane_limitation_from_error_string():
    error = (
        "Planning repair still produced invalid commands: stale_replace_ops_steps=['2']; "
        "model_lane_limitation=repeated_stale_exact_patch_after_capsule; runtime_rewrite_added=false"
    )
    result = _extract_model_lane_limitation(error)
    assert result == "repeated_stale_exact_patch_after_capsule"


def test_extract_model_lane_limitation_from_bucket_marker():
    error = "model_lane_repeated_stale_exact_patch was triggered after bounded repair"
    result = _extract_model_lane_limitation(error)
    assert result == "repeated_stale_exact_patch_after_capsule"


def test_extract_model_lane_limitation_returns_none_for_unrelated_error():
    error = "Planning failed: json_parse_failed: unexpected token"
    result = _extract_model_lane_limitation(error)
    assert result is None


def test_extract_model_lane_limitation_handles_empty():
    assert _extract_model_lane_limitation(None) is None
    assert _extract_model_lane_limitation("") is None


# --- V2: Capability lane labeling ---


def test_stronger_lane_available_returns_false_when_unconfigured(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_SECONDARY_BACKEND", None)

    # Without AGENT_SECONDARY_BACKEND configured, should return False
    assert _stronger_lane_available() is False


def test_stronger_lane_summary_represents_unavailable_lane(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_SECONDARY_BACKEND", None)

    summary = _stronger_lane_summary()

    assert summary["configured"] is False
    assert summary["available"] is False
    assert summary["label"] == "unavailable"
    assert summary["capability_traits"]["configured_available"] is False


def test_stronger_lane_summary_rejects_unknown_backend(monkeypatch):
    monkeypatch.setattr(settings, "AGENT_SECONDARY_BACKEND", "unknown_backend")

    summary = _stronger_lane_summary()

    assert summary["configured"] is True
    assert summary["available"] is False
    assert summary["label"] == "unsupported"


def test_governed_escalation_can_disable_direct_planning_shortcut():
    class Runtime:
        _disable_direct_planning = True

        def get_backend_metadata(self):
            return {"backend": "direct_ollama"}

    assert (
        PlannerService._should_try_direct_no_thinking_planning(
            Runtime(), prompt_chars=100
        )
        is False
    )


def test_direct_ollama_skips_direct_no_thinking_planning_by_default(monkeypatch):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_ENABLED", True)
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", "http://localhost/v1")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_MODEL", "qwen3-coder:30b")
    monkeypatch.setattr(
        settings, "PLANNING_DIRECT_NO_THINKING_FOR_DIRECT_OLLAMA", False
    )

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "direct_ollama"}

    assert (
        PlannerService._should_try_direct_no_thinking_planning(
            Runtime(), prompt_chars=100
        )
        is False
    )


def test_direct_ollama_direct_no_thinking_planning_is_config_gated(monkeypatch):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_ENABLED", True)
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", "http://localhost/v1")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_MODEL", "qwen3-coder:30b")
    monkeypatch.setattr(settings, "PLANNING_DIRECT_NO_THINKING_FOR_DIRECT_OLLAMA", True)

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "direct_ollama"}

    assert (
        PlannerService._should_try_direct_no_thinking_planning(
            Runtime(), prompt_chars=100
        )
        is True
    )


def test_local_openclaw_still_uses_direct_no_thinking_planning(monkeypatch):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_ENABLED", True)
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", "http://localhost/v1")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_MODEL", "qwen-local")
    monkeypatch.setattr(
        settings, "PLANNING_DIRECT_NO_THINKING_FOR_DIRECT_OLLAMA", False
    )

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "local_openclaw"}

    assert (
        PlannerService._should_try_direct_no_thinking_planning(
            Runtime(), prompt_chars=100
        )
        is True
    )


# --- V4: No source mutation before safe stop ---


def test_stale_replace_normalization_does_not_mutate_multi_function_file(
    tmp_path: Path,
):
    """normalize_stale_replace_ops_to_small_file_writes must not write
    when the target file has multiple functions (guards prevent conversion)."""
    target = tmp_path / "calculator.py"
    original_content = (
        "def calculate_totals(entries):\n"
        "    return sum(e['amount'] for e in entries)\n"
        "\n"
        "def calculate_refunds(entries):\n"
        "    return sum(e.get('refund', 0) for e in entries)\n"
        "\n"
        "def net_balance(entries):\n"
        "    return calculate_totals(entries) - calculate_refunds(entries)\n"
    )
    target.write_text(original_content, encoding="utf-8")

    plan = [
        {
            "step_number": 2,
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "calculator.py",
                    "old": "reimbursable_total -= refund_amount",
                    "new": "reimbursable_total = max(0, reimbursable_total - refund_amount)",
                }
            ],
        }
    ]

    normalized, details = normalize_stale_replace_ops_to_small_file_writes(
        plan, project_dir=tmp_path
    )

    # The file must not have been converted (multiple functions → guards prevent it)
    assert details["changed"] is False
    assert target.read_text(encoding="utf-8") == original_content
    # The op must still be replace_in_file (not converted to write_file)
    op = normalized[0]["ops"][0]
    assert op["op"] == "replace_in_file"


def test_stale_replace_normalization_does_not_mutate_when_old_text_absent_from_large_file(
    tmp_path: Path,
):
    """Normalization must not write to files exceeding the line-count guard."""
    target = tmp_path / "ledger.py"
    lines = ["def func_{}(): pass\n".format(i) for i in range(90)]
    target.write_text("".join(lines), encoding="utf-8")

    plan = [
        {
            "step_number": 1,
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "ledger.py",
                    "old": "reimbursable_total -= refund_amount",
                    "new": "reimbursable_total = max(0, reimbursable_total - refund_amount)",
                }
            ],
        }
    ]

    _, details = normalize_stale_replace_ops_to_small_file_writes(
        plan, project_dir=tmp_path
    )
    assert details["changed"] is False


# --- V4: Prompt size budget ---


# --- V3: Rerun payload evidence ---


def test_extract_stale_old_text_returns_matching_ops():
    plan = [
        {
            "step_number": 2,
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/calculator.py",
                    "old": "reimbursable_total -= refund_amount",
                    "new": "reimbursable_total = max(0, reimbursable_total - refund_amount)",
                }
            ],
        },
        {
            "step_number": 3,
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/other.py",
                    "old": "other_old_text",
                    "new": "other_new_text",
                }
            ],
        },
    ]
    result = _extract_stale_old_text_from_plan(plan, stale_step_numbers=[2])
    assert result == ["reimbursable_total -= refund_amount"]


def test_extract_stale_old_text_ignores_non_stale_steps():
    plan = [
        {
            "step_number": 1,
            "ops": [{"op": "run_command", "command": "pytest"}],
        },
        {
            "step_number": 2,
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/calc.py",
                    "old": "stale text",
                    "new": "new text",
                }
            ],
        },
    ]
    result = _extract_stale_old_text_from_plan(plan, stale_step_numbers=[1])
    assert result == []


def test_extract_stale_old_text_returns_empty_for_none_inputs():
    assert _extract_stale_old_text_from_plan(None, None) == []
    assert _extract_stale_old_text_from_plan([], [2]) == []
    assert (
        _extract_stale_old_text_from_plan([{"step_number": 2, "ops": []}], None) == []
    )
