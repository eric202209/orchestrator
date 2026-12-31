"""P46C-01-C4: bounded Debug Repair of test text the current attempt appended.

TE 413 (P46C-01-R3): the source fix was correct, but a regression test the same
attempt appended to an existing test file asserted a wrong value.  Debug Repair
refused every edit of that file and accepted a source replacement whose ``old``
equalled ``new``.

The lifecycle tests run the production Worker body on a git-backed project under
C2: stored Plan, structured execution, the real strict Launcher, Debug Repair
parsing, admission and execution, and completion validation.  Only the repair
response is scripted.  The executor behind the Launcher runs real pytest on the
request's workspace snapshot, which holds trusted fixture content.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models import (
    Task,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
)
from app.services.orchestration.execution import baseline_comparison
from app.services.agents import agent_runtime
from app.services.orchestration.execution.executor import ExecutorService
from app.services.orchestration.execution.structured_op_repair import (
    AttemptAppendedTest,
    replace_in_attempt_appended_test,
)
from app.services.orchestration.phases import execution_loop
from app.services.orchestration.validation.path_authority import (
    AcceptedPathAuthority,
    GrantClass,
    GrantProvenance,
    PathGrant,
    declare,
)
from app.services.sandbox_bridge.contract import (
    ExecutionResult,
    decode_tool_invocation,
    decode_workspace_snapshot,
)
from app.tasks import worker
from app.tests import test_p43_product22_c2_c2b_sandbox_slice as c2b
from app.tests import test_p43_product22_c2_c3b_live_execution as c3b
from app.tests.test_p46c01_c2_candidate_diff_check import (
    ADDED_TEST,
    BASE_TALLY,
    BASE_TEST,
    FIXED_TALLY,
    _submit_git_backed,
    _te412_shaped_plan,
)
from app.tests.test_phase7f_debug_feedback import _FakeDebugRepairRuntime

host = c2b.host
c2_env, no_network = c3b.c2_env, c3b.no_network
no_local_step_execution = c3b.no_local_step_execution

SOURCE, TEST = "pkg/tally.py", "tests/test_tally.py"
VERIFY = "python -m pytest -q tests"
RIGHT = '    assert piles["B"] == [["A", "C", "B"]]\n'
WRONG = '    assert piles["B"] == [["A", "C"]]\n'
WRONG_ADDED = ADDED_TEST.replace(RIGHT, WRONG)
BASE_ASSERT = '    assert piles["B"] == [["A", "B"]]\n'


def _replace(old: str, new: str, path: str = TEST) -> dict:
    return {"op": "replace_in_file", "path": path, "old": old, "new": new}


FIX = _replace(WRONG, RIGHT)


def _repair(*ops: dict, **extra) -> dict:
    item = {
        "diagnosis": "Scripted diagnosis.",
        "repair_type": "ops_fix",
        "ops": list(ops),
        "verification_command": VERIFY,
    }
    return {"output": json.dumps([{**item, **extra}])}


def _run_contained(request) -> ExecutionResult:
    """Run the admitted tool on the snapshot, outside ``subprocess``.

    ``no_local_step_execution`` fails on any ``subprocess`` interpreter, so it
    keeps proving that the product itself never runs the step locally.
    """

    tool, args = decode_tool_invocation(request.code)
    files, _digest = decode_workspace_snapshot(request.workspace_snapshot)
    with tempfile.TemporaryDirectory() as root:
        for relative, data in files:
            target = Path(root, relative)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        output = Path(root, ".out")
        argv = [sys.executable, "-m", tool, *args]
        if tool == "pytest":
            argv += ["-p", "no:cacheprovider", "--rootdir", root]
        script = 'cd "$1" && shift && exec timeout -k 1 "$@" > .out 2> .err'
        seconds = str(request.timeout_seconds)
        pid = os.posix_spawn(
            "/bin/sh",
            ["/bin/sh", "-c", script, "sh", root, seconds, *argv],
            dict(os.environ),
        )
        code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
        text = output.read_text(encoding="utf-8")
        errors = Path(root, ".err").read_text(encoding="utf-8")
    status = {0: "SUCCESS", 124: "TIMEOUT"}.get(code, "EXECUTION_FAILED")
    if status == "TIMEOUT":
        # The hang report names files by the place the Sandbox runs them in.
        code, errors = None, errors.replace(root, "/ws/src")
    return ExecutionResult(request.request_id, status, code, text, errors, duration=0.1)


@pytest.fixture
def attempt(
    c2_env, host, no_network, no_local_step_execution, monkeypatch, db_session_factory
):
    """Run one TE 413-shaped attempt through the Worker and return its facts."""

    def run(*responses, plan=None, added=WRONG_ADDED, on_invoke=None):
        plan = plan or _te412_shaped_plan()
        for step in plan:
            for op in step.get("ops") or []:
                if op.get("content") == ADDED_TEST:
                    op["content"] = added
        seen: list[SimpleNamespace] = []
        # Added tests on the original source, to describe a failure to Repair.
        on_original: list[bool] = []
        failing_alike = baseline_comparison.added_tests_failing_alike

        def observed_failing_alike(*args, **kwargs):
            on_original.append(True)
            try:
                return failing_alike(*args, **kwargs)
            finally:
                on_original.pop()

        monkeypatch.setattr(
            baseline_comparison, "added_tests_failing_alike", observed_failing_alike
        )

        def executor(request, _cancel):
            result = _run_contained(request)
            files, _ = decode_workspace_snapshot(request.workspace_snapshot)
            seen.append(
                SimpleNamespace(
                    on_original=bool(on_original),
                    tool=decode_tool_invocation(request.code)[0],
                    args=decode_tool_invocation(request.code)[1],
                    exit=result.exit_code,
                    files={str(path): data.decode() for path, data in files},
                )
            )
            return result

        provider = _FakeDebugRepairRuntime(list(responses), on_invoke=on_invoke)
        monkeypatch.setattr(settings, "EXECUTION_CONTEXT_TOKENS", 65536)
        monkeypatch.setattr(
            agent_runtime, "create_agent_runtime", lambda *a, **k: provider
        )
        monkeypatch.setattr(
            worker,
            "_execute_planning_phase",
            lambda *a, **k: pytest.fail("Planning must not run for the stored plan"),
        )
        # Failure-memory lookup would contact Qdrant; it is not under test.
        monkeypatch.setattr(
            execution_loop, "_retrieve_debug_repair_knowledge", lambda *a: None
        )
        c3b._eager_delivery(monkeypatch, db_session_factory, lambda: host(executor))
        submitted = _submit_git_backed(db_session_factory, plan)
        db = db_session_factory()
        try:
            execution = db.get(TaskExecution, submitted["task_execution_id"])
            change_set = (
                db.query(TaskExecutionChangeSet)
                .filter_by(task_execution_id=execution.id)
                .one_or_none()
            )
            events = [
                json.loads(line)
                for path in Path(c2_env["RUNTIME_ROOT"]).rglob(
                    f"session_*_task_{submitted['task_id']}.jsonl"
                )
                for line in path.read_text(encoding="utf-8").splitlines()
            ]
            facts = SimpleNamespace(
                status=execution.status,
                error=db.get(Task, submitted["task_id"]).error_message,
                executions=db.query(TaskExecution).count(),
                prompts=provider.prompts,
                pytest_runs=[
                    run
                    for run in seen
                    if run.tool == "pytest"
                    and "--tb=no" not in run.args
                    and not run.on_original
                ],
                # The compact runs that compare with the original project.
                comparison_runs=[run for run in seen if "--tb=no" in run.args],
                review=(change_set.review_decision or {}) if change_set else {},
                disposition=change_set.disposition if change_set else None,
                rejections=[
                    event["details"].get("debug_repair_rejection_reason")
                    for event in events
                    if event["event_type"] == "repair_rejected"
                ],
            )
        finally:
            db.close()
        assert no_network == []
        # The canonical project is never modified before promotion.
        for relative, data in submitted["seed"].items():
            assert (submitted["workspace"] / relative).read_bytes() == data
        return facts

    return run


def _assert_refused(facts, reason: str) -> None:
    """Refused before mutation: no second attempt, and nothing it asked for."""

    assert reason in facts.rejections, (facts.rejections, facts.error)
    assert len(facts.prompts) == 1
    assert facts.executions == 1
    assert_left_to_review(facts)
    assert {run.exit for run in facts.pytest_runs} == {1}
    first = facts.pytest_runs[0].files
    assert all(run.files == first for run in facts.pytest_runs)


def assert_left_to_review(facts) -> None:
    """Only the attempt's own tests fail: held as before a repair, not passed."""

    assert facts.status is TaskStatus.DONE, facts.error
    assert facts.review["outcome"] == "hold_for_review"
    assert facts.review["verification_insufficient"] is True
    behavior = facts.review["task_behavior_verification"]
    assert behavior["status"] == "generated_tests_failing"
    assert behavior["own_failing_tests"]
    assert facts.pytest_runs[-1].files == facts.pytest_runs[0].files


