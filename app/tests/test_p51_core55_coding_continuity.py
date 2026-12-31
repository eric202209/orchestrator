"""A right change is not lost because the attempt's own test is wrong.

The lifecycle tests run the production Worker with real pytest behind the
strict Launcher; only the repair answers are scripted.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import tasks as tasks_api
from app.models import Task, TaskExecution, TaskExecutionChangeSet, TaskStatus, User
from app.services.agents import agent_runtime
from app.services.orchestration.phases.reviewed_change import edit_operations
from app.services.orchestration.diagnostics.debug_feedback import (
    parse_bounded_debug_repair_output_strict,
)
from app.services.orchestration.planning.task_bootstrap_contract import (
    explicit_test_writing_requirement,
)
from app.tasks import worker
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4
from app.tests.test_phase7f_debug_feedback import _FakeDebugRepairRuntime

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

WRONG_LINE = '    assert transfer({"B": []}, ["A", "B"], "A") == "nothing"\n'
WRONG_TEST = "\n\ndef test_wrong():\n" + WRONG_LINE
WRONG_ID = f"{c4.TEST}::test_wrong"
# One added test shows the change, one expects something the Task never said.
ONE_WRONG = c4.ADDED_TEST + WRONG_TEST
UNREADABLE = {"output": "I could not find a correction."}


def _assert_left_to_review(facts, source: str = c4.FIXED_TALLY) -> None:
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert facts.executions == 1
    last = facts.pytest_runs[-1].files
    assert last[c4.SOURCE] == source
    # The failing test is still there, and named as failing.
    assert last[c4.TEST] == c4.BASE_TEST + ONE_WRONG
    assert facts.disposition == "captured"
    assert facts.review["outcome"] == "hold_for_review"
    assert facts.review["publication_eligible"] is False
    assert facts.review["verification_insufficient"] is True
    behavior = facts.review["task_behavior_verification"]
    assert behavior["status"] == "generated_tests_failing"
    assert behavior["own_failing_tests"] == [WRONG_ID]
    assert "may be wrong" in behavior["limitation"]


@pytest.mark.parametrize(
    "answer",
    [
        UNREADABLE,
        c4._repair(c4._replace(c4.BASE_ASSERT, "    assert True\n")),
        c4._repair(c4._replace(WRONG_TEST, "")),
    ],
    ids=["unreadable", "original_test", "removes_the_test"],
)
def test_a_refused_repair_does_not_cost_the_change(attempt, answer):
    facts = attempt(answer, added=ONE_WRONG)
    assert len(facts.prompts) == 1 and facts.rejections[0]
    _assert_left_to_review(facts)


def test_the_change_from_before_a_useless_repair_is_kept(attempt):
    spoiled = c4._replace("def transfer", "SPOILED = 1\n\n\ndef transfer", c4.SOURCE)
    facts = attempt(c4._repair(spoiled), added=ONE_WRONG)
    assert "SPOILED" in facts.pytest_runs[1].files[c4.SOURCE]
    _assert_left_to_review(facts)


def test_what_an_improving_repair_replaced_does_not_come_back(attempt):
    """Each repair corrects the code; only a wrong line of the added test is left."""

    plan = c4._te412_shaped_plan()
    levels = "ONE = 0\nTWO = 0\n\n\ndef transfer"
    plan[0]["ops"].append(c4._replace("def transfer", levels, c4.SOURCE))
    module = c4.SOURCE.removesuffix(".py").replace("/", ".")
    checks = (
        "\n\ndef test_steps():\n"
        f"    import {module} as levels\n\n"
        "    assert levels.ONE == 1\n"
        "    assert levels.TWO == 2\n"
        '    assert levels.ONE == "nothing"\n'
    )
    facts = attempt(
        c4._repair(c4._replace("ONE = 0", "ONE = 1", c4.SOURCE)),
        c4._repair(c4._replace("TWO = 0", "TWO = 2", c4.SOURCE)),
        UNREADABLE,
        plan=plan,
        added=c4.ADDED_TEST + checks,
    )
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert "ONE = 1\nTWO = 2\n" in facts.pytest_runs[-1].files[c4.SOURCE]
    assert facts.review["publication_eligible"] is False
    behavior = facts.review["task_behavior_verification"]
    assert behavior["own_failing_tests"] == [f"{c4.TEST}::test_steps"]


def test_a_broken_original_test_still_ends_the_attempt(attempt):
    plan = c4._te412_shaped_plan()
    operation = plan[0]["ops"][0]
    broken = operation["new"].replace("position + 1", "position + 2")
    assert broken != operation["new"]
    operation["new"] = broken
    facts = attempt(UNREADABLE, plan=plan, added=ONE_WRONG)
    assert facts.status is TaskStatus.FAILED
    assert facts.review.get("outcome") != "hold_for_review"


def test_a_right_change_with_only_wrong_added_tests_is_not_lost(attempt):
    facts = attempt(UNREADABLE, added=WRONG_TEST)
    c4.assert_left_to_review(facts)
    assert facts.pytest_runs[-1].files[c4.SOURCE] == c4.FIXED_TALLY


def test_a_change_that_breaks_an_original_test_is_not_left_to_review(attempt):
    plan = c4._te412_shaped_plan()
    plan[0]["ops"][0]["new"] = "    raise KeyError(loser)\n"
    facts = attempt(UNREADABLE, plan=plan, added=WRONG_TEST)
    assert facts.status is TaskStatus.FAILED
    assert facts.review.get("outcome") != "hold_for_review"


ANSWER = json.dumps(
    [
        {
            "diagnosis": "The list [1] is read twice.",
            "repair_type": "ops_fix",
            "ops": [
                {"op": "replace_in_file", "path": "src/a.py", "old": "x", "new": "y"}
            ],
        }
    ]
)


@pytest.mark.parametrize(
    ("text", "read"),
    [
        (ANSWER, True),
        (f"Checking how span [a, b) works.{ANSWER}", True),
        (f"```json\n{ANSWER}\n```\nDone.", True),
        (f"{ANSWER}\n{ANSWER}", False),
        (f"Either {ANSWER} or {ANSWER}", False),
        (f"Fix: {ANSWER[:-2]}", False),
        ("Nothing to do.", False),
    ],
)
def test_one_repair_with_a_sentence_around_it_is_read(text, read):
    result = parse_bounded_debug_repair_output_strict(
        text, source_edit_context=True, accepted_verification="python -m pytest -q"
    )
    assert (result.payload is not None) is read
    assert read or result.rejection_reason == "json_parse_failed"


@pytest.mark.parametrize(
    ("text", "required"),
    [
        ("Add a docstring in the usual style and tests to tests/test_a.py.", True),
        ("Add types, a line in CHANGELOG and tests to testing/test_ini.py.", True),
        ("Add an example to both docstrings and tests to glom/test/test_g.py.", True),
        ("Do not add a helper and tests to tests/test_a.py.", False),
        ("Add support for fixtures and tests in nested folders.", False),
        ("Update the docstring and tests in tests/test_a.py.", False),
        ("Add a flag, and run the tests in tests/test_a.py.", False),
    ],
)
def test_tests_named_later_in_a_list_are_required_too(text, required):
    assert explicit_test_writing_requirement(text).required is required


# --- The kept change is corrected, not published --------------------------------


def _accept(db, task_id: int, execution_id: int):
    return tasks_api.accept_latest_task_change_set(
        task_id,
        tasks_api.TaskChangeSetAcceptRequest(task_execution_id=execution_id),
        db=db,
        current_user=db.query(User).one(),
    )


class _Provider(_FakeDebugRepairRuntime):
    """The scripted answers, for the Worker's own runtime too."""

    def get_backend_metadata(self):
        return {"backend": "openai_chat_completions", "model_family": "scripted"}

    async def get_session_context(self):
        return {}

    async def execute_task(self, prompt, *args, **kwargs):
        return await self.invoke_prompt(prompt)


