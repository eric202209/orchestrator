"""P51-CORE-15: ordinary evidence, immutable dispatch, and path identity."""

import copy
import json
import logging
import socket
from pathlib import Path
from types import SimpleNamespace as N

import pytest


from app.services.orchestration.phases import planning_support as support
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.planner_contract_registry import (
    planner_contract_source_paths,
    planner_contract_test_paths,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    immutable_planner_contract_failure,
    validate_task1_bootstrap_contract,
)
from app.services.orchestration.validation.workspace_guard import normalize_plan
from scripts.evals.ordinary_coding_contract import materialize_ordinary_coding_sources
from scripts.maintenance.phase31_certification_runner import (
    planner_contract_payload_for_scenario,
)
from scripts.maintenance.phase31_certification_scenarios import scenario_spec


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network is forbidden in provider-free controls")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _ctx(root, contract=None, position=1):
    return N(
        db=None,
        project=None,
        task=N(title="Implement coding slice", description="", plan_position=position),
        prompt="Update the implementation and focused verification",
        execution_profile="full_lifecycle",
        validation_severity="standard",
        workflow_profile="default",
        workflow_stage=None,
        intent_mode="default",
        session_id=1,
        task_id=1,
        planner_contract=contract,
        planner_source_materialization=None,
        orchestration_state=N(
            project_dir=root,
            project_workspace_path=root,
            project_name="fixture",
            plan=[],
        ),
        logger=logging.getLogger("p51-core15"),
        emit_live=lambda *a, **k: None,
    )


def _registered():
    return planner_contract_payload_for_scenario(scenario_spec("S1-2"))


@pytest.fixture
def coding(tmp_path):
    fixture = json.loads(
        Path(__file__).with_name("fixtures").joinpath("p51_core15_t1.json").read_text()
    )
    for name, content in fixture["source"].items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    ctx = _ctx(tmp_path)
    ctx.prompt = fixture["task"]
    return ctx, fixture


@pytest.mark.parametrize("arm,expected_bytes", [("A", 368), ("B", 421)])
@pytest.mark.parametrize("proposal", ["reference", "incorrect"])
def test_ordinary_evaluation_keeps_source_separate_from_scope(
    coding, arm, expected_bytes, proposal
):
    ctx, fixture = coding
    mat = materialize_ordinary_coding_sources(
        ctx,
        expected_paths=["src/report.py", "tests/test_report.py"],
        supporting_paths=["src/formatting.py"]
        + (["src/units.py"] if arm == "B" else []),
    )
    assert mat.materialized_source_bytes == expected_bytes
    assert ctx.task.plan_position == 1 and ctx.planner_contract is None
    plan = normalize_plan(
        PlannerService.sanitize_common_plan_issues(copy.deepcopy(fixture[proposal])),
        ctx.orchestration_state.project_dir,
        ctx.logger,
    )
    verdict = support._validate_planning_plan(ctx, plan, json.dumps(plan))
    if proposal == "reference" and arm == "A":
        assert not verdict.accepted  # unchanged missing units source
    else:
        assert verdict.accepted, verdict.reasons
        assert verdict.details.get("accepted_path_authority")
    assert "task1_bootstrap_missing_registered_contract_facts" not in (
        verdict.details.get("task1_bootstrap_contract", {}).get("violation_codes", [])
    )
    if proposal == "incorrect":
        # Structural admission is not an oracle verdict. Preserve the exact error.
        assert ":,.1f" in plan[0]["ops"][0]["new"]


def test_supplied_scope_not_discarded_and_visibility_not_scope(coding):
    ctx, fixture = coding
    materialize_ordinary_coding_sources(
        ctx,
        expected_paths=["src/report.py", "tests/test_report.py"],
        supporting_paths=["src/formatting.py", "src/units.py"],
    )
    ctx.planner_contract = {
        "source_paths": ["src/report.py"],
        "test_paths": ["tests/test_report.py"],
    }
    with pytest.raises(ValueError, match="supplied contract"):
        materialize_ordinary_coding_sources(ctx, expected_paths=[], supporting_paths=[])
    ctx.task.plan_position = (
        2  # isolate exhaustive inventory, independently of bootstrap
    )
    plan = normalize_plan(
        PlannerService.sanitize_common_plan_issues(fixture["incorrect"]),
        ctx.orchestration_state.project_dir,
        ctx.logger,
    )
    verdict = support._validate_planning_plan(ctx, plan, json.dumps(plan))
    assert not verdict.accepted
    assert verdict.details["unexpected_registered_contract_paths"] == [
        "src/formatting.py"
    ]
    assert not verdict.details.get("accepted_path_authority")
    plan[0]["ops"][0]["path"] = "../escape.py"
    with pytest.raises(Exception):
        normalize_plan(plan, ctx.orchestration_state.project_dir, ctx.logger)


