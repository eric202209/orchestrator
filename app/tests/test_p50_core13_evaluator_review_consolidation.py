"""P50-CORE-13 provider-free controls: evaluator invocation and review facts.

P50-EVAL-12 sent the evaluator without the reasoning control Discovery and
Planning use, so Qwen spent the whole output budget on reasoning and returned
no verdict, for a candidate that insufficient verification already held.
Every provider request here is captured at the httpx boundary.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import LogEntry
from app.services.agents.providers import openai_chat_adapter
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.runtime_configuration import (
    BackendRole,
    RoleRuntimeConfiguration,
)
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.orchestration.phases import completion_flow
from app.services.orchestration.phases.completion_flow import _run_evaluator
from app.services.orchestration.phases.planning_plan_shape import (
    malformed_verification_reasons,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.validation.workspace_guard import (
    TaskVerificationShapeViolation,
    normalize_step,
)
from app.services.session import session_inspection_service as inspection
from app.tests.test_phase36_maint_gr7_candidate_semantic_verification_authority import (
    SUBSTANTIVE_PASS,
    _Runtime,
    _seed_auto_publish,
)
from app.tests.test_phase36_maint_gr8_verification_sufficiency_auto_promotion import (
    HOLD_REASON,
    _assert_held,
    _assert_published,
    _insufficient,
    _sufficient,
)

GATEWAY = "http://ai-gateway.test:8000/v1"
MODEL = "qwen-local"
THINKING_KEYS = ("chat_template_kwargs", "enable_thinking", "think")


def _capture_http(monkeypatch, content: str) -> dict:
    captured: dict = {}

    body = json.dumps(
        {"model": MODEL, "choices": [{"message": {"content": content}}]}
    ).encode()

    class _Response:
        status_code = 200
        headers = {"content-type": "application/json"}
        content_bytes = body

        @property
        def content(self):
            return self.content_bytes

        @property
        def text(self):
            return self.content_bytes.decode()

        def raise_for_status(self):
            return None

        def json(self):
            return json.loads(self.content_bytes)

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            captured.update(url=url, json=json)
            return _Response()

    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", _Client)
    return captured


def _execution_runtime(db, monkeypatch, base_url: str = GATEWAY):
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_BASE_URL", base_url)
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_TEMPERATURE", 0.1)
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_TOP_P", None)
    monkeypatch.setattr(settings, "OPENAI_CHAT_COMPLETIONS_REPEAT_PENALTY", None)
    monkeypatch.setattr(settings, "PLANNING_JSON_SCHEMA_MODE_ENABLED", True)
    return OpenAIChatCompletionsRuntime(
        db,
        session_id=None,
        runtime_configuration=RoleRuntimeConfiguration(
            role=BackendRole.EXECUTION,
            backend_name="openai_chat_completions",
            model_family=MODEL,
            adaptation_profile="ollama_default",
        ),
    )


def _evaluate(monkeypatch, runtime) -> dict:
    monkeypatch.setattr(
        completion_flow, "append_orchestration_event", lambda **kwargs: None
    )
    return _run_evaluator(
        runtime_service=runtime,
        orchestration_state=SimpleNamespace(
            execution_results=[],
            changed_files=["inventory/service.py"],
            reasoning_artifact=None,
            project_dir="/tmp/project",
            session_id=1,
            task_id=1,
        ),
        prompt="Add Inventory.transfer_stock.",
        summary="Done",
        task_execution_id=1,
        emit_live=lambda *args, **kwargs: None,
        logger=SimpleNamespace(warning=lambda *args, **kwargs: None),
    )


# A, B: the evaluator takes the existing owner's reasoning control.
def test_evaluator_request_disables_reasoning_on_chat_completions(
    db_session, monkeypatch
):
    captured = _capture_http(monkeypatch, SUBSTANTIVE_PASS)
    result = _evaluate(monkeypatch, _execution_runtime(db_session, monkeypatch))

    payload = captured["json"]
    assert captured["url"] == f"{GATEWAY}/chat/completions"
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert payload["enable_thinking"] is False and payload["think"] is False
    assert payload["temperature"] == 0.1
    # Only the reasoning control is taken: no Planning schema, no new limit.
    assert "response_format" not in payload
    assert "max_tokens" not in payload
    assert payload["messages"][-1]["content"].startswith(
        "You are an independent QA evaluator."
    )
    assert result["verdict"] == "PASS"


# C: the value comes from the owner, it is not hardcoded by the evaluator.
def test_evaluator_follows_the_owner_reasoning_value(db_session, monkeypatch):
    monkeypatch.setattr(
        PlannerService,
        "planning_generation_invocation_options",
        classmethod(
            lambda cls, runtime: RuntimeInvocationOptions(reasoning_enabled=True)
        ),
    )
    captured = _capture_http(monkeypatch, SUBSTANTIVE_PASS)
    _evaluate(monkeypatch, _execution_runtime(db_session, monkeypatch))
    assert not any(key in captured["json"] for key in THINKING_KEYS)


# D: providers without the control keep working.
def test_official_openai_request_carries_no_local_reasoning_fields(
    db_session, monkeypatch
):
    captured = _capture_http(monkeypatch, SUBSTANTIVE_PASS)
    runtime = _execution_runtime(
        db_session, monkeypatch, base_url="https://api.openai.com/v1"
    )
    assert _evaluate(monkeypatch, runtime)["verdict"] == "PASS"
    assert not any(key in captured["json"] for key in THINKING_KEYS)


def test_backend_without_the_contract_keeps_its_exact_call(monkeypatch):
    calls = []

    class _OpenClaw:
        backend_descriptor = SimpleNamespace(name="local_openclaw")

        async def execute_task(self, prompt, **kwargs):
            calls.append(kwargs)
            return {"status": "completed", "output": SUBSTANTIVE_PASS}

    class _Legacy:
        async def execute_task(self, prompt, timeout_seconds=120):
            calls.append({"timeout_seconds": timeout_seconds})
            return {"status": "completed", "output": SUBSTANTIVE_PASS}

    assert _evaluate(monkeypatch, _OpenClaw())["verdict"] == "PASS"
    assert _evaluate(monkeypatch, _Legacy())["verdict"] == "PASS"
    assert all("invocation_options" not in call for call in calls)


# E, G: no request when a verdict cannot change the hold; nothing invented.
def test_insufficient_verification_holds_without_invoking_the_evaluator(
    db_session, tmp_path, monkeypatch
):
    runtime = _Runtime({"output": SUBSTANTIVE_PASS})
    result, ctx, project_root = _seed_auto_publish(
        db_session, tmp_path, monkeypatch, runtime, _insufficient(tmp_path)
    )

    assert runtime.evaluator_calls == 0
    decision = _assert_held(db_session, result, ctx, project_root, HOLD_REASON)[
        "review_decision"
    ]
    assert decision["verification_insufficient"] is True
    assert "evaluator_verdict" not in decision
    assert "evaluator_candidate_evidence_status" not in decision
    messages = [row.message for row in db_session.query(LogEntry).all()]
    assert not any(message.startswith("[EVALUATOR]") for message in messages)


def test_evaluator_still_decides_release_when_verification_is_sufficient(
    db_session, tmp_path, monkeypatch
):
    runtime = _Runtime({"output": SUBSTANTIVE_PASS})
    result, _ctx, project_root = _seed_auto_publish(
        db_session, tmp_path, monkeypatch, runtime, _sufficient(tmp_path)
    )
    assert runtime.evaluator_calls == 1
    _assert_published(result, project_root)


def _validate(tmp_path: Path, source: str, task: str, verification: str):
    (tmp_path / "app.py").write_text(source, encoding="utf-8")
    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests/test_app.py").write_text(
        "from app import Store\n\n\ndef test_store():\n    assert Store\n",
        encoding="utf-8",
    )
    verdict = ValidatorService.validate_task_completion(
        project_dir=tmp_path,
        plan=[
            {
                "step_number": 1,
                "description": "Implement the request",
                "commands": [],
                "verification": verification,
                "expected_files": ["app.py"],
                "ops": [],
            }
        ],
        task_prompt=task,
        execution_profile="full_lifecycle",
        title="Store change",
        acceptance_task_prompt=task,
        completion_evidence={
            "summary_generated": True,
            "execution_results_count": 1,
            "reported_changed_files": ["app.py"],
            "step_verification_results": [
                {"step_number": 1, "status": "success", "verification_output": "ok"}
            ],
            "change_set": {
                "added_files": [],
                "modified_files": ["app.py"],
                "deleted_files": [],
            },
            "run_candidate_checks": False,
            "include_static_checks": False,
        },
    )
    return verdict, verdict.details["validation_evidence"]


MEMBER = "class Store:\n    def add_item(self, name):\n        return 1\n"
ABSENT = "class Store:\n    def other(self, name):\n        return 1\n"
TASK = "Add `Store.add_item(name: str) -> int` to app.py."
# "remove" makes the wording-derived profile "mutation", as in P50-EVAL-12.
MUTATION_WORDED_TASK = (
    "Add `Store.add_item(name: str) -> int`. Preserve existing add/remove behavior."
)


# I: a source change verified only by existing tests is held by the behavior
# owner, whatever the wording-derived profile; the class member is no claim.
def test_existing_tests_only_holds_a_mutation_worded_source_change(tmp_path):
    verdict, evidence = _validate(
        tmp_path, MEMBER, MUTATION_WORDED_TASK, "python -m pytest -q tests"
    )
    behavior = evidence["task_behavior_verification"]
    assert verdict.profile == "mutation"
    assert behavior["status"] == "existing_tests_only"
    assert evidence["verification_insufficient"] is True
    assert behavior["limitation"] == (
        "passing existing tests does not establish task-specific behavior"
    )
    observation = verdict.details["requested_symbol_observation"]
    assert observation["observed_as_member"] == {"add_item": ["Store.add_item"]}


# J: the retained symbol responsibility. With a passing model-declared check
# the behavior owner does not hold, so only an absent name holds.
@pytest.mark.parametrize(
    ("source", "held"), [(MEMBER, True), (ABSENT, True)], ids=["member", "absent"]
)
def test_model_declared_check_does_not_release_verification_hold(
    tmp_path, source, held
):
    verdict, evidence = _validate(tmp_path, source, TASK, "python app.py")
    behavior = evidence["task_behavior_verification"]
    assert verdict.accepted
    assert behavior["status"] == "model_declared_behavioral_check_passed"
    assert evidence["verification_insufficient"] is held
    limitation = behavior["limitation"] or ""
    assert ("not found in the changed Python files: add_item" in limitation) is (
        source == ABSENT
    )
    assert "class member" not in limitation


# K: the digest keeps the actual stop reason and does not claim a repair.
def test_digest_keeps_the_stop_reason_and_names_no_repair(monkeypatch):
    recovery = {
        "tasks": [{"files_changed": ["inventory/service.py"]}],
        "tasks_completed": 1,
        "tasks_failed": 0,
        "tasks_total": 1,
        "stop_reasons": ["Session completed."],
        "last_checkpoint_id": "",
        "last_checkpoint_age_minutes": 1.0,
        "recommended_actions": [],
        "preserved": {},
        "validation_evidence": {"verification_insufficient": True},
    }
    monkeypatch.setattr(
        inspection,
        "get_inspectable_session_or_404",
        lambda db, sid: SimpleNamespace(name="s", status="completed"),
    )
    monkeypatch.setattr(
        inspection, "get_session_recovery_context_payload", lambda db, sid: recovery
    )
    monkeypatch.setattr(
        inspection, "_session_digest_state_hash", lambda db, sid, rec: "hash"
    )

    digest = inspection.get_session_digest_payload(None, 1)

    assert digest["why_stopped"].startswith("Session completed. ")
    assert "Verification is insufficient for automatic promotion" in (
        digest["why_stopped"]
    )
    assert "repair" not in digest["why_stopped"].lower()


# §7: Planning and execution agree on every falsey and non-string value.
@pytest.mark.parametrize("value", [None, "", [], {}, False, 0])
def test_absent_verification_values_are_null_in_both_owners(tmp_path, value):
    step = {"description": "d", "commands": [], "verification": value}
    assert malformed_verification_reasons([step]) == []
    normalized = normalize_step(step, tmp_path, SimpleNamespace(), 1)
    assert normalized["verification"] is None


@pytest.mark.parametrize("value", [["pytest"], {"cmd": "pytest"}, 1, True])
def test_non_string_verification_is_refused_in_both_owners(tmp_path, value):
    step = {"description": "d", "commands": [], "verification": value}
    assert malformed_verification_reasons([step])
    with pytest.raises(TaskVerificationShapeViolation):
        normalize_step(step, tmp_path, SimpleNamespace(), 1)