@pytest.fixture
def send_back(attempt, monkeypatch, db_session_factory):
    """Keep a change with a wrong own test, then ask for a correction of it."""

    plan_for_real = worker._execute_planning_phase

    def run(
        *answers,
        before_retry=None,
        note="test_wrong expects a value nobody set",
        first=None,
        retry=None,
    ):
        kept = attempt(UNREADABLE, **(first or {"added": ONE_WRONG}))
        if first is None:
            _assert_left_to_review(kept)
        db = db_session_factory()
        try:
            task = db.query(Task).one()
            source = db.query(TaskExecution).one()
            project = c4_project_root(db, task)
            untouched = {
                path: (project / path).read_bytes() for path in (c4.SOURCE, c4.TEST)
            }
            with pytest.raises(HTTPException) as refused:
                _accept(db, task.id, source.id)
            assert refused.value.status_code == 409
            if first is None:
                assert "publication_verification_unresolved" in refused.value.detail
                assert WRONG_ID in refused.value.detail
            for path, content in untouched.items():
                assert (project / path).read_bytes() == content
            user = db.query(User).one()
            tasks_api.request_task_workspace_changes(
                task.id,
                tasks_api.TaskPromotionRequest(note=note),
                db=db,
                current_user=user,
            )
            if before_retry:
                before_retry(project)
            provider = _Provider(list(answers))
            monkeypatch.setattr(
                agent_runtime, "create_agent_runtime", lambda *a, **k: provider
            )
            monkeypatch.setattr(
                worker, "create_agent_runtime", lambda *a, **k: provider
            )
            monkeypatch.setattr(worker, "_execute_planning_phase", plan_for_real)
            tasks_api.retry_task(
                task.id,
                tasks_api.TaskRetryRequest(
                    retry_intent="request_changes",
                    create_new_session=True,
                    **(retry or {}),
                ),
                db=db,
                current_user=user,
            )
            db.expire_all()
            second = db.query(TaskExecution).order_by(TaskExecution.id.desc()).first()
            return SimpleNamespace(
                db=db,
                task=db.query(Task).one(),
                source=source,
                execution=second,
                prompts=provider.prompts,
                project=project,
            )
        finally:
            db.rollback()

    return run