@pytest.mark.parametrize(
    "path,expected",
    [
        ("src/a.py", "src/a.py"),
        ("./src/a.py", "src/a.py"),
        ("././src/a.py", "src/a.py"),
        (".github/config.yml", ".github/config.yml"),
        (".config/tool.py", ".config/tool.py"),
        (".editorconfig", ".editorconfig"),
        ("../src/a.py", "../src/a.py"),
        ("/src/a.py", "/src/a.py"),
        ("C:\\src\\a.py", "C:/src/a.py"),
        ("..\\src\\a.py", "../src/a.py"),
    ],
)
def test_inventory_path_identity(path, expected):
    assert planner_contract_source_paths({"source_paths": [path]}) == (expected,)
    assert planner_contract_test_paths({"test_paths": [path]}) == (expected,)


@pytest.mark.parametrize(
    "contract,immutable",
    [
        (None, False),
        ({}, True),
        ({"source_paths": ["app/main.py"]}, True),
        ({"contract_id": "unregistered"}, True),
        ({**_registered(), "test_expectation": ""}, True),
        ({**_registered(), "source_expectation": "invalid"}, True),
        (
            {
                **_registered(),
                "source_expectation": "SOURCE_NOT_REQUIRED",
                "structural_evidence": ["SOURCE_PRESENT"],
            },
            True,
        ),
        ({**_registered(), "contract_version": "unsupported"}, True),
        (_registered(), False),
        ({**_registered(), "structural_evidence": ["UNKNOWN_ONLY"]}, False),
    ],
)
def test_immutable_resolution_is_not_a_generic_error_code(contract, immutable):
    assert bool(immutable_planner_contract_failure(contract)) == immutable


@pytest.mark.parametrize("position,stage", [(2, None), (1, "review")])
def test_inapplicable_registration_not_reclassified(tmp_path, position, stage):
    ctx = _ctx(tmp_path, {}, position)
    ctx.workflow_stage = stage
    assert support.refuse_immutable_planner_contract(ctx) is None


@pytest.mark.parametrize(
    "contract",
    [
        {},
        {"source_paths": ["app/main.py"]},
        {"contract_id": "unregistered"},
        {**_registered(), "test_expectation": ""},
        {**_registered(), "source_expectation": "invalid"},
        {
            **_registered(),
            "source_expectation": "SOURCE_NOT_REQUIRED",
            "structural_evidence": ["SOURCE_PRESENT"],
        },
    ],
)
def test_immutable_and_mixed_refusals_have_zero_repair_dispatch(
    tmp_path, monkeypatch, contract
):
    ctx = _ctx(tmp_path, contract)
    finalized = []
    monkeypatch.setattr(
        support, "_finalize_planning_terminal_failure", lambda **k: finalized.append(k)
    )
    calls = []

    async def invoke(*a, **k):
        calls.append(1)
        raise AssertionError("immutable failure must not invoke model")

    ctx.runtime_service = N(execute_task=invoke, get_backend_metadata=lambda: {})
    with pytest.raises(
        RuntimeError, match="repair_candidate_rejected_by_bootstrap_contract"
    ):
        support._repair_planning_output(
            ctx=ctx,
            planning_timeout_seconds=240,
            malformed_output="[]",
            reason="missing contract plus missing verification",
        )
    assert calls == [] and len(finalized) == 1
    assert ctx.orchestration_state.plan == []


@pytest.mark.parametrize("contract", [None, _registered()])
def test_legitimate_repair_still_invokes_scripted_runtime(
    tmp_path, monkeypatch, contract
):
    ctx = _ctx(tmp_path, contract)
    calls = []

    async def invoke(prompt, **kwargs):
        calls.append(prompt)
        return {"status": "completed", "output": "[]", "returncode": 0}

    ctx.runtime_service = N(execute_task=invoke, get_backend_metadata=lambda: {})
    monkeypatch.setattr(support, "_collect_repair_guidance", lambda ctx: "")
    result = support._repair_planning_output(
        ctx=ctx,
        planning_timeout_seconds=240,
        malformed_output="[]",
        reason="missing verification",
        rejection_reasons=["missing verification"],
    )
    assert result["status"] == "completed" and len(calls) == 1