# --- The demonstrated repair, through completion ------------------------------


def test_wrong_appended_assertion_is_repaired_and_attempt_completes(attempt):
    facts = attempt(_repair(FIX))

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert len(facts.prompts) == 1 and facts.executions == 1
    first, rerun = facts.pytest_runs[0], facts.pytest_runs[1]
    assert (first.exit, rerun.exit) == (1, 0)
    assert first.files[TEST] == BASE_TEST + WRONG_ADDED
    assert rerun.files[TEST] == BASE_TEST + ADDED_TEST
    assert rerun.files[SOURCE] == FIXED_TALLY
    assert facts.disposition == "captured"
    assert facts.review["outcome"] == "hold_for_review"


def test_prompt_names_and_shows_the_repairable_region(attempt):
    prompt = attempt(_repair(FIX)).prompts[0]

    first_line = BASE_TEST.count("\n") + 1
    assert f"{TEST}: only what you added, from line {first_line} on" in prompt
    assert WRONG.strip() in prompt.split("## CURRENT SOURCE", 1)[1]


def test_failing_line_far_into_the_appended_text_is_shown(attempt):
    """TE 413: the window at the start of the append showed no failing line."""

    added = ADDED_TEST + "".join(
        f"\n\ndef test_filler_{index}():\n"
        '    assert transfer({"B": []}, ["A", "B"], "A") is None\n'
        for index in range(40)
    )
    added += WRONG_ADDED.replace("test_skips_eliminated", "test_late")

    facts = attempt(_repair(FIX), added=added)

    context = facts.prompts[0].split("## CURRENT SOURCE", 1)[1]
    assert WRONG.strip() in context
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)


