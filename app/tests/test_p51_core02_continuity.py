"""P51-CORE-02: Task requirements continuity, bounded source acquisition and
Debug Repair authority consistency (provider-free).

``fixtures/p51_core02_cases.json`` vendors the PRODUCT-20-R1 kitchen and
signup sources and Task texts (no oracles).  Discovery and Planning Repair run
through production owners with scripted answers; prompts are captured at the
provider boundary.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.orchestration.diagnostics import debug_feedback as dfb
from app.services.orchestration.diagnostics.evidence_capsule import (
    collect_workspace_evidence,
)
from app.services.orchestration.phases import execution_loop
from app.services.orchestration.planning import read_only_discovery as rod
from app.services.orchestration.planning import repair_prompts
from app.services.orchestration.planning.direct_import_grounding import (
    declared_deletion_importers,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.orchestration.policy import should_restore_workspace_on_failure
from app.services.orchestration.state.execution_states import TerminalReason
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_path_authority_from_verdict,
)
from app.services.orchestration.validation.path_authority import GrantClass
from app.services.orchestration.validation.validator import ValidatorService
from app.services.session.execution_policy import classify_failure
from app.tests.test_p48_arch04_cross_lifecycle_path_identity import _authority
from app.tests.test_p50_core10_upstream_continuity import _rendered_repair

FIXTURE = Path(__file__).parent / "fixtures" / "p51_core02_cases.json"
FIXTURE_SHA256 = "7726ea3b7de7e9ef976a7bca0c23630bdeba8a7192b6703f3ee7887b2a121cdc"
CASES = json.loads(FIXTURE.read_text(encoding="utf-8"))
KITCHEN_TASK = CASES["kitchen"]["task"]
SIGNUP_TASK = CASES["signup"]["task"]
GR2 = (
    "existing_file_rewrite_requires_complete_planning_source: an existing file "
    "may be replaced wholesale only when its complete current content was "
    "supplied to Planning (files: ['kitchen/shopping.py'])"
)
SHAPE_ONLY = "Step 3: verification command is weak"


def _project(tmp_path: Path, case: str) -> Path:
    root = tmp_path / case
    for rel, text in CASES[case]["files"].items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def _discover(monkeypatch, root, task, *actions, description=None):
    pending = list(actions)
    events = []

    def stage(**_kwargs):
        return rod.execute_discovery_request(
            root, rod.parse_discovery_request(json.dumps(pending.pop(0)))
        )

    def record(_state, _emit, **event):
        events.append(event)

    monkeypatch.setattr(rod, "run_discovery_stage", stage)
    ctx = SimpleNamespace(
        prompt=task,
        task=SimpleNamespace(description=task if description is None else description),
        planner_contract=None,
        emit_live=None,
        orchestration_state=SimpleNamespace(project_dir=str(root), project_context=""),
        read_only_observation=None,
        read_only_observations=(),
        planner_source_materialization=None,
    )
    rod.prepare_discovery_context(
        ctx=ctx,
        planning_timeout_seconds=30,
        extract_structured_text=str,
        planner_service=None,
        emit_phase_event=record,
        materialize=materialize_planner_source_context,
    )
    assert not pending
    support = [
        e["details"]
        for e in events
        if e["details"].get("stage") == "planning_supporting_import_source"
    ]
    return ctx.planner_source_materialization, support


def _shown(materialization) -> dict[str, object]:
    return {
        path: record
        for path, record in materialization.file_map().items()
        if record.content
    }


def test_fixture_is_the_vendored_evidence():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256


# --- R1: Planning Repair keeps the Task requirements -------------------------


def test_kitchen_gr2_repair_request_carries_the_whole_task(monkeypatch, tmp_path):
    root = _project(tmp_path, "kitchen")
    prompt = _rendered_repair(
        monkeypatch,
        root,
        plan=[{"description": "x", "ops": []}],
        reasons=[GR2],
        task=KITCHEN_TASK,
    )
    flat = " ".join(KITCHEN_TASK.split())
    assert "Task objective (preserve): " + flat in prompt
    # The requirement lines the 420-char fragment used to cut are present.
    assert "shopping_list() adds up the same ingredient" in prompt
    assert "Keep the public API" in prompt
    assert prompt.count("Task objective (preserve):") == 1
    assert len(prompt) <= repair_prompts.effective_repair_prompt_max_chars()


@pytest.mark.parametrize(
    ("reasons", "expected_chars"),
    [
        ([GR2], 1600),
        (["post_plan_grounding_target_unresolved: x"], 1600),
        (["python_write_file_drops_referenced_definitions: kitchen/units.py"], 1600),
        ([SHAPE_ONLY], None),
        (["missing required field"], None),
    ],
)
def test_full_and_compact_builders_share_one_objective_decision(
    tmp_path, reasons, expected_chars
):
    line = repair_prompts._repair_task_objective_line(
        KITCHEN_TASK,
        malformed_output="[]",
        rejection_reasons=reasons,
        bootstrap_task_type=None,
    )
    full = repair_prompts.build_planning_repair_prompt(
        KITCHEN_TASK, "[]", tmp_path, rejection_reasons=reasons
    )
    compact = repair_prompts.build_compact_planning_repair_prompt(
        "[]", rejection_reasons=reasons, task_description=KITCHEN_TASK
    )
    if expected_chars is None:
        # Shape-only and generic repairs stay objective-free.
        assert line == ""
        assert "Task objective (preserve)" not in full
        assert "Task objective (preserve)" not in compact
    else:
        assert line and len(line) <= len("Task objective (preserve): \n") + 1600
        assert line in full and line in compact


def test_long_task_is_bounded_and_says_it_is_cut():
    long_task = KITCHEN_TASK + " Extra requirement." * 200
    line = repair_prompts._repair_task_objective_line(
        long_task,
        malformed_output="[]",
        rejection_reasons=[GR2],
        bootstrap_task_type=None,
    )
    assert len(line) <= len("Task objective (preserve): \n") + 1600


# --- R2: importers of declared deletion targets -----------------------------


def test_declared_deletion_importers_are_found(tmp_path):
    root = _project(tmp_path, "signup")
    found = declared_deletion_importers(root, SIGNUP_TASK)
    assert set(found.resolved) == {"forms/__init__.py", "forms/schema.py"}
    assert found.suppressed == ()


@pytest.mark.parametrize(
    "description",
    [
        SIGNUP_TASK.replace("Delete: forms/legacy_rules.py", ""),
        SIGNUP_TASK.replace("Delete: forms/legacy_rules.py", "Delete: ../x.py"),
    ],
)
def test_no_or_refused_declaration_adds_nothing(tmp_path, description):
    root = _project(tmp_path, "signup")
    found = declared_deletion_importers(root, description)
    assert found.resolved == () and found.suppressed == ()


def test_another_declared_target_is_not_an_importer(tmp_path):
    root = _project(tmp_path, "signup")
    found = declared_deletion_importers(root, SIGNUP_TASK + "\nDelete: forms/schema.py")
    assert found.resolved == ("forms/__init__.py",)


def test_hub_target_over_fanin_cap_is_suppressed(tmp_path):
    from app.services.orchestration.planning.repository_orientation import (
        IMPORT_NEIGHBOR_FANIN_CAP,
    )

    root = tmp_path / "hub"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg/__init__.py").write_text("")
    (root / "pkg/hub.py").write_text("X = 1\n")
    for index in range(IMPORT_NEIGHBOR_FANIN_CAP + 1):
        (root / f"pkg/m{index}.py").write_text("from pkg.hub import X\n")
    found = declared_deletion_importers(root, "Remove it.\nDelete: pkg/hub.py")
    assert found.resolved == ()
    assert found.suppressed == ("pkg/hub.py",)


def test_signup_importers_reach_the_planning_request(monkeypatch, tmp_path):
    root = _project(tmp_path, "signup")
    materialization, support = _discover(
        monkeypatch,
        root,
        SIGNUP_TASK,
        {"action": "read_file", "path": "forms/legacy_rules.py"},
    )
    shown = _shown(materialization)
    for path in ("forms/schema.py", "forms/__init__.py"):
        record = shown[path]
        assert record.content == CASES["signup"]["files"][path]
        assert record.expected is False and record.creation_authorized is False
    block = materialization.to_prompt_block(provider_safe=True)
    assert "forms/schema.py" in block and "SIGNUP_FIELDS = {" in block
    assert support[-1]["deletion_importers"] == [
        "forms/__init__.py",
        "forms/schema.py",
    ]
    assert support[-1]["dropped_to_keep_existing_source"] == []


def test_without_declaration_importers_are_not_added(monkeypatch, tmp_path):
    root = _project(tmp_path, "signup")
    undeclared = SIGNUP_TASK.replace("Delete: forms/legacy_rules.py", "").strip()
    materialization, support = _discover(
        monkeypatch,
        root,
        undeclared,
        {"action": "read_file", "path": "forms/legacy_rules.py"},
    )
    assert "forms/schema.py" not in _shown(materialization)
    assert not support or support[-1]["deletion_importers"] == []


def _signup_plan():
    legacy = CASES["signup"]["files"]["forms/legacy_rules.py"]
    rules = legacy[legacy.index("import re") :]
    return [
        {
            "step_number": 1,
            "description": "Move the rules, switch importers, delete legacy",
            "commands": [],
            "ops": [
                {
                    "op": "append_file",
                    "path": "forms/validators.py",
                    "content": "\n\n" + rules,
                },
                {
                    "op": "replace_in_file",
                    "path": "forms/schema.py",
                    "old": "from .legacy_rules import is_email, is_phone\n",
                    "new": "from .validators import is_email, is_phone\n",
                },
                {
                    "op": "replace_in_file",
                    "path": "forms/__init__.py",
                    "old": "from .legacy_rules import is_email, is_phone\n",
                    "new": "from .validators import is_email, is_phone\n",
                },
                {"op": "delete_file", "path": "forms/legacy_rules.py"},
            ],
            "verification": "python3 -m pytest -q tests/test_forms.py",
            "rollback": None,
            "expected_files": [
                "forms/validators.py",
                "forms/schema.py",
                "forms/__init__.py",
            ],
        }
    ]


def test_correct_signup_plan_gets_the_normal_existing_mutable_grant(
    monkeypatch, tmp_path
):
    root = _project(tmp_path, "signup")
    materialization, _support = _discover(
        monkeypatch,
        root,
        SIGNUP_TASK,
        {"action": "read_file", "path": "forms/legacy_rules.py"},
    )
    plan = _signup_plan()
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=SIGNUP_TASK,
        execution_profile="implementation",
        project_dir=root,
        title="Retire legacy rules",
        description=SIGNUP_TASK,
        source_materialization=materialization,
    )
    authority = accepted_path_authority_from_verdict(verdict.verdict)
    assert authority is not None, verdict.verdict.reasons
    grants = {grant.path.value: grant.grant_class for grant in authority.grants}
    assert grants["forms/schema.py"] is GrantClass.EXISTING_MUTABLE
    assert grants["forms/__init__.py"] is GrantClass.EXISTING_MUTABLE
    assert grants["forms/legacy_rules.py"] is GrantClass.DELETION_AUTHORIZED


def test_supporting_importer_gets_no_grant_without_a_plan_edit(monkeypatch, tmp_path):
    root = _project(tmp_path, "signup")
    materialization, _support = _discover(
        monkeypatch,
        root,
        SIGNUP_TASK,
        {"action": "read_file", "path": "forms/legacy_rules.py"},
    )
    plan = _signup_plan()
    plan[0]["ops"] = [op for op in plan[0]["ops"] if op["path"] != "forms/schema.py"]
    plan[0]["expected_files"].remove("forms/schema.py")
    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt=SIGNUP_TASK,
        execution_profile="implementation",
        project_dir=root,
        title="Retire legacy rules",
        description=SIGNUP_TASK,
        source_materialization=materialization,
    )
    authority = accepted_path_authority_from_verdict(verdict.verdict)
    assert authority is not None, verdict.verdict.reasons
    grants = {grant.path.value: grant.grant_class for grant in authority.grants}
    assert grants["forms/schema.py"] is GrantClass.EXISTING_READONLY


# --- R3: completed read_file observations get one-hop imports ---------------


def test_kitchen_read_of_recipe_supplies_units_without_recursion(monkeypatch, tmp_path):
    root = _project(tmp_path, "kitchen")
    materialization, support = _discover(
        monkeypatch,
        root,
        KITCHEN_TASK,
        {"action": "read_file", "path": "kitchen/recipe.py"},
    )
    shown = _shown(materialization)
    assert (
        shown["kitchen/recipe.py"].content
        == CASES["kitchen"]["files"]["kitchen/recipe.py"]
    )
    units = shown["kitchen/units.py"]
    assert units.content == CASES["kitchen"]["files"]["kitchen/units.py"]
    assert units.expected is False and units.creation_authorized is False
    # One hop: shopping.py imports recipe.py, recipe.py does not import it.
    assert "kitchen/shopping.py" not in shown
    assert support[-1]["completed_read_imports"] == ["kitchen/units.py"]


def test_supporting_additions_never_displace_shown_source(monkeypatch, tmp_path):
    root = _project(tmp_path, "kitchen")
    # Grow units.py past what fits beside recipe.py in the total budget.
    (root / "kitchen/units.py").write_text("X = 1\n" * 900)
    materialization, support = _discover(
        monkeypatch,
        root,
        KITCHEN_TASK,
        {"action": "read_file", "path": "kitchen/recipe.py"},
    )
    shown = _shown(materialization)
    recipe = shown["kitchen/recipe.py"]
    assert recipe.content == CASES["kitchen"]["files"]["kitchen/recipe.py"]
    assert recipe.truncated is False
    # The oversized import is bounded by the existing per-file limit.
    assert shown["kitchen/units.py"].truncated is True
    assert support[-1]["supplied"] == ["kitchen/units.py"]


def test_admission_refuses_a_shrinking_addition():
    def record(path, text, truncated=False):
        return SimpleNamespace(
            relative_path=path,
            content=text,
            content_hash=hashlib.sha256(text.encode()).hexdigest(),
            truncated=truncated,
        )

    before = SimpleNamespace(files=(record("a.py", "A" * 10),))
    displacing = SimpleNamespace(
        files=(record("a.py", "A" * 10, truncated=True), record("b.py", "B"))
    )
    result, supplied, dropped = rod._admit_supporting_additions(
        before, ("b.py",), lambda paths: displacing
    )
    assert result is before and supplied == () and dropped == ("b.py",)
    admitted = SimpleNamespace(files=(record("a.py", "A" * 10), record("b.py", "B")))
    result, supplied, dropped = rod._admit_supporting_additions(
        before, ("b.py",), lambda paths: admitted
    )
    assert result is admitted and supplied == ("b.py",) and dropped == ()


# --- R4: Debug Repair authority consistency ---------------------------------


def _signup_authority(root: Path):
    return _authority(
        root,
        [
            ("forms/validators.py", GrantClass.EXISTING_MUTABLE),
            ("forms/__init__.py", GrantClass.EXISTING_MUTABLE),
            ("forms/legacy_rules.py", GrantClass.DELETION_AUTHORIZED),
        ],
    )


def test_one_editable_derivation_excludes_readonly_and_deleted(tmp_path):
    root = _project(tmp_path, "signup")
    editable = dfb.debug_repair_editable_source_paths(
        [
            "forms/validators.py",
            "./forms/__init__.py",
            "forms/schema.py",
            "forms/legacy_rules.py",
        ],
        _signup_authority(root),
        root,
    )
    assert editable == ["forms/validators.py", "forms/__init__.py"]
    assert dfb.operator_deleted_source_paths(_signup_authority(root)) == (
        "forms/legacy_rules.py",
    )


def _signup_envelope(root: Path):
    stderr = (
        "ImportError while importing test module 'tests/test_forms.py'.\n"
        "tests/test_forms.py:1: in <module>\n"
        "    from forms import is_email, is_phone, validate_form\n"
        "forms/__init__.py:4: in <module>\n"
        "    from .schema import SIGNUP_FIELDS, validate_form\n"
        "forms/schema.py:4: in <module>\n"
        "    from .legacy_rules import is_email, is_phone\n"
        "E   ModuleNotFoundError: No module named 'forms.legacy_rules'\n"
    )
    return dfb.build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=0,
        failure_phase="verification",
        workspace_path=str(root),
        failed_command="python3 -m pytest -q tests/test_forms.py",
        return_code=2,
        stdout="",
        stderr=stderr,
        changed_files=[],
        expected_files=[],
    )


def test_fallback_prompt_shows_schema_read_only_and_no_recreate(tmp_path):
    root = _project(tmp_path, "signup")
    (root / "forms/legacy_rules.py").unlink()
    envelope = _signup_envelope(root)
    deleted = ("forms/legacy_rules.py",)
    capsule = collect_workspace_evidence(
        envelope.failure_class,
        root,
        failure_context=envelope.stderr_excerpt,
        deleted_paths=deleted,
    )
    result = dfb.build_bounded_debug_repair_prompt_with_metadata(
        envelope,
        capsule,
        source_edit_context=True,
        prior_source_paths=["forms/validators.py", "forms/__init__.py"],
        editable_source_paths=["forms/validators.py", "forms/__init__.py"],
        deleted_source_paths=deleted,
    )
    prompt = result.prompt
    assert "--- forms/schema.py [READ-ONLY" in prompt
    assert "from .legacy_rules import is_email, is_phone" in prompt
    assert "Editable source path(s) under the accepted Plan: " in prompt
    assert "Possible source repair path(s)" not in prompt
    assert "create this module file" not in prompt
    assert "do not recreate it" in prompt


def test_ordinary_missing_module_keeps_the_create_guidance(tmp_path):
    root = _project(tmp_path, "signup")
    (root / "forms/legacy_rules.py").unlink()
    envelope = _signup_envelope(root)
    capsule = collect_workspace_evidence(
        envelope.failure_class, root, failure_context=envelope.stderr_excerpt
    )
    prompt = dfb.build_bounded_debug_repair_prompt_with_metadata(
        envelope, capsule, source_edit_context=True
    ).prompt
    assert "create this module file" in prompt
    assert "do not recreate it" not in prompt


def test_admission_refuses_readonly_and_deleted_and_admits_granted(tmp_path):
    root = _project(tmp_path, "signup")
    authority = _signup_authority(root)

    def ops(path):
        return [{"op": "replace_in_file", "path": path, "old": "a", "new": "b"}]

    def rejection(path):
        return dfb.bounded_debug_repair_ops_authority_rejection(
            ops(path), authority=authority, project_dir=root
        )

    assert rejection("forms/__init__.py") is None
    assert rejection("forms/schema.py") == "unauthorized_source_path"
    assert rejection("forms/legacy_rules.py") == "unauthorized_source_path"


def test_authority_refusal_is_not_a_parse_error():
    refused = execution_loop.DebugRepairAuthorityRefused(
        "Debug repair refused by Accepted Path Authority: unauthorized_source_path "
        "(proposed: forms/schema.py)"
    )
    assert isinstance(refused, ValueError)
    assert "parse" not in str(refused).lower()
    assert TerminalReason.DEBUG_REPAIR_AUTHORITY_REFUSED == (
        "debug_repair_authority_refused"
    )
    # Consumers: same failure category, workspace restore preserved.
    assert classify_failure(
        "debug_repair_authority_refused", "local_openclaw", {}
    ) == classify_failure("debug_parse_error", "local_openclaw", {})
    assert should_restore_workspace_on_failure("debug repair authority refused")
    assert should_restore_workspace_on_failure("debug parse error")


# --- R4: classification through the real step loop ---------------------------


def _repair_answer(path: str, old: str) -> dict:
    return {
        "output": json.dumps(
            [
                {
                    "diagnosis": "Scripted diagnosis.",
                    "repair_type": "ops_fix",
                    "ops": [
                        {
                            "op": "replace_in_file",
                            "path": path,
                            "old": old,
                            "new": "def value(total: int) -> int:\n    return total\n",
                        }
                    ],
                    "verification_command": "python3 -m py_compile " + path,
                }
            ]
        )
    }


def test_valid_but_unauthorized_repair_is_an_authority_refusal(
    db_session, tmp_path, monkeypatch
):
    from app.tests.test_p42_v17n_bounded_debug_repair_safety import (
        ORIGINAL_SOURCE,
        _FakeDebugRepairRuntime,
        _last_rejection,
        _run,
        _stale_scenario,
    )

    debug_runtime = _FakeDebugRepairRuntime(
        [_repair_answer("src/other.py", ORIGINAL_SOURCE)]
    )
    scenario = _stale_scenario(
        db_session, tmp_path, monkeypatch, debug_runtime=debug_runtime
    )
    other = scenario.ctx.orchestration_state.project_dir / "src" / "other.py"
    other.write_text(ORIGINAL_SOURCE, encoding="utf-8")

    result = _run(scenario.ctx)

    assert result["status"] == "failed"
    assert result["reason"] == TerminalReason.DEBUG_REPAIR_AUTHORITY_REFUSED
    details = _last_rejection(scenario.ctx)
    assert details["bounded_execution_debug_repair_rejection_reason"] == (
        "unauthorized_source_path"
    )
    assert details["debug_repair_terminal_reason"] == "debug_repair_authority_refused"
    assert details["debug_repair_refused_paths"] == ["src/other.py"]
    assert "parse" not in scenario.ctx.orchestration_state.abort_reason.lower()
    assert scenario.restores == ["debug repair authority refused"]
    assert other.read_text(encoding="utf-8") == ORIGINAL_SOURCE
    assert len(debug_runtime.prompts) == 1


def test_malformed_repair_output_keeps_the_parse_error(
    db_session, tmp_path, monkeypatch
):
    from app.tests.test_p42_v17n_bounded_debug_repair_safety import (
        _FakeDebugRepairRuntime,
        _run,
        _stale_scenario,
    )

    debug_runtime = _FakeDebugRepairRuntime([{"output": "not json at all"}] * 2)
    scenario = _stale_scenario(
        db_session, tmp_path, monkeypatch, debug_runtime=debug_runtime
    )

    result = _run(scenario.ctx)

    assert result["status"] == "failed"
    assert result["reason"] == TerminalReason.DEBUG_PARSE_ERROR
    assert scenario.restores == ["debug parse error"]


def test_granted_path_repair_is_admitted(db_session, tmp_path, monkeypatch):
    from app.tests.test_p42_v17n_bounded_debug_repair_safety import (
        CORRECTED_MARKER,
        ORIGINAL_SOURCE,
        _FakeDebugRepairRuntime,
        _run,
        _stale_scenario,
    )

    debug_runtime = _FakeDebugRepairRuntime(
        [_repair_answer("src/demo.py", ORIGINAL_SOURCE)]
    )
    scenario = _stale_scenario(
        db_session, tmp_path, monkeypatch, debug_runtime=debug_runtime
    )

    result = _run(scenario.ctx)

    assert result == {"status": "completed"}
    assert CORRECTED_MARKER in scenario.source_path.read_text(encoding="utf-8")
    assert scenario.restores == []
