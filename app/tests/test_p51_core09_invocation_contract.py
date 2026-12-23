"""Provider-free CORE-09 invocation contract regressions."""

import asyncio
import shutil
from pathlib import Path

import pytest

from app.config import settings
from app.services.agents.providers import ollama_adapter
from app.services.agents.providers import openai_chat_adapter
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.providers.ollama_adapter import OllamaRuntime
from app.services.agents.runtime_configuration import (
    BackendRole,
    RoleRuntimeConfiguration,
)
from app.services.agents.runtime_invocation import (
    RuntimeInvocationOptions,
    completion_repair_invocation_options,
    debug_repair_invocation_options,
)
from app.services.orchestration.planning.planning_prompts import (
    build_minimal_planning_prompt,
    build_ultra_minimal_planning_prompt,
)
from app.services.orchestration.planning.repair_prompts import (
    build_planning_repair_prompt,
)
from app.services.observability.planning_provider_evidence import (
    inspect_chat_completion_response,
)
from app.services.orchestration.validation import candidate_checks
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.types import CandidateFinding, CandidateValidationResult
from app.services.orchestration.policy import apply_validation_policy


def test_completion_repair_options_resolve_existing_repair_reasoning_policy(
    monkeypatch,
):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_DISABLE_THINKING", True)

    options = completion_repair_invocation_options(max_output_tokens=2048)

    assert options.max_output_tokens == 2048
    assert options.reasoning_enabled is False


def test_completion_repair_explicit_reasoning_override_wins(monkeypatch):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_DISABLE_THINKING", True)

    options = completion_repair_invocation_options(
        max_output_tokens=2048,
        reasoning_enabled=True,
    )

    assert options.reasoning_enabled is True


def test_debug_repair_options_preserve_debug_setting(monkeypatch):
    monkeypatch.setattr(settings, "DEBUG_REPAIR_DISABLE_THINKING", False)

    options = debug_repair_invocation_options(max_output_tokens=2048)

    assert options.reasoning_enabled is True


@pytest.mark.asyncio
async def test_completion_repair_contract_reaches_generic_chat_adapter(
    monkeypatch,
):
    monkeypatch.setattr(
        settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", "http://gateway.test/v1"
    )
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", "")
    monkeypatch.setattr(settings, "PLANNING_DIRECT_BASE_URL", "")
    monkeypatch.setattr(settings, "PLANNING_DIRECT_API_KEY", "")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_DISABLE_THINKING", True)
    captured = {}

    class _Response:
        status_code = 200
        headers = {}
        content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {"content": '{"commands": []}'},
                        "finish_reason": "stop",
                    }
                ]
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            del args
            return False

        async def post(self, url, headers=None, json=None):
            captured.update({"url": url, "json": json})
            return _Response()

    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", _Client)
    runtime = OpenAIChatCompletionsRuntime(
        None,
        session_id=None,
        runtime_configuration=RoleRuntimeConfiguration(
            role=BackendRole.COMPLETION_REPAIR,
            backend_name="openai_chat_completions",
            model_family="qwen-local",
            adaptation_profile="ollama_default",
        ),
    )

    result = await runtime.execute_task(
        "Return one repair step.",
        timeout_seconds=30,
        diagnostic_metadata={"stage": "completion_repair"},
        invocation_options=completion_repair_invocation_options(max_output_tokens=2048),
    )

    assert result["output"] == '{"commands": []}'
    assert captured["json"]["max_tokens"] == 2048
    assert captured["json"]["think"] is False
    assert captured["json"]["enable_thinking"] is False
    assert captured["json"]["chat_template_kwargs"] == {"enable_thinking": False}