@pytest.mark.parametrize("commands", [[], [VERIFY]])
def test_repair_when_the_append_step_itself_fails(attempt, commands):
    plan = _te412_shaped_plan()
    plan[1].update(verification=VERIFY, commands=commands)

    facts = attempt(_repair(FIX), plan=plan)

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert f"{TEST}: only what you added" in facts.prompts[0]
    assert facts.pytest_runs[-1].files[TEST] == BASE_TEST + ADDED_TEST


# --- Protected content --------------------------------------------------------

BASE_TAIL = BASE_TEST[-20:]
SHARED = '    piles = {"B": []}\n'
BASE_NAME = "test_transfer_to_next"


@pytest.mark.parametrize(
    ("reason", "op"),
    [
        ("protected_baseline_content", _replace(BASE_ASSERT, "    assert True\n")),
        (
            "protected_baseline_content",
            _replace(BASE_TAIL + WRONG_ADDED, BASE_TAIL + ADDED_TEST),
        ),
        # Baseline bytes stay, but the last baseline test would be extended.
        (
            "protected_baseline_content",
            _replace(WRONG_ADDED, "    piles.clear()\n" + ADDED_TEST),
        ),
        ("appended_test_target_ambiguous", _replace(SHARED, SHARED + "    pass\n")),
        (
            "appended_test_structure_changed",
            _replace(WRONG, f"{RIGHT}\n\ndel {BASE_NAME}\n"),
        ),
        (
            "appended_test_structure_changed",
            _replace(WRONG, f"{RIGHT}\n\ndef {BASE_NAME}():\n    pass\n"),
        ),
        ("appended_test_structure_changed", _replace(WRONG_ADDED, "\n")),
        ("appended_test_structure_changed", _replace(WRONG, "    pass\n")),
        (
            "unauthorized_source_path",
            {"op": "write_file", "path": TEST, "content": BASE_TEST + ADDED_TEST},
        ),
        (
            "unauthorized_source_path",
            {"op": "append_file", "path": TEST, "content": "\n"},
        ),
        ("unauthorized_source_path", _replace("a", "b", "tests/test_other.py")),
    ],
)
def test_repair_outside_attempt_appended_text_is_refused(attempt, reason, op):
    _assert_refused(attempt(_repair(op)), reason)


def test_one_protected_op_refuses_the_whole_repair(attempt):
    facts = attempt(_repair(FIX, _replace(BASE_ASSERT, "    assert True\n")))

    _assert_refused(facts, "protected_baseline_content")