def c4_project_root(db, task) -> Path:
    from app.services.tasks.service import TaskService

    return TaskService(db).get_project_root(task.project)


CORRECTION = {
    "output": json.dumps(
        [
            {
                "step_number": 2,
                "ops": [
                    {"keep": 1},
                    c4._replace(
                        WRONG_LINE, WRONG_LINE.replace('== "nothing"', "is None")
                    ),
                ],
            }
        ]
    )
}


def test_request_changes_continues_the_reviewed_change(send_back):
    facts = send_back(CORRECTION)

    assert facts.execution.id != facts.source.id
    assert facts.execution.status is TaskStatus.DONE, facts.task.error_message
    # One request, without a search, that shows the change and what is wrong.
    assert len(facts.prompts) == 1
    prompt = facts.prompts[0]
    assert "result was reviewed" in prompt and "nobody set" in prompt
    assert WRONG_ID in prompt and "E   AssertionError: assert None" in prompt
    assert "Warning" not in prompt
    assert "for name in ballot[position + 1 :]" in prompt

    from app.services.tasks.service import TaskService

    change = TaskService(facts.db).get_task_execution_change_set(
        task_execution_id=facts.execution.id
    )
    # The complete change against the project, not only the correction.
    assert sorted(change["modified_files"]) == [c4.SOURCE, c4.TEST]
    decision = change["review_decision"]
    assert decision["outcome"] == "hold_for_review"
    assert "own_failing_tests" not in decision["task_behavior_verification"]

    _accept(facts.db, facts.task.id, facts.execution.id)
    assert (facts.project / c4.SOURCE).read_text() == c4.FIXED_TALLY
    published = (facts.project / c4.TEST).read_text()
    assert published.startswith(c4.BASE_TEST + c4.ADDED_TEST)
    assert "is None" in published and "nothing" not in published


def _correct(*steps):
    return {"output": json.dumps(list(steps))}


def test_a_failed_attempt_is_corrected_from_the_changes_it_kept(send_back):
    """The code is right and one line of the added test is refused."""

    line = "    assert transfer or True\n"
    replaced = c4._replace(c4.ADDED_TEST.strip() + "\n" + line, c4.ADDED_TEST.strip())
    facts = send_back(
        _correct({"step_number": 2, "ops": [{"keep": 1}, replaced]}),
        first={"added": c4.ADDED_TEST + line},
    )
    assert facts.source.status is TaskStatus.FAILED
    assert facts.execution.status is TaskStatus.DONE, facts.task.error_message
    assert len(facts.prompts) == 1
    assert "ended before it was complete" in facts.prompts[0]

    _accept(facts.db, facts.task.id, facts.execution.id)
    assert (facts.project / c4.SOURCE).read_text() == c4.FIXED_TALLY


def test_a_refused_step_says_which_line_and_repair_sees_the_file(attempt):
    vacuous = c4.ADDED_TEST + "    assert transfer or True\n"
    facts = attempt(UNREADABLE, added=vacuous)
    assert facts.status is TaskStatus.FAILED
    line = (c4.BASE_TEST + vacuous).splitlines().index("    assert transfer or True")
    prompt = facts.prompts[0]
    assert f"({c4.TEST}:{line + 1}: assert transfer or True)" in prompt
    assert "A check refused the change" in prompt
    assert f"### {c4.TEST} (the complete file)" in prompt


