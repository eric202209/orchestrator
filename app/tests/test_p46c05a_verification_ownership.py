"""P46C-05A: the accepted step, not the repair answer, owns its verification.

In P46C-04B two complete source repairs were refused before mutation because
the answer joined two pytest runs with ``&&``, although the accepted step
already had a supported command.  A source or test repair now reruns the
accepted step's own check and never reads the answer's.

Evidence kinds: the fixture holds three retained provider answers and their
accepted steps (unchanged bytes).  The lifecycle tests use synthetic answers on
the C4 harness: production Worker and strict Launcher, with a double that runs
real pytest in place of the Host sandbox.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app import schemas
from app.models import Task, TaskStatus
from app.services.orchestration.diagnostics.debug_feedback import (
    bounded_debug_repair_route_rejection,
    build_debug_feedback_envelope,
    parse_bounded_debug_repair_output_strict,
)
from app.services.orchestration.phases.execution_debug_repair import (
    _build_bounded_debug_repair_stale_replace_correction_prompt,
    accepted_step_verification,
)
from app.services.orchestration.phases.execution_local_steps import (
    _is_simple_verification_command,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4
from app.tests import test_p46c02_diagnosis_first_debug_repair as p46c02
from app.tests.test_p46c01_c2_candidate_diff_check import (
    ADDED_TEST,
    FIXED_TALLY,
    _te412_shaped_plan,
)

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

FIXTURE = (
    Path(__file__).parent / "fixtures" / "p46c05a_refused_verification_answers.json"
)
FIXTURE_SHA256 = "9d6b3283ec9b32bf3dead366a3aa60dd4e8a20226b9a62331aac945a36bd74d1"
RETAINED = json.loads(FIXTURE.read_text(encoding="utf-8"))
JOINED = f"{c4.VERIFY} && python -m pytest -q"
WEAKER = f"python -m pytest -q {c4.TEST}::{c4.BASE_NAME}"
OTHER_WRONG = c4._replace(c4.WRONG, '    assert piles["B"] == [["C"]]\n')


def _accepted(step, envelope=None):
    return accepted_step_verification(
        step, envelope, is_verification=_is_simple_verification_command
    )


def _answer(*ops, **extra) -> dict:
    """The current contract: a diagnosis and operations, nothing else."""

    item = {"diagnosis": "Scripted.", "repair_type": "ops_fix", "ops": list(ops)}
    return {"output": json.dumps([{**item, **extra}])}


def _source_defect_plan() -> tuple[list[dict], dict]:
    plan = _te412_shaped_plan()
    op = plan[0]["ops"][0]
    right = op["new"]
    op["new"] = wrong = right.replace("name in piles", "name not in piles")
    assert wrong != right
    return plan, c4._replace(wrong, right, c4.SOURCE)


def _assert_rerun_of_accepted_check(facts) -> None:
    """The step was rerun once, with the accepted check, and then completed."""

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert facts.executions == 1
    first, rerun = facts.pytest_runs[:2]
    assert (first.exit, rerun.exit) == (1, 0)
    assert rerun.args == first.args
    assert facts.disposition == "captured"
    assert facts.review["outcome"] == "hold_for_review"


# --- Retained provider answers ------------------------------------------------


def _parse_retained(name: str, **kwargs):
    item = RETAINED[name]
    return parse_bounded_debug_repair_output_strict(
        item["response"],
        authorized_generated_test_paths=item["created_tests"],
        **kwargs,
    )


def test_fixture_is_the_retained_evidence():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256
    for item in RETAINED.values():
        digest = hashlib.sha256(item["response"].encode()).hexdigest()
        assert digest == item["response_sha256"]


@pytest.mark.parametrize("name", ["openai-dotconf", "openai-inventory"])
def test_retained_answer_is_admitted_with_the_accepted_check(name, tmp_path, c2_env):
    item = RETAINED[name]
    answered = json.loads(item["response"])[0]
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_dotconf_acceptance.py").write_text("")
    accepted = _accepted(item["accepted_step"])

    payload = _parse_retained(name, accepted_verification=accepted).payload

    assert payload["ops"] == answered["ops"]
    assert payload["verification"] == item["accepted_step"]["verification"]
    assert bounded_debug_repair_route_rejection(payload, project_dir=tmp_path) is None
    # The route still refuses what the model wrote.
    assert (
        bounded_debug_repair_route_rejection(
            {**payload, "verification": answered["verification_command"]},
            project_dir=tmp_path,
        )
        == "unsupported_verification_command"
    )


def test_retained_answer_without_a_diagnosis_is_not_completed_for_the_model():
    """Pagekit Arm 1 belongs to the older contract; ownership adds no diagnosis."""

    result = _parse_retained("arm1-pagekit", accepted_verification=c4.VERIFY)
    assert result.rejection_reason == "missing_diagnosis"


# --- Lifecycle: the accepted check is rerun -----------------------------------


def test_source_repair_without_a_command_reruns_the_accepted_check(attempt):
    plan, fix = _source_defect_plan()

    facts = attempt(_answer(fix), plan=plan, added=ADDED_TEST)

    _assert_rerun_of_accepted_check(facts)
    assert facts.pytest_runs[1].files[c4.SOURCE] == FIXED_TALLY


def test_attempt_owned_test_repair_without_a_command_reruns_the_accepted_check(
    attempt,
):
    _assert_rerun_of_accepted_check(attempt(_answer(c4.FIX)))


@pytest.mark.parametrize(
    "command",
    [JOINED, WEAKER, "cd /tmp && python -m pytest -q", "true", "", None, ["x"]],
)
def test_legacy_command_is_never_execution_authority(attempt, command):
    facts = attempt(_answer(c4.FIX, verification_command=command))
    _assert_rerun_of_accepted_check(facts)


def test_weaker_legacy_command_cannot_hide_a_failed_repair(attempt):
    facts = attempt(_answer(OTHER_WRONG, verification_command=WEAKER))

    assert facts.status is TaskStatus.FAILED
    assert [run.exit for run in facts.pytest_runs] == [1, 1]
    assert facts.pytest_runs[1].args == facts.pytest_runs[0].args
    assert len(facts.prompts) == 1 and facts.executions == 1
    assert facts.review.get("outcome") != "hold_for_review"


def test_correction_request_keeps_the_accepted_check(attempt):
    stale = _answer(c4._replace("    assert not_there\n", c4.RIGHT))
    facts = attempt(stale, _answer(c4.FIX, verification_command=JOINED))

    _assert_rerun_of_accepted_check(facts)
    assert len(facts.prompts) == 2
    assert "verification" not in facts.prompts[1]


def test_check_comes_from_the_failed_step_not_from_another_one(attempt):
    plan = _te412_shaped_plan()
    plan[1]["verification"] = f"python -m pytest -q {c4.TEST}"

    facts = attempt(_answer(c4.FIX, verification_command=c4.VERIFY), plan=plan)

    _assert_rerun_of_accepted_check(facts)
    assert c4.TEST in facts.pytest_runs[1].args


def test_stored_plan_changed_during_the_call_does_not_change_the_check(
    attempt, db_session_factory
):
    def weaken(_call):
        with db_session_factory() as db:
            task = db.query(Task).one()
            steps = json.loads(task.steps)
            steps[2].update(verification=WEAKER, commands=[WEAKER])
            task.steps = json.dumps(steps)
            db.commit()

    facts = attempt(_answer(OTHER_WRONG), on_invoke=weaken)

    assert facts.status is TaskStatus.FAILED
    assert all(run.args == facts.pytest_runs[0].args for run in facts.pytest_runs)


def test_verification_is_part_of_the_accepted_plan_identity():
    """A Plan with another check does not load this attempt's authority (C5)."""

    plan = _te412_shaped_plan()
    other = _te412_shaped_plan()
    other[2]["verification"] = WEAKER
    assert accepted_plan_identity(plan) != accepted_plan_identity(other)