def test_candidate_changed_during_the_provider_call_is_refused(attempt, c2_env):
    def mutate(_call):
        (path,) = [
            path
            for path in Path(c2_env["RUNTIME_ROOT"]).glob(f"tasks/**/{TEST}")
            if ".agent" not in path.parts
        ]
        path.write_text(path.read_text() + "# concurrent\n")

    facts = attempt(_repair(FIX), on_invoke=mutate)

    assert "appended_test_candidate_stale" in facts.rejections
    assert all(RIGHT not in run.files[TEST] for run in facts.pytest_runs)
    assert facts.review["verification_insufficient"] is True


def test_stale_correction_is_bounded_like_the_first_answer(attempt):
    stale = _repair(_replace("    assert not_there\n", RIGHT))

    corrected = attempt(stale, _repair(FIX))
    assert corrected.status is TaskStatus.DONE, corrected.error
    assert len(corrected.prompts) == 2


def test_stale_correction_cannot_reach_baseline_tests(attempt):
    stale = _repair(_replace("    assert not_there\n", RIGHT))

    facts = attempt(stale, _repair(_replace(BASE_ASSERT, "    assert True\n")))

    assert facts.rejections == ["protected_baseline_content"]
    assert_left_to_review(facts)


def test_ownership_needs_this_attempts_exact_evidence(attempt, monkeypatch):
    """Vary one fact at a time on the real state of a running attempt."""

    derive = execution_loop.derive_bounded_debug_repair_appended_tests
    owned: dict[str, list[str]] = {}

    def probe(**kwargs):
        state, task = kwargs["orchestration_state"], kwargs["task"]
        execution_id = kwargs["task_execution_id"]
        root = Path(kwargs["project_dir"])

        def check(name, **changes):
            owned[name] = list(derive(**{**kwargs, **changes}))

        fields = {
            "task_description": state.task_description,
            "execution_results": state.execution_results,
            "status": state.status,
        }
        result = derive(**kwargs)
        check("real")
        check("other_execution", task_execution_id=execution_id + 1)
        check("finished_execution", task_execution_status="failed")
        check("other_plan", accepted_plan=kwargs["accepted_plan"][:2])
        check("no_authority", accepted_path_authority=None)
        check(
            "published",
            task=SimpleNamespace(id=task.id, workspace_status="promoted"),
        )
        check(
            "no_append_result",
            orchestration_state=SimpleNamespace(**{**fields, "execution_results": []}),
        )
        check(
            "acceptance_file",
            orchestration_state=SimpleNamespace(
                **{
                    **fields,
                    "task_description": "Independent acceptance contract (required):\n"
                    f"- `python -m pytest {TEST} -q`\n",
                }
            ),
        )
        (snapshot,) = root.glob(f".agent/auto-snapshots/*/{TEST}")
        for name, path, data in (
            ("edited_baseline", root / TEST, b"# edited\n"),
            ("other_snapshot", snapshot, b"# edited\n"),
        ):
            original = path.read_bytes()
            path.write_bytes(data + original)
            check(name)
            path.write_bytes(original)
        snapshot.rename(snapshot.with_suffix(".bak"))
        check("no_snapshot")
        snapshot.with_suffix(".bak").rename(snapshot)
        return result

    monkeypatch.setattr(
        execution_loop, "derive_bounded_debug_repair_appended_tests", probe
    )

    assert attempt(_repair(FIX)).status is TaskStatus.DONE
    assert owned.pop("real") == [TEST]
    assert len(owned) == 10
    assert not any(owned.values()), owned


def test_file_also_edited_by_a_replace_op_stays_protected(attempt):
    plan = _te412_shaped_plan()
    plan[1]["ops"].insert(0, _replace(BASE_ASSERT, BASE_ASSERT + "    assert piles\n"))

    _assert_refused(attempt(_repair(FIX), plan=plan), "unauthorized_source_path")


# --- Executor enforcement, independent of the parser --------------------------


def _authority(root: Path) -> AcceptedPathAuthority:
    return AcceptedPathAuthority.create(
        accepted_plan_identity="a" * 64,
        workspace_identity=str(root.resolve()),
        maximum_scope_digest="b" * 64,
        grants=(
            PathGrant(
                path=declare(TEST),
                grant_class=GrantClass.EXISTING_MUTABLE,
                provenance=GrantProvenance.ACCEPTED_PLAN,
                baseline_content_hash="c" * 64,
            ),
        ),
    )


