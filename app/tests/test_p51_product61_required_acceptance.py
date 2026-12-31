"""A test file the Task requires is run while the change can still be corrected.

The whole attempts run the production Worker and Planning with real pytest
behind the strict Launcher; only the answers of the model are scripted.
"""

from __future__ import annotations

import json

import pytest

from app.models import TaskStatus
from app.services.agents.agent_runtime import ExecutionTopology
from app.services.orchestration.phases import planning_flow
from app.services.orchestration.planning.plan_checks import settle_plan_checks
from app.tasks import worker
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4
from app.tests.test_phase7f_debug_feedback import _FakeDebugRepairRuntime

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

ACCEPTANCE = "tests/test_acceptance.py"
COMMAND = f"python -m pytest {ACCEPTANCE}"
ACCEPTANCE_TEST = (
    "from pkg.tally import transfer\n\n\n"
    "def test_a_ballot_goes_to_one_candidate():\n"
    '    piles = {"B": [], "D": []}\n'
    '    transfer(piles, ["A", "C", "B", "D"], "A")\n'
    '    assert piles == {"B": [["A", "C", "B", "D"]], "D": []}\n'
)
TASK = (
    "Change pkg/tally.py so that transfer() passes a ballot to the next candidate "
    "that still has a pile.\n\n"
    "Example: with piles for B and D, the ballot A, C, B, D goes to B only.\n\n"
    "Add a regression test to tests/test_tally.py.\n"
)
REQUIRED = f"{TASK}\nIndependent acceptance contract (required):\n- `{COMMAND}`\n"
# Every later candidate gets the ballot. The attempt's own test does not see it.
TOO_MANY = c4.FIXED_TALLY.replace("            return\n", "")
PLAN = [
    {
        "description": "R1: pass the ballot on",
        "ops": [
            {
                "op": "replace_in_file",
                "path": c4.SOURCE,
                "old": c4.BASE_TALLY.split("\n", 2)[2],
                "new": TOO_MANY.split("\n", 2)[2],
            }
        ],
    },
    {
        "description": "R3: test it",
        "ops": [{"op": "append_file", "path": c4.TEST, "content": c4.ADDED_TEST}],
    },
]
LINE = "            piles[name].append(ballot)\n"
CORRECTED = c4._repair(c4._replace(LINE, f"{LINE}            return\n", c4.SOURCE))


class _Model(_FakeDebugRepairRuntime):
    def get_backend_metadata(self):
        return {"backend": "openai_chat_completions", "model_family": "scripted"}

    async def get_session_context(self):
        return {}

    async def execute_task(self, prompt, *args, **kwargs):
        if "## THE PLAN" not in prompt and "You changed" not in prompt:
            # What to read is not under test.
            read = json.dumps({"action": "read_file", "path": c4.SOURCE})
            return {"status": "completed", "output": read}
        return await self.invoke_prompt(prompt)


@pytest.fixture
def planned(attempt, monkeypatch):
    """One attempt from the Task text to its end, with Planning."""

    plan_for_real, submit = worker._execute_planning_phase, c4._submit_git_backed

    def run(*answers, description=REQUIRED, files=None, plan=PLAN):
        def submit_task(db_factory, _plan):
            monkeypatch.setattr(worker, "_execute_planning_phase", plan_for_real)
            return submit(
                db_factory,
                None,
                description=description,
                files={ACCEPTANCE: ACCEPTANCE_TEST} if files is None else files,
            )

        model = _Model([{"output": json.dumps(plan)}, *answers])
        monkeypatch.setattr(c4, "_FakeDebugRepairRuntime", lambda *a, **k: model)
        monkeypatch.setattr(worker, "create_agent_runtime", lambda *a, **k: model)
        monkeypatch.setattr(c4, "_submit_git_backed", submit_task)
        # Knowledge retrieval would contact Qdrant.
        monkeypatch.setattr(planning_flow, "_retrieve_knowledge", lambda *a, **k: None)
        return attempt()

    return run


def _steps_of(facts) -> list[list[str]]:
    """The test files of each run after Planning, without repeated ones."""

    runs = [
        [argument for argument in run.args if argument.startswith("tests/")]
        for run in facts.pytest_runs
        if "--collect-only" not in run.args
    ]
    return [run for place, run in enumerate(runs) if run not in runs[:place]]