@pytest.mark.parametrize("command", ["", "python -m pytest -q tests/test_a.py"])
def test_a_refused_line_is_not_taken_for_a_failed_test(command):
    from app.services.orchestration.diagnostics.debug_feedback import (
        build_debug_feedback_envelope,
    )

    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=2,
        failure_phase="step_validation",
        failed_command=command,
        return_code=0,
        validator_reasons=[
            "Test contains an assertion that cannot fail meaningfully "
            "(tests/test_a.py:7: assert c.next_event() is NEED_DATA or True)"
        ],
    )
    assert envelope.failure_class == "completion_validation_failed"
    assert envelope.eligible_for_debug_repair


def test_a_change_without_a_test_is_continued_with_a_check(
    send_back, db_session_factory
):
    def only_source_was_changed(_project):
        with db_session_factory() as db:
            db.query(TaskExecutionChangeSet).one().modified_files = [c4.SOURCE]
            db.commit()

    check = {
        "step_number": 2,
        "description": "Test the change",
        "ops": [{"op": "append_file", "path": c4.TEST, "content": c4.ADDED_TEST}],
        "commands": [],
        "verification": "python -m pytest -q tests",
        "expected_files": [c4.TEST],
    }
    facts = send_back(_correct(check), before_retry=only_source_was_changed)
    assert len(facts.prompts) == 1 and "No step checks the change" in facts.prompts[0]
    assert facts.execution.status is TaskStatus.DONE, facts.task.error_message


def test_a_large_change_shows_the_files_the_problems_name():
    from app.services.orchestration.planning import plan_correction

    plan = [
        {"ops": [{"op": "write_file", "path": f"pkg/{name}.py", "content": name * 300}]}
        for name in "ab"
    ]

    def prompt(reason):
        return plan_correction.build_plan_correction_prompt(
            task="t",
            context="",
            plan=plan,
            reasons=[reason],
            without_bodies=True,
            reviewed=True,
        )

    text = prompt("The loop in pkg/b.py is wrong.")
    assert "b" * 300 in text and "a" * 300 not in text
    assert "a" * 300 not in prompt("Something is wrong")
    assert plan_correction.named_paths(plan, ["See a.py."]) == ["pkg/a.py"]
    assert plan_correction.named_paths(plan, ["Something is wrong"]) == []


def test_a_correction_is_judged_like_any_other_plan(send_back):
    reach = json.dumps(
        [
            {
                "step_number": 2,
                "ops": [{"keep": 1}, c4._replace(c4.BASE_ASSERT, "    assert True\n")],
            }
        ]
    )
    facts = send_back(*[{"output": reach}] * 4)
    assert facts.prompts and "result was reviewed" in facts.prompts[0]
    assert facts.execution.status is TaskStatus.FAILED
    # Emptying a test of the project got no further than its own step.
    assert "cannot fail meaningfully" in facts.prompts[1]
    assert (facts.project / c4.TEST).read_text() == c4.BASE_TEST


def test_a_change_of_a_moved_project_is_planned_anew(send_back):
    def edit_project(project):
        source = project / c4.SOURCE
        source.write_text("# published meanwhile\n" + source.read_text())
        c4_git_commit(project)

    facts = send_back(*[{"output": "[]"}] * 6, before_retry=edit_project)
    assert facts.prompts
    assert all("result was reviewed" not in prompt for prompt in facts.prompts)


def test_a_change_too_large_to_show_is_planned_anew(send_back, monkeypatch):
    from app.services.orchestration.phases import planning_correction

    fits = planning_correction.fits_provider_request
    monkeypatch.setattr(
        planning_correction,
        "fits_provider_request",
        lambda prompt: "result was reviewed" not in prompt and fits(prompt),
    )
    facts = send_back(*[{"output": "[]"}] * 6)
    assert facts.prompts
    assert all("result was reviewed" not in prompt for prompt in facts.prompts)