@pytest.mark.parametrize(
    ("code", "op", "drift"),
    [
        (None, FIX, ""),
        ("protected_baseline_content", _replace(BASE_ASSERT, "    pass\n"), ""),
        (
            "appended_test_operation_not_allowed",
            {"op": "write_file", "path": TEST, "content": ADDED_TEST},
            "",
        ),
        # Without the bound the executor would fall back to a regex match.
        ("appended_test_target_missing", _replace("assert piles.+B.+", "pass"), ""),
        ("appended_test_candidate_stale", FIX, "# drift\n"),
    ],
)
def test_executor_enforces_the_admitted_region(tmp_path, code, op, drift):
    target = tmp_path / TEST
    target.parent.mkdir()
    before = BASE_TEST + WRONG_ADDED + drift
    target.write_text(before)

    result = ExecutorService.execute_file_ops(
        tmp_path,
        [op],
        accepted_path_authority=_authority(tmp_path),
        debug_repair_appended_tests={
            TEST: AttemptAppendedTest(BASE_TEST.encode(), WRONG_ADDED.encode())
        },
    )

    assert result["success"] is (code is None), result
    assert (result.get("authority_error") or {}).get("code") == code
    assert target.read_text() == (before if code else BASE_TEST + ADDED_TEST)


@pytest.mark.parametrize(
    ("appended", "old", "new"),
    [
        ("\nimport os\n", "import os", f"import os as {BASE_NAME}"),
        ("\nlimit: int = 1\n", "limit: int", f"{BASE_NAME}: int"),
        ("\nif transfer:\n    limit = 1\n", "limit =", f"{BASE_NAME} ="),
    ],
)
def test_appended_statement_cannot_rebind_a_baseline_test(appended, old, new):
    owned = AttemptAppendedTest(BASE_TEST.encode(), appended.encode())

    assert replace_in_attempt_appended_test(
        owned, owned.content, _replace(old, new)
    ) == (owned.content, "appended_test_structure_changed")


# --- Repair progress and budget -----------------------------------------------


def test_identical_source_replacement_is_not_repair_progress(attempt):
    body = FIXED_TALLY.split("\n", 2)[2]

    _assert_refused(attempt(_repair(_replace(body, body, SOURCE))), "no_content_change")


def test_ops_that_cancel_out_are_not_repair_progress(attempt):
    facts = attempt(_repair(FIX, _replace(RIGHT, WRONG)))

    _assert_refused(facts, "no_content_change")


def test_changed_but_wrong_repair_reruns_once_and_is_put_back(attempt):
    other = '    assert piles["B"] == [["A"]]\n'

    facts = attempt(_repair(_replace(WRONG, other)), _repair(FIX))

    assert_left_to_review(facts)
    assert len(facts.prompts) == 1 and facts.executions == 1
    assert [run.exit for run in facts.pytest_runs[:2]] == [1, 1]
    assert other in facts.pytest_runs[1].files[TEST]


def test_vacuous_assertion_is_still_blocked_at_completion(attempt):
    """Existing safeguard: the rerun passes, but the attempt does not complete."""

    facts = attempt(_repair(_replace(WRONG, "    assert True\n")))

    assert facts.status is TaskStatus.FAILED
    assert "cannot fail meaningfully" in facts.error
    assert facts.review.get("outcome") != "hold_for_review"


def test_genuine_source_repair_is_unchanged(attempt):
    plan = _te412_shaped_plan()
    plan[0]["ops"][0]["new"] = plan[0]["ops"][0]["new"].replace(
        "position + 1", "position + 3"
    )

    facts = attempt(
        _repair(_replace("position + 3", "position + 1", SOURCE)),
        plan=plan,
        added=ADDED_TEST,
    )

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    # The repaired candidate passes; its test then runs once on the original source.
    candidate, baseline = facts.pytest_runs[-1], facts.comparison_runs[-1]
    assert candidate.files[SOURCE] == FIXED_TALLY
    assert baseline.files[SOURCE] == BASE_TALLY
    assert ADDED_TEST in candidate.files[TEST] and ADDED_TEST in baseline.files[TEST]


def test_attempt_created_test_file_remains_repairable(attempt):
    created = "tests/test_skip.py"
    header = "from pkg.tally import transfer\n"
    plan = _te412_shaped_plan()
    plan[1]["expected_files"] = [created]
    plan[1]["ops"] = [
        {"op": "write_file", "path": created, "content": header + WRONG_ADDED}
    ]

    facts = attempt(_repair(_replace(WRONG, RIGHT, created)), plan=plan)

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert "Attempt-appended test repair contract" not in facts.prompts[0]
    assert facts.pytest_runs[-1].files[created] == header + ADDED_TEST