def test_a_failed_required_test_is_corrected_in_the_same_attempt(planned):
    facts = planned(CORRECTED)

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert facts.executions == 1 and len(facts.prompts) == 2
    repair = facts.prompts[1]
    assert TASK.strip() in repair
    assert "test_a_ballot_goes_to_one_candidate" in repair
    assert "E       AssertionError" in repair
    # It is shown, but only the change may be corrected.
    allowed = repair.split("## WHAT YOU MAY CHANGE", 1)[1].split("## ANSWER")[0]
    assert c4.SOURCE in allowed and ACCEPTANCE not in allowed
    assert facts.pytest_runs[-1].files[c4.SOURCE] == c4.FIXED_TALLY
    assert facts.pytest_runs[-1].files[ACCEPTANCE] == ACCEPTANCE_TEST
    # Both kinds of test are one check, so one repair sees every failure.
    assert _steps_of(facts)[0] == [c4.TEST, ACCEPTANCE]
    behavior = facts.review["task_behavior_verification"]
    assert behavior["status"] == "explicit_acceptance_passed"


def test_a_required_test_that_still_fails_is_not_delivered(planned):
    useless = c4._replace(LINE, LINE.replace("ballot)", "list(ballot))"), c4.SOURCE)
    facts = planned(c4._repair(useless))

    assert facts.status is TaskStatus.FAILED
    assert len(facts.prompts) == 2
    assert facts.review.get("outcome") != "hold_for_review"


def test_the_model_cannot_correct_the_required_test_instead(planned):
    weaker = c4._replace('"D": []}\n', '"D": piles["D"]}\n', ACCEPTANCE)
    facts = planned(c4._repair(weaker))

    assert facts.status is TaskStatus.FAILED
    assert all(run.files[ACCEPTANCE] == ACCEPTANCE_TEST for run in facts.pytest_runs)


def test_without_the_section_nothing_is_added(planned):
    facts = planned(description=TASK)

    assert facts.status is TaskStatus.DONE, facts.error
    assert len(facts.prompts) == 1
    assert _steps_of(facts) == [[c4.TEST]]
    behavior = facts.review["task_behavior_verification"]
    assert behavior["status"] == "model_declared_regression_test_passed"


BEST = {
    "description": "R1: add best()",
    "ops": [
        {
            "op": "append_file",
            "path": c4.SOURCE,
            "content": "\n\ndef best(values):\n    return max(values)\n",
        }
    ],
}


@pytest.mark.parametrize("named_by_the_model", [False, True])
def test_a_required_test_of_a_new_function_need_not_load_before(
    planned, named_by_the_model
):
    """The package re-exports the function; the Plan does not change that file."""

    step = {"description": "R2: check it", "verification": COMMAND}
    facts = planned(
        description=(
            "Change pkg/tally.py: add best(values), which returns the largest "
            "value.\n\nIndependent acceptance contract (required):\n"
            f"- `{COMMAND}`\n"
        ),
        files={
            "pkg/__init__.py": "from .tally import *\n",
            ACCEPTANCE: "from pkg import best\n\n\n"
            "def test_best():\n    assert best([1, 3, 2]) == 3\n",
        },
        plan=[BEST, *([step] if named_by_the_model else [])],
    )

    assert facts.status is TaskStatus.DONE, facts.error
    assert len(facts.prompts) == 1
    behavior = facts.review["task_behavior_verification"]
    assert behavior["status"] == "explicit_acceptance_passed"


def test_a_wrong_own_test_stays_visible_beside_the_required_one(planned):
    right, own = json.loads(json.dumps(PLAN))
    right["ops"][0]["new"] = c4.FIXED_TALLY.split("\n", 2)[2]
    own["ops"][0]["content"] += (
        "\n\ndef test_wrong():\n"
        '    assert transfer({"B": []}, ["A", "B"], "A") == "nothing"\n'
    )
    facts = planned({"output": "no correction"}, plan=[right, own])

    assert facts.status is TaskStatus.DONE, facts.error
    assert facts.review["verification_insufficient"] is True
    assert facts.review["publication_eligible"] is False
    behavior = facts.review["task_behavior_verification"]
    assert behavior["own_failing_tests"] == [f"{c4.TEST}::test_wrong"]


ELECTED = "\n\ndef elected(piles):\n    return sorted(piles)\n"
OLD_FAILURE = "\n\ndef test_known_gap():\n    assert 1 == 2\n"
ELECTED_TEST = "\n\ndef test_elected():\n    assert elected(None) == []\n"