def c4_git_commit(project: Path) -> None:
    from app.tests.test_p46c01_c2_candidate_diff_check import _git

    assert _git(project, "commit", "-qam", "meanwhile").returncode == 0


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("a\nb\n", "a\nb\nc\n"),
        ("a\nb", "a\nb\nc"),
        ("x\ny\nx\ny\nx\n", "x\ny\nz\nx\ny\nw\n"),
        ("a\n\n\nb\n\n\nc\n", "a\n\n\nn\n\n\nb\n\n\nm\n\n\nc\n"),
        ("a\nb\nc\n", "c\n"),
        ("a\nb\n", ""),
        ("", "a\n"),
        ("same\n" * 9, "same\n" * 4 + "other\n" + "same\n" * 5),
    ],
)
def test_a_change_written_as_operations_gives_the_same_file(before, after):
    text = before
    for operation in edit_operations("m.py", before, after):
        if operation["op"] == "append_file":
            text += operation["content"]
            continue
        assert before == "" or text.count(operation["old"]) == 1
        text = text.replace(operation["old"], operation["new"], 1)
    assert text == after


def test_an_edit_of_planned_text_is_applied_to_the_operation_writing_it(tmp_path):
    from app.services.orchestration.planning.plan_correction import (
        fold_edits_of_own_text,
    )

    (tmp_path / "m.py").write_text("a = 1\nb = 2\n")

    def fold(*operations):
        plan = [{"ops": [operation]} for operation in operations]
        return [
            op for step in fold_edits_of_own_text(plan, tmp_path) for op in step["ops"]
        ]

    def replace(old, new):
        return {"op": "replace_in_file", "path": "m.py", "old": old, "new": new}

    append = {"op": "append_file", "path": "m.py", "content": "c = 3\nd = 3\n"}
    # Two corrections of the same written text, each applied to the last result.
    assert fold(append, replace("c = 3", "c = 4"), replace("c = 4", "c = 5")) == [
        {**append, "content": "c = 5\nd = 3\n"}
    ]
    # The project has it too, it occurs twice, or nothing before writes it.
    for untouched in (
        (replace("a = 1", "a = 1\nb = 2"), replace("b = 2", "b = 3")),
        (append, replace(" = 3", " = 4")),
        (replace("c = 3", "c = 4"), append),
        # Text of a file the Plan deletes afterwards is no longer there.
        (append, {"op": "delete_file", "path": "m.py"}, replace("c = 3", "c = 4")),
    ):
        assert fold(*untouched) == list(untouched)


# --- An own test that never ends ------------------------------------------------


def test_an_own_test_that_never_ends_is_named(tmp_path):
    from app.services.orchestration.execution.baseline_comparison import (
        hanging_own_test,
    )

    original, changed = tmp_path / "original", tmp_path / "changed"
    for root, extra in (
        (original, ""),
        (
            changed,
            "\n\nclass TestNew:\n    def " "test_endless(self):\n        spin()\n",
        ),
    ):
        (root / "tests").mkdir(parents=True)
        (root / "tests/test_a.py").write_text("def test_old():\n    pass\n" + extra)

    def record(name):
        return (
            "Verification timed out after 60s.\n=== FAILURES ===\n"
            f"____ {name} ____\ntests/test_a.py:7: in {name}\npkg/a.py:3: in spin\n"
            "E   Timeout: this test never finished; it was still here when stopped\n"
        )

    found = hanging_own_test(record("test_endless"), original, changed)
    assert found == "tests/test_a.py::TestNew::test_endless"
    assert hanging_own_test(record("test_old"), original, changed) == ""
    assert hanging_own_test("1 failed in 2s", original, changed) == ""


ENDLESS_TEST = "\n\ndef test_endless():\n    while True:\n        pass\n"
ENDLESS_ID = f"{c4.TEST}::test_endless"


def test_only_a_run_of_the_endless_test_is_not_repeated(tmp_path, monkeypatch):
    from app.services.orchestration.execution import baseline_comparison

    monkeypatch.setattr(
        baseline_comparison,
        "_known_unfinished",
        lambda *_: {"tests/test_a.py::TestNew::test_endless": "record"},
    )

    (tmp_path / "m.py").write_text("a = 1\n")

    def known(*arguments):
        return baseline_comparison.known_endless_run(
            None, project_dir=tmp_path, pytest_args=["-q", *arguments]
        )

    for arguments in (
        ["tests/test_a.py"],
        ["tests/test_a.py::TestNew"],
        ["tests/test_a.py::TestNew::test_endless"],
    ):
        assert known(*arguments) == "record"
    for arguments in (
        ["tests/test_a.py::test_old"],
        ["tests/test_a.py::TestNe"],
        ["tests/test_a.py", "-k", "old"],
        ["tests/test_a.py", "--deselect=tests/test_a.py::TestNew::test_endless"],
    ):
        assert known(*arguments) == ""