@pytest.mark.parametrize(
    ("op", "reason"),
    [
        (c4._replace(c4.WRONG, c4.WRONG), "no_content_change"),
        (
            c4._replace(c4.BASE_ASSERT, "    assert True\n"),
            "protected_baseline_content",
        ),
        (
            {"op": "write_file", "path": "pkg/other.py", "content": "X = 1\n"},
            "unauthorized_source_path",
        ),
    ],
)
def test_operation_admission_is_unchanged(attempt, op, reason):
    c4._assert_refused(attempt(_answer(op)), reason)


# --- Steps without a command, and checks that cannot be reused ----------------


def test_step_without_an_executable_check_needs_none_from_the_model(
    attempt, monkeypatch
):
    """C2 Plans declare ops-only steps; a later step verifies them.

    Plan admission refuses a visible stub, so the step's own content check is
    made to report the wrong first version.
    """

    plan, fix = _source_defect_plan()
    checked = []

    def detect(path, **_kwargs):
        wrong = "name not in piles" in path.read_text(encoding="utf-8")
        checked.append((path.name, wrong))
        return [f"{path.name} still contains not-implemented markers"] * wrong

    monkeypatch.setattr(
        ValidatorService, "_detect_placeholder_content", staticmethod(detect)
    )

    facts = attempt(_answer(fix), plan=plan, added=ADDED_TEST)

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert len(facts.prompts) == 1
    assert "do not include a verification command" in facts.prompts[0]
    # The step's expected file is checked again; a later step runs the tests.
    assert [c for c in checked if c[0] == "tally.py"][:2] == [
        ("tally.py", True),
        ("tally.py", False),
    ]
    assert facts.pytest_runs[0].exit == 0
    assert facts.pytest_runs[0].files[c4.SOURCE] == FIXED_TALLY