@pytest.mark.asyncio
async def test_unknown_generic_chat_endpoint_keeps_provider_default_reasoning(
    monkeypatch,
):
    monkeypatch.setattr(
        settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", "http://gateway.test/v1"
    )
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", "")
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_REASONING_EFFORT", None)
    captured = {}

    class _Response:
        status_code = 200
        headers = {}
        content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {"content": '{"commands": []}'},
                        "finish_reason": "stop",
                    }
                ]
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            del args
            return False

        async def post(self, url, headers=None, json=None):
            captured.update({"url": url, "json": json})
            return _Response()

    class _Lease:
        reservation_uuid = "reservation-generic"
        timeout_seconds = 30

        def finish(self, *args, **kwargs):
            del args, kwargs

    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(
        openai_chat_adapter, "admit_provider_request", lambda *args, **kwargs: _Lease()
    )
    runtime = OpenAIChatCompletionsRuntime(
        None,
        session_id=None,
        runtime_configuration=RoleRuntimeConfiguration(
            role=BackendRole.COMPLETION_REPAIR,
            backend_name="openai_chat_completions",
            model_family="unknown-compatible-model",
            adaptation_profile="ollama_default",
        ),
    )

    result = await runtime.execute_task(
        "Return one repair step.",
        timeout_seconds=30,
        diagnostic_metadata={"stage": "completion_repair"},
        invocation_options=completion_repair_invocation_options(max_output_tokens=2048),
    )

    assert result["output"] == '{"commands": []}'
    assert captured["json"]["max_tokens"] == 2048
    assert "think" not in captured["json"]
    assert "enable_thinking" not in captured["json"]
    assert "chat_template_kwargs" not in captured["json"]
    assert "reasoning_effort" not in captured["json"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reasoning_enabled", "expected_effort"),
    [(False, "low"), (None, None), (True, None)],
)
async def test_configured_reasoning_effort_expresses_disabled_reasoning(
    monkeypatch, reasoning_enabled, expected_effort
):
    monkeypatch.setattr(
        settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", "http://gateway.test/v1"
    )
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", "")
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_REASONING_EFFORT", "low")
    captured = {}

    class _Response:
        status_code = 200
        headers = {}
        content = b"{}"

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {"content": '{"commands": []}'},
                        "finish_reason": "stop",
                    }
                ]
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            del args
            return False

        async def post(self, url, headers=None, json=None):
            captured.update({"url": url, "json": json})
            return _Response()

    class _Lease:
        reservation_uuid = "reservation-effort"
        timeout_seconds = 30

        def finish(self, *args, **kwargs):
            del args, kwargs

    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(
        openai_chat_adapter, "admit_provider_request", lambda *args, **kwargs: _Lease()
    )
    runtime = OpenAIChatCompletionsRuntime(
        None,
        session_id=None,
        runtime_configuration=RoleRuntimeConfiguration(
            role=BackendRole.COMPLETION_REPAIR,
            backend_name="openai_chat_completions",
            model_family="unknown-compatible-model",
            adaptation_profile="ollama_default",
        ),
    )

    await runtime.execute_task(
        "Return one repair step.",
        timeout_seconds=30,
        diagnostic_metadata={"stage": "completion_repair"},
        invocation_options=RuntimeInvocationOptions(
            reasoning_enabled=reasoning_enabled, max_output_tokens=2048
        ),
    )

    assert captured["json"].get("reasoning_effort") == expected_effort
    assert "chat_template_kwargs" not in captured["json"]


def test_official_openai_translation_removes_local_reasoning_keys():
    translated = openai_chat_adapter._official_openai_payload(
        {
            "model": "qwen-local",
            "messages": [],
            "max_tokens": 2048,
            "temperature": 0.0,
            "think": False,
            "enable_thinking": False,
            "chat_template_kwargs": {"enable_thinking": False},
        }
    )

    assert translated["max_completion_tokens"] == 2048
    assert translated["reasoning_effort"] == "low"
    assert translated["store"] is False
    assert not any(
        key in translated
        for key in ("max_tokens", "temperature", "think", "enable_thinking")
    )


@pytest.mark.asyncio
async def test_ollama_translation_serializes_provider_neutral_repair_options(
    monkeypatch,
):
    monkeypatch.setattr(settings, "OLLAMA_BASE_URL", "http://ollama.test")
    captured = {}
    admitted = {}

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    class _Client:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            del args
            return False

        async def post(self, url, json=None, headers=None):
            captured.update({"url": url, "json": json, "headers": headers})
            return _Response()

    class _Lease:
        timeout_seconds = 30

        def finish(self, *args, **kwargs):
            del args, kwargs

    monkeypatch.setattr(ollama_adapter.httpx, "AsyncClient", _Client)

    def _admit(*args, **kwargs):
        del args
        admitted["stage"] = kwargs["stage"]
        return _Lease()

    monkeypatch.setattr(ollama_adapter, "admit_provider_request", _admit)
    runtime = OllamaRuntime(None, session_id=None)

    result = await runtime._chat(
        "system",
        "user",
        diagnostic_metadata={"stage": "completion_repair"},
        invocation_options=completion_repair_invocation_options(max_output_tokens=2048),
    )

    assert result == "ok"
    assert captured["json"]["max_tokens"] == 2048
    assert captured["json"]["think"] is False
    assert captured["json"]["enable_thinking"] is False
    assert captured["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert admitted["stage"] == "completion_repair"


def test_response_contract_classifies_reasoning_only_length_exhaustion():
    observed = inspect_chat_completion_response(
        {
            "choices": [
                {
                    "message": {
                        "content": None,
                        "reasoning_content": "internal reasoning",
                    },
                    "finish_reason": "length",
                }
            ],
            "usage": {"completion_tokens": 2048},
        }
    )

    assert observed["termination_classification"] == ("output_limit_no_usable_answer")
    assert observed["reasoning_only_exhaustion"] is True


@pytest.mark.asyncio
async def test_reasoning_only_length_response_is_successfully_observed_once(
    monkeypatch,
):
    monkeypatch.setattr(
        settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", "http://gateway.test/v1"
    )
    lease_outcomes = []

    class _Lease:
        reservation_uuid = "reservation-1"
        timeout_seconds = 30

        def finish(self, status, *, outcome_code=None):
            lease_outcomes.append((status, outcome_code))

    class _Response:
        status_code = 200
        headers = {}
        content = b'{"choices": [{"message": {"content": null}}]}'

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "reasoning_content": "internal reasoning",
                        },
                        "finish_reason": "length",
                    }
                ],
                "usage": {"completion_tokens": 2048},
            }

    class _Client:
        def __init__(self, *args, **kwargs):
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            del args
            return False

        async def post(self, *args, **kwargs):
            del args, kwargs
            return _Response()

    monkeypatch.setattr(
        openai_chat_adapter, "admit_provider_request", lambda *args, **kwargs: _Lease()
    )
    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", _Client)
    runtime = OpenAIChatCompletionsRuntime(None, session_id=None)

    result = await runtime.execute_task(
        "Return one repair step.",
        timeout_seconds=30,
        invocation_options=completion_repair_invocation_options(max_output_tokens=2048),
    )

    assert result["output"] == ""
    assert result["diagnostics"]["response_outcome_classification"] == (
        "output_limit_no_usable_answer"
    )
    assert result["diagnostics"]["reasoning_only_exhaustion"] is True
    assert len(lease_outcomes) == 1