def test_a_required_test_the_change_does_not_reach_is_corrected(planned):
    """It fails as before because the change is in the wrong place."""

    facts = planned(
        c4._repair(c4._replace(c4.BASE_TALLY, c4.FIXED_TALLY, c4.SOURCE)),
        files={
            c4.SOURCE: c4.BASE_TALLY + ELECTED,
            c4.TEST: c4.BASE_TEST.replace("transfer\n", "elected, transfer\n", 1)
            + OLD_FAILURE,
            ACCEPTANCE: ACCEPTANCE_TEST,
        },
        plan=[
            {
                "description": "R1: accept no piles",
                "ops": [c4._replace("sorted(piles)", "sorted(piles or [])", c4.SOURCE)],
            },
            {
                "description": "R3: test it",
                "ops": [
                    {"op": "append_file", "path": c4.TEST, "content": ELECTED_TEST}
                ],
            },
        ],
    )

    assert len(facts.prompts) == 2
    assert "test_a_ballot_goes_to_one_candidate" in facts.prompts[1]
    # An older failure that the Task does not mention is still set aside.
    assert "E       assert 1 == 2" not in facts.prompts[1]
    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    # The part that was right is kept.
    assert facts.pytest_runs[-1].files[c4.SOURCE] == (
        c4.FIXED_TALLY + ELECTED.replace("sorted(piles)", "sorted(piles or [])")
    )
    behavior = facts.review["task_behavior_verification"]
    assert behavior["status"] == "explicit_acceptance_passed"


def test_a_missing_required_test_stops_the_task_before_any_request(
    planned, monkeypatch
):
    # The lookup of known failures would contact Qdrant.
    monkeypatch.setattr(
        "app.services.orchestration.phases.failure_flow._apply_knowledge_halt",
        lambda **_kwargs: False,
    )
    facts = planned(files={})

    assert facts.status is TaskStatus.FAILED
    assert facts.prompts == [] and facts.pytest_runs == []
    assert facts.executions == 1
    assert f"does not have: {ACCEPTANCE}." in facts.error


# --- What is added to a Plan --------------------------------------------------


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / c4.SOURCE).write_text(c4.BASE_TALLY)
    (tmp_path / c4.TEST).write_text(c4.BASE_TEST)
    (tmp_path / ACCEPTANCE).write_text(ACCEPTANCE_TEST)
    return tmp_path


def _added(project, task_text: str, *own: str, plan=PLAN) -> list[str]:
    steps = [*plan, *({"commands": [], "verification": command} for command in own)]
    _settled, report = settle_plan_checks(
        steps,
        project_dir=project,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
        task_text=task_text,
    )
    return report.get("test_run_added") or []


NODE = f"{ACCEPTANCE}::test_a_ballot_goes_to_one_candidate"


@pytest.mark.parametrize(
    ("own", "command", "added"),
    [
        ([], COMMAND, [f"python -m pytest {c4.TEST} {ACCEPTANCE}"]),
        # Only the test the user named, not the rest of its file.
        ([], f"pytest -q {NODE}", [f"python -m pytest {c4.TEST} {NODE}"]),
        # The Plan already runs it.
        ([f"python -m pytest {c4.TEST} {ACCEPTANCE}"], COMMAND, []),
        (["python -m pytest tests"], COMMAND, []),
        ([f"python -m pytest {c4.TEST} {ACCEPTANCE}"], f"pytest {NODE}", []),
        # One of several tests of the file is not the file.
        (
            [f"python -m pytest {c4.TEST} {NODE}"],
            COMMAND,
            [f"python -m pytest {ACCEPTANCE}"],
        ),
        # Completion reports these; the tests of the change still run.
        ([], "pytest tests/test_missing.py", [f"python -m pytest {c4.TEST}"]),
        ([], "pytest ../test_outside.py", [f"python -m pytest {c4.TEST}"]),
    ],
)
def test_a_plan_runs_what_the_task_requires_once(project, own, command, added):
    text = f"{TASK}\nIndependent acceptance contract (required):\n- `{command}`\n"
    assert _added(project, text, *own) == added


def test_an_ordinary_mention_requires_nothing(project):
    for text in (f"{TASK}\nAcceptance criteria:\n- `{COMMAND}`\n", TASK + COMMAND):
        assert _added(project, text) == [f"python -m pytest {c4.TEST}"]


def test_a_plan_without_a_test_is_checked_by_the_existing_and_required_ones(project):
    assert _added(project, REQUIRED, plan=PLAN[:1]) == [
        f"python -m pytest {c4.TEST} {ACCEPTANCE}"
    ]
    assert _added(project, TASK, plan=PLAN[:1]) == [f"python -m pytest {c4.TEST}"]
