import hashlib
import json


from app.services.orchestration.policy import PLANNING_REPAIR_TIMEOUT_SECONDS

from app.services.agents.openclaw_service import OpenClawSessionService


def test_openclaw_invocation_metadata_redacts_prompt_and_captures_flags():
    metadata = OpenClawSessionService._openclaw_invocation_metadata(
        full_cmd=[
            "/usr/bin/openclaw",
            "agent",
            "--local",
            "--session-id",
            "planning-repair-123",
            "--message",
            "secret prompt",
            "--json",
            "--timeout",
            "240",
        ],
        prompt="secret prompt",
        timeout_seconds=240,
        cwd="/tmp/isolated",
        invocation_kind="planning-repair",
        isolate_workspace_context=True,
        no_output_timeout_seconds=200,
    )

    assert metadata["executable_path"] == "/usr/bin/openclaw"
    assert metadata["subcommand"] == "agent"
    assert metadata["has_local_flag"] is True
    assert metadata["has_json_flag"] is True
    assert metadata["timeout_arg"] == "240"
    assert metadata["session_id_prefix"] == "planning-repair"
    assert metadata["session_id_shape"] == "planning-repair-000"
    assert metadata["cwd"] == "/tmp/isolated"
    assert metadata["isolate_workspace_context"] is True
    assert metadata["prompt_size"] == len("secret prompt")
    assert metadata["prompt_stage"] == "P6_PROVIDER_BOUND_PROMPT"
    assert (
        metadata["prompt_sha256_12"]
        == hashlib.sha256(b"secret prompt").hexdigest()[:12]
    )
    assert metadata["no_output_timeout_seconds"] == 200
    assert "secret prompt" not in json.dumps(metadata)


def test_phase7f_openclaw_diagnostics_classify_boundary_and_bound_evidence_snapshot():
    assert (
        OpenClawSessionService._diagnostic_invocation_kind("PHASE7F_DEBUG_REPAIR")
        == "debug_repair"
    )
    assert (
        OpenClawSessionService._diagnostic_invocation_kind(
            "BOUNDED_EXECUTION_DEBUG_REPAIR"
        )
        == "debug_repair"
    )
    assert (
        OpenClawSessionService._diagnostic_timeout_boundary("PHASE7F_DEBUG_REPAIR")
        == "debug_repair_wait_for"
    )
    assert (
        OpenClawSessionService._diagnostic_timeout_boundary(
            "BOUNDED_EXECUTION_DEBUG_REPAIR"
        )
        == "debug_repair_wait_for"
    )
    assert OpenClawSessionService._diagnostic_invocation_kind("PLANNING") == "planning"
    assert (
        OpenClawSessionService._diagnostic_timeout_boundary("PLANNING")
        == "planning_wait_for"
    )

    tail = OpenClawSessionService._provider_evidence_partial_snapshot(
        "[tools] read failed\nAuthorization: Bearer abc.def.ghi\npassword=secret",
        None,
    )

    assert "[tools] read failed" in tail
    assert "abc.def.ghi" not in tail
    assert "password=secret" not in tail
    assert "password=<redacted>" in tail


def test_openclaw_repair_diagnostics_summary_includes_stream_timing_fields():
    summary = OpenClawSessionService._stream_diagnostics_summary(
        {
            "duration_seconds": 12.345,
            "timeout_seconds": 90,
            "timed_out": False,
            "cancelled": False,
            "return_code": 0,
            "first_output_after_seconds": 1.2,
            "last_output_after_seconds": 10.5,
            "max_silent_gap_seconds": 4.2,
            "stdout_chars": 120,
            "stderr_chars": 80,
            "output_token_estimate": 50,
            "stdout_lines": 3,
            "stderr_lines": 2,
            "output_channel_used": "stdout",
            "stderr_contains_model_content": False,
            "stderr_contains_only_logs": False,
            "stream_stalled": False,
            "truncated": False,
        }
    )

    assert "duration=12.35s" in summary
    assert "first_output_after=1.20s" in summary
    assert "last_output_after=10.50s" in summary
    assert "max_silent_gap=4.20s" in summary
    assert "stdout_chars=120" in summary
    assert "output_token_estimate=50" in summary
    assert "output_channel_used=stdout" in summary
    assert "stderr_contains_model_content=False" in summary


def test_openclaw_planning_diagnostics_summary_includes_initial_planning_fields():
    summary = OpenClawSessionService._stream_diagnostics_summary(
        {
            "planning_prompt_size": 4096,
            "duration_seconds": 64.55,
            "timeout_seconds": 300,
            "timed_out": False,
            "cancelled": False,
            "return_code": 0,
            "first_output_after_seconds": 2.5,
            "last_output_after_seconds": 64.0,
            "max_silent_gap_seconds": 18.0,
            "stdout_chars": 9000,
            "stderr_chars": 120,
            "output_token_estimate": 2280,
            "stdout_lines": 30,
            "stderr_lines": 2,
            "output_channel_used": "stderr",
            "stderr_contains_model_content": True,
            "stderr_contains_only_logs": False,
            "stream_stalled": True,
            "truncated": True,
            "contract_violation_type": "truncated_multistep_plan_detected",
        }
    )

    assert "planning_prompt_size=4096" in summary
    assert "duration=64.55s" in summary
    assert "first_output_after=2.50s" in summary
    assert "max_silent_gap=18.00s" in summary
    assert "stdout_chars=9000" in summary
    assert "stream_stalled=True" in summary
    assert "output_channel_used=stderr" in summary
    assert "stderr_contains_model_content=True" in summary
    assert "contract_violation_type=truncated_multistep_plan_detected" in summary