def test_valid_registered_missing_test_and_verification_are_repairable():
    contract = _registered()
    plan = [
        {
            "step_number": 1,
            "description": "Implement slice",
            "commands": [],
            "verification": None,
            "rollback": None,
            "expected_files": ["app/main.py"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "app/main.py",
                    "content": "def status():\n    return {'status': 'ok'}\n",
                }
            ],
        }
    ]
    bad = validate_task1_bootstrap_contract(
        plan=plan, planner_contract=contract, require_registered_contract=True
    )
    assert not bad.passed
    assert "task1_bootstrap_missing_expected_test_files" in bad.violation_codes
    plan[0]["ops"].append(
        {
            "op": "write_file",
            "path": "tests/test_certification.py",
            "content": "def test_slice():\n    assert True\n",
        }
    )
    plan[0]["expected_files"].append("tests/test_certification.py")
    plan[0]["verification"] = "python -m pytest -q"
    good = validate_task1_bootstrap_contract(
        plan=plan, planner_contract=contract, require_registered_contract=True
    )
    assert good.passed, good.violations


def test_initial_planning_preflight_makes_no_dispatch(tmp_path, monkeypatch):
    from app.services.orchestration.phases import planning_flow

    ctx = _ctx(tmp_path, {"source_paths": ["app/main.py"]})
    ctx.orchestration_state.project_context = ""
    ctx.task_execution_id = None
    ctx.session_instance_id = None
    finalized = []
    monkeypatch.setattr(
        support, "_finalize_planning_terminal_failure", lambda **k: finalized.append(k)
    )
    monkeypatch.setattr(
        planning_flow, "_count_prior_failed_planning_executions", lambda ctx: 0
    )

    def forbidden(*a, **k):
        raise AssertionError(
            "immutable preflight entered source acquisition or Planning"
        )

    monkeypatch.setattr(planning_flow, "_prepare_planning_source_context", forbidden)
    result = planning_flow.execute_planning_phase(
        ctx=ctx,
        workspace_review={},
        extract_structured_text=forbidden,
        extract_plan_steps=forbidden,
        looks_like_truncated_multistep_plan=forbidden,
        normalize_plan_with_live_logging=forbidden,
        workspace_violation_error_cls=ValueError,
    )
    assert result == {
        "status": "failed",
        "reason": "repair_candidate_rejected_by_bootstrap_contract",
    }
    assert len(finalized) == 1 and ctx.orchestration_state.plan == []


def test_implicit_review_stage_does_not_gain_bootstrap_obligations(tmp_path):
    ctx = _ctx(tmp_path, {})
    ctx.execution_profile = "review_only"
    assert support.refuse_immutable_planner_contract(ctx) is None


@pytest.mark.parametrize(
    "path", ["../src/a.py", "/src/a.py", "C:\\src\\a.py", "..\\src\\a.py"]
)
def test_invalid_inventory_path_never_becomes_authorized_relative_path(path):
    from app.services.orchestration.validation.path_authority import (
        declare,
        PathDeclarationError,
    )

    for helper, key in [
        (planner_contract_source_paths, "source_paths"),
        (planner_contract_test_paths, "test_paths"),
    ]:
        identity = helper({key: [path]})[0]
        with pytest.raises(PathDeclarationError):
            declare(identity)


def test_existing_terminal_reason_remains_retry_exempt():
    from app.services.orchestration.error_handler import EnhancedErrorHandler
    from app.services.session.execution_policy import classify_failure

    reason = "repair_candidate_rejected_by_bootstrap_contract"
    handler = object.__new__(EnhancedErrorHandler)
    assert handler.should_retry(RuntimeError(reason), "task_execution") is False
    assert classify_failure(reason, "", {}) == "planning_contract_violation"


def test_explicit_inventory_has_legitimate_in_scope_alternative(coding):
    ctx, fixture = coding
    materialize_ordinary_coding_sources(
        ctx,
        expected_paths=["src/report.py", "tests/test_report.py"],
        supporting_paths=["src/formatting.py", "src/units.py"],
    )
    ctx.task.plan_position = 2
    ctx.planner_contract = {
        "source_paths": ["src/report.py"],
        "test_paths": ["tests/test_report.py"],
    }
    old = fixture["source"]["src/report.py"]
    plan = [
        {
            "description": "Update compact report display within explicit scope",
            "commands": [],
            "verification": "python -m pytest -q tests/test_report.py",
            "expected_files": ["src/report.py"],
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/report.py",
                    "old": old,
                    "new": old.replace(
                        "    return render_total(value)",
                        '    amount = float(value)\n    if abs(amount) >= 1000:\n        return f"total:{amount / 1000:.1f}k"\n    return render_total(value)',
                    ),
                }
            ],
        }
    ]
    plan = normalize_plan(
        PlannerService.sanitize_common_plan_issues(plan),
        ctx.orchestration_state.project_dir,
        ctx.logger,
    )
    verdict = support._validate_planning_plan(ctx, plan, json.dumps(plan))
    assert verdict.accepted, verdict.reasons
    assert verdict.details.get("accepted_path_authority")