@pytest.fixture
def short_runs(monkeypatch):
    from app.services.orchestration.execution import sandbox_gateway

    monkeypatch.setattr(sandbox_gateway, "C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS", 4)


def test_other_failures_are_shown_beside_an_endless_test(attempt, short_runs):
    facts = attempt(UNREADABLE, added=c4.ADDED_TEST + ENDLESS_TEST + WRONG_TEST)

    assert len(facts.prompts) == 1
    assert "test_endless" in facts.prompts[0]
    assert "assert None == 'nothing'" in facts.prompts[0]
    # Neither is corrected: the change is kept, and both are named.
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    behavior = facts.review["task_behavior_verification"]
    assert behavior["own_failing_tests"] == [ENDLESS_ID, WRONG_ID]
    assert "never finished" in behavior["own_failure_report"]
    assert "assert None == 'nothing'" in behavior["own_failure_report"]
    assert facts.review["publication_eligible"] is False


def test_a_change_that_makes_an_original_test_endless_is_not_kept(attempt, short_runs):
    endless = c4._replace(
        "def transfer", "while True:\n    pass\n\n\ndef transfer", c4.SOURCE
    )
    facts = attempt(c4._repair(endless), UNREADABLE, added=ONE_WRONG)
    # The candidate from before that repair is the one that is kept.
    _assert_left_to_review(facts)


# --- An earlier change is still there after an attempt without one ----------------


def test_an_earlier_change_is_continued_when_it_is_named(send_back, db_session_factory):
    """A later attempt ended without a change; accepting the earlier one stays refused."""

    from app.models import SessionTask

    def useless_attempt(_project):
        with db_session_factory() as db:
            task, source = db.query(Task).one(), db.query(TaskExecution).one()
            later = TaskExecution(
                session_id=source.session_id,
                task_id=task.id,
                attempt_number=2,
                status=TaskStatus.FAILED,
            )
            db.add(later)
            db.flush()
            db.add(
                TaskExecutionChangeSet(
                    project_id=task.project_id,
                    session_id=source.session_id,
                    task_id=task.id,
                    task_execution_id=later.id,
                    base_snapshot_key="later",
                    disposition="captured",
                    added_files=[],
                    modified_files=[],
                    deleted_files=[],
                )
            )
            task.status = TaskStatus.FAILED
            for link in db.query(SessionTask).filter_by(task_id=task.id):
                link.status = TaskStatus.FAILED
            db.commit()
            user = db.query(User).one()
            found = tasks_api.get_latest_task_change_set(
                task.id, db=db, current_user=user
            )
            assert found["task_execution_id"] == later.id
            assert found["earlier_candidate"] == {
                "task_execution_id": source.id,
                "changed_count": 2,
            }

            def retry(**named):
                return tasks_api.retry_task(
                    task.id,
                    tasks_api.TaskRetryRequest(
                        retry_intent="request_changes",
                        create_new_session=True,
                        **named,
                    ),
                    db=db,
                    current_user=user,
                )

            # Never chosen for the user, and nothing else can be named.
            for named in ({}, {"source_task_execution_id": source.id + 100}):
                with pytest.raises(HTTPException) as refused:
                    retry(**named)
                assert refused.value.status_code == 409
                db.rollback()
            with pytest.raises(HTTPException) as refused:
                tasks_api.request_task_workspace_changes(
                    task.id,
                    tasks_api.TaskPromotionRequest(note="n"),
                    db=db,
                    current_user=user,
                )
            assert f"Attempt {source.id} kept changes" in refused.value.detail
            db.rollback()
            tasks_api.request_task_workspace_changes(
                task.id,
                tasks_api.TaskPromotionRequest(
                    note="nobody set", task_execution_id=source.id
                ),
                db=db,
                current_user=user,
            )
            with pytest.raises(HTTPException) as refused:
                _accept(db, task.id, source.id)
            assert refused.value.status_code == 409
            db.rollback()

    facts = send_back(
        CORRECTION,
        before_retry=useless_attempt,
        retry={"source_task_execution_id": 1},
    )
    assert facts.source.id == 1 and facts.execution.id == 3
    assert facts.execution.status is TaskStatus.DONE, facts.task.error_message
    assert len(facts.prompts) == 1 and "result was reviewed" in facts.prompts[0]
    _accept(facts.db, facts.task.id, facts.execution.id)
    assert (facts.project / c4.SOURCE).read_text() == c4.FIXED_TALLY