def test_generic_whitespace_diff_is_advisory_and_not_repairable(tmp_path: Path):
    project_dir = tmp_path / "candidate"
    snapshot = tmp_path / "snapshot"
    project_dir.mkdir()
    snapshot.mkdir()
    (snapshot / "module.py").write_bytes(b"value = 1\n")
    shutil.copy2(snapshot / "module.py", project_dir / "module.py")
    (project_dir / "module.py").write_bytes(b"value = 1  \n")

    finding = candidate_checks._in_process_diff_check(
        project_dir=project_dir,
        change_set={"snapshot_path": str(snapshot)},
        paths=["module.py"],
    )

    assert finding is not None
    assert finding.rule_id == "candidate_diff_check_whitespace_advisory"
    assert finding.severity == "warning"
    assert finding.repairable is False
    assert finding.evidence["classification"] == "generic_whitespace"
    assert (project_dir / "module.py").read_bytes() == b"value = 1  \n"


def test_advisory_whitespace_does_not_admit_completion_repair():
    advisory = candidate_checks._diff_check_finding(
        output="module.py:2: trailing whitespace.\n+value = 1  ",
        evidence={"check": "in_process_diff_check"},
    )
    result = CandidateValidationResult.from_findings(
        profile="implementation", findings=[advisory]
    )

    assert result.status == "accepted"
    assert result.repairable_findings == []
    assert result.findings[0].evidence["classification"] == "generic_whitespace"
    assert (
        apply_validation_policy(result.status, severity="high", stage="task_completion")
        == "accepted"
    )


def test_behavioral_failure_still_admits_repair_alongside_advisory():
    advisory = candidate_checks._diff_check_finding(
        output="module.py:2: trailing whitespace.",
        evidence={"check": "in_process_diff_check"},
    )
    behavioral = CandidateFinding(
        rule_id="focused_pytest_failed",
        source="pytest",
        category="test",
        severity="error",
        attribution="candidate_introduced",
        repairable=True,
        message="Candidate tests failed",
    )
    result = CandidateValidationResult.from_findings(
        profile="implementation", findings=[advisory, behavioral]
    )

    assert result.status == "repair_required"
    assert [finding.rule_id for finding in result.repairable_findings] == [
        "focused_pytest_failed"
    ]


def test_explicit_formatting_requirement_keeps_whitespace_blocking():
    finding = candidate_checks._diff_check_finding(
        output="module.py:2: trailing whitespace.",
        evidence={"check": "in_process_diff_check"},
        whitespace_blocking=True,
    )

    assert finding.rule_id == "candidate_diff_check_failed"
    assert finding.severity == "error"
    assert finding.repairable is True
    assert finding.evidence["whitespace_blocking"] is True


def test_diff_classification_ignores_echoed_source_and_sees_conflict_beyond_display():
    output = ("+source mentions leftover conflict marker\n" * 1000) + (
        "module.py:2000: leftover conflict marker"
    )
    finding = candidate_checks._diff_check_finding(
        output=output,
        evidence={"check": "in_process_diff_check"},
    )

    assert finding.evidence["classification"] == "conflict_marker"
    assert finding.severity == "error"
    assert finding.evidence["output_truncated"] is True