@pytest.mark.parametrize(
    ("step", "expected"),
    [
        ({"verification": f" {c4.VERIFY} ", "commands": ["x"]}, c4.VERIFY),
        # The accepted command was the step's only check; ops_fix clears commands.
        ({"commands": [c4.VERIFY], "ops": [{}]}, c4.VERIFY),
        ({"commands": [], "verification": None, "ops": [{}]}, ""),
        ({"commands": ["python build.py"], "ops": [{}]}, None),
        ({"commands": [c4.VERIFY, c4.VERIFY]}, None),
        ({}, None),
        (None, None),
    ],
)
def test_which_accepted_check_is_reused(step, expected):
    assert _accepted(step) == expected


def test_a_defective_verifier_is_not_reused():
    command = "python -c \"import sys; assert '--list' in sys.argv\""
    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command=command,
        stderr="Step verification command failed",
    )
    step = {"verification": command}
    assert _accepted(step, envelope) is None


def test_missing_or_unsupported_check_fails_closed(tmp_path, c2_env):
    text = _answer(c4._replace("a", "b", c4.SOURCE))["output"]

    missing = parse_bounded_debug_repair_output_strict(text)
    assert missing.rejection_reason == "missing_verification_command"

    for accepted in (JOINED, "npm run build"):
        payload = parse_bounded_debug_repair_output_strict(
            text, accepted_verification=accepted
        ).payload
        assert payload["verification"] == accepted
        assert (
            bounded_debug_repair_route_rejection(payload, project_dir=tmp_path)
            == "unsupported_verification_command"
        )


# --- Rendered contracts -------------------------------------------------------


@pytest.mark.parametrize("variant", ["bounded", "diff"])
def test_both_prompts_state_the_same_ownership(tmp_path, variant):
    state = p46c02._rebuild(tmp_path, "416")

    def render(**kwargs):
        if variant == "diff":
            return p46c02._diff(state, **kwargs)
        return p46c02._bounded(state, **kwargs).prompt

    owned, supplied = render(step_owns_verification=True), render()

    assert "verification_command" not in owned
    assert (
        "The accepted step's own checks are rerun after the repair; do not include "
        "a verification command." in owned
    )
    assert "set to ops_fix, and an ops array.\n" in owned
    assert "ops array, and verification_command.\n" in supplied
    assert (
        "verification_command must be a runnable verification shell string, not a "
        "mutation command." in supplied
    )


def test_correction_prompt_follows_the_same_ownership():
    data = {"ops": [], "verification": c4.VERIFY}

    def render(**kwargs):
        return _build_bounded_debug_repair_stale_replace_correction_prompt(
            debug_data=data, stale_issues=[], **kwargs
        )

    assert "verification" not in render(step_owns_verification=True)
    assert '"new":"replacement"}]}]\n' in render(step_owns_verification=True)
    assert '}],"verification_command":"python3 -m pytest -q"}]\n' in render()
    assert c4.VERIFY in render()


def test_command_repair_contract_still_needs_its_own_check():
    item = {"diagnosis": "d", "title": "t", "command": c4.VERIFY}

    def parse(**fields):
        return parse_bounded_debug_repair_output_strict(
            json.dumps([{**item, **fields}]), accepted_verification="pytest -q other"
        )

    assert parse().rejection_reason == "missing_verification_command"
    payload = parse(verification_command=c4.VERIFY).payload
    assert (payload["fix_type"], payload["verification"]) == ("command_fix", c4.VERIFY)


def test_documentation_task_completes_without_any_executable_check(
    attempt, monkeypatch
):
    """Verification is task-appropriate: no test run, test file or repair."""

    create = schemas.TaskCreate

    def documentation_task(**fields):
        fields.update(
            title="Installation guide",
            description="Create docs/guide.md explaining how to install the service.",
        )
        return create(**fields)

    monkeypatch.setattr(schemas, "TaskCreate", documentation_task)
    guide = "# Guide\n\nInstall the package, then start the service.\n"
    step = {
        "step_number": 1,
        "description": "Write the guide.",
        "ops": [{"op": "write_file", "path": "docs/guide.md", "content": guide}],
        "commands": [],
        "verification": None,
        "rollback": None,
        "expected_files": ["docs/guide.md"],
    }

    facts = attempt(plan=[step])

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert facts.pytest_runs == [] and facts.prompts == []
    assert facts.disposition == "captured"