def test_external_diff_classifies_complete_output_before_retention_cap(
    tmp_path, monkeypatch
):
    project_dir = tmp_path / "candidate"
    project_dir.mkdir()
    (project_dir / ".git").mkdir()
    (project_dir / "module.txt").write_text("value = 1\n")
    output = ("+echoed source\n" * 1000) + "module.py:2000: leftover conflict marker"
    seen = {}

    monkeypatch.setattr(
        "app.services.orchestration.execution.sandbox_gateway.sandbox_c2_mode_enabled",
        lambda: False,
    )

    def _execute_command(*, project_dir, command, timeout_seconds):
        del project_dir, timeout_seconds
        seen["command"] = command
        return 1, output

    monkeypatch.setattr(candidate_checks, "_execute_command", _execute_command)
    run = candidate_checks.validate_candidate_delta(
        project_dir=project_dir,
        change_set={"modified_files": ["module.txt"]},
        plan=[],
        task_prompt="Fix it.",
    )

    [finding] = [item for item in run.findings if item.source == "git_diff_check"]
    assert seen["command"] == "git diff --check -- module.txt"
    assert finding.evidence["classification"] == "conflict_marker"
    assert finding.evidence["output_truncated"] is True
    assert finding.repairable is True


def test_incomplete_external_diff_diagnostic_remains_unknown_blocking(
    tmp_path, monkeypatch
):
    project_dir = tmp_path / "candidate"
    project_dir.mkdir()
    (project_dir / ".git").mkdir()
    (project_dir / "module.txt").write_text("value = 1\n")
    monkeypatch.setattr(
        "app.services.orchestration.execution.sandbox_gateway.sandbox_c2_mode_enabled",
        lambda: False,
    )
    monkeypatch.setattr(
        candidate_checks,
        "_execute_command",
        lambda **kwargs: (1, ""),
    )

    run = candidate_checks.validate_candidate_delta(
        project_dir=project_dir,
        change_set={"modified_files": ["module.txt"]},
        plan=[],
        task_prompt="Fix it.",
    )

    [finding] = [item for item in run.findings if item.source == "git_diff_check"]
    assert finding.evidence["classification"] == "unknown"
    assert finding.severity == "error"
    assert finding.repairable is True


def test_editorconfig_declaration_is_not_treated_as_admitted_policy(tmp_path: Path):
    (tmp_path / ".editorconfig").write_text("[*]\ntrim_trailing_whitespace = true\n")

    policy = candidate_checks.discover_candidate_static_policy(tmp_path)

    assert policy.black_admitted is False
    assert policy.flake8_admitted is False


def test_whitespace_blocking_requires_an_existing_admitted_requirement():
    policy = candidate_checks.CandidateStaticPolicy()

    assert (
        candidate_checks._whitespace_requirement_is_applicable(
            task_prompt="Fix the implementation.",
            acceptance_task_prompt=None,
            static_policy=policy,
        )
        is False
    )
    assert (
        candidate_checks._whitespace_requirement_is_applicable(
            task_prompt="The acceptance requirement is git diff --check.",
            acceptance_task_prompt=None,
            static_policy=policy,
        )
        is True
    )


@pytest.mark.parametrize(
    "task_prompt",
    (
        "Do not run git diff --check.",
        "Preserve trailing spaces inside Markdown files.",
        "Historical context: the formatting command was used previously.",
    ),
)
def test_ambiguous_or_negative_formatting_mentions_do_not_admit_blocking(
    task_prompt,
):
    assert (
        candidate_checks._whitespace_requirement_is_applicable(
            task_prompt=task_prompt,
            acceptance_task_prompt=None,
            static_policy=candidate_checks.CandidateStaticPolicy(),
        )
        is False
    )


def test_b4_uses_one_to_four_steps_and_preserves_accepted_bounds(tmp_path: Path):
    prompt_args = {
        "task_description": "Inspect and verify the workspace.",
        "project_dir": tmp_path,
    }
    prompts = (
        build_minimal_planning_prompt(**prompt_args),
        build_ultra_minimal_planning_prompt(**prompt_args),
        build_planning_repair_prompt(
            task_description="Inspect and verify the workspace.",
            malformed_output="[]",
            project_dir=tmp_path,
        ),
    )

    assert all("one to four" in prompt for prompt in prompts)
    assert all("2 to 4" not in prompt for prompt in prompts)

    one_step = [
        {
            "step_number": 1,
            "description": "Inspect the workspace",
            "commands": ["true"],
            "verification": "true",
            "rollback": None,
            "expected_files": [],
            "ops": [],
        }
    ]
    assert ValidatorService.validate_plan_schema(one_step)["valid"] is True

    five_steps = [dict(one_step[0], step_number=index) for index in range(1, 6)]
    outcome = ValidatorService.validate_plan(
        five_steps,
        output_text="[]",
        task_prompt="Inspect the workspace.",
        execution_profile="planning",
    )
    assert outcome.repairable is True
    assert any("max: 4" in reason for reason in outcome.reasons)
