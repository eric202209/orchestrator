"""P51-CORE-53: the Planning request."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from app.services.agents.agent_runtime import ExecutionTopology
from app.services.orchestration.planning import change_prompt
from app.services.orchestration.planning import source_materialization as sm
from app.services.orchestration.planning.plan_checks import settle_plan_checks
from app.services.orchestration.planning.plan_correction import (
    numbered_plan,
    replace_mismatch_reasons,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.prompt_contracts import MAX_TASK_CHARS
from app.services.orchestration.validation.validator import ValidatorService

TASK = (
    "Add mean(values) to stats.py:\n\n"
    "    >>> mean([1, 2])\n    1.5\n\n"
    "An empty list raises ValueError. Add tests."
)


@pytest.fixture
def contained(monkeypatch):
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")


@pytest.fixture
def project(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "stats.py").write_text(
        "def total(values):\n    return sum(values)\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_stats.py").write_text(
        "import stats\n\n\ndef test_total():\n    assert stats.total([1]) == 1\n",
        encoding="utf-8",
    )
    return tmp_path


def _prompt(project, task: str = TASK) -> str:
    source = sm.materialize_planner_source_context(
        project, task_description=task, expected_paths=["stats.py"]
    )
    return change_prompt.build_change_prompt(
        task, project, source_materialization=source
    )


def test_the_contained_request_states_task_contract_and_source_once(contained, project):
    prompt = _prompt(project)

    assert prompt.count(TASK) == 1
    assert prompt.count("## THE PLAN") == 1
    assert prompt.count("return sum(values)") == 1
    assert "tests/test_stats.py" in prompt
    # No second set of rules for a route that is not used.
    assert "target_id" not in prompt
    assert "heredoc" not in prompt.lower()


GUIDANCE = "Project notes\n\nOperator Guidance\n  - Keep Python 3.8.\n"


def _ask(project, monkeypatch, *failures, **facts):
    """The requests one Planning call sends, and what it reports."""

    sent, events, failures = [], [], list(failures)

    async def execute(cls, runtime_service, prompt, **kwargs):
        sent.append((prompt, kwargs))
        if failures:
            raise failures.pop(0)
        return {"output": "[]"}

    monkeypatch.setattr(
        PlannerService, "_execute_task_with_planning_lock", classmethod(execute)
    )
    facts.setdefault("knowledge_context", KNOWLEDGE)
    arguments = dict(
        runtime_service=object(),
        task_description=TASK,
        project_dir=project,
        timeout_seconds=1000,
        logger=logging.getLogger("test.request_plan"),
        emit_live=lambda level, text, metadata=None: events.append((level, metadata)),
        project_context=GUIDANCE,
        **facts,
    )
    try:
        PlannerService.request_plan(**arguments)
    except Exception as exc:
        return sent, events, exc
    return sent, events, None


KNOWLEDGE = SimpleNamespace(
    retrieved_items=[
        SimpleNamespace(
            title="House style", content="Prefer tuples.", knowledge_type="task_example"
        ),
        SimpleNamespace(
            title="Plan format", content="Old rules.", knowledge_type="format_guide"
        ),
    ]
)


@pytest.mark.parametrize("route", ["contained", "local"])
def test_every_route_sends_one_request_with_its_own_execution_contract(
    monkeypatch, project, route
):
    if route == "contained":
        monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
        monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    else:
        monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)
    [(prompt, options)], _, _ = _ask(project, monkeypatch)

    assert prompt.count("## THE PLAN") == 1
    assert prompt.count("## EXECUTION CAPABILITY CONTRACT") == 1
    assert ("There is no shell" in prompt) is (route == "contained")
    assert options["timeout_seconds"] == 300
    # Operator Guidance comes first and says what it outranks.
    assert prompt.index("follow Operator Guidance") < prompt.index("Keep Python 3.8")
    assert prompt.index("Keep Python 3.8") < prompt.index("## TASK")
    assert "Prefer tuples." in prompt and "Old rules." not in prompt
    assert str(project) not in prompt


def test_a_timeout_is_followed_by_one_smaller_request(contained, project, monkeypatch):
    late = TimeoutError("timed out"), TimeoutError("timed out")
    sent, _, error = _ask(project, monkeypatch, *late)

    assert isinstance(error, TimeoutError)
    assert len(sent) == 2
    assert len(sent[1][0]) < len(sent[0][0])
    assert TASK in sent[1][0] and "Keep Python 3.8." in sent[1][0]


@pytest.mark.parametrize("error", [RuntimeError("refused"), TimeoutError("timed out")])
def test_nothing_is_asked_again_without_a_reason_to(
    contained, project, monkeypatch, error
):
    """A refusal, or a backend that did not begin to answer."""

    error.runtime_diagnostics = {
        "timed_out": True,
        "timeout_seconds": 209,
        "output_channel_used": "none",
        "stderr_contains_model_content": False,
        "stderr_contains_only_logs": True,
        "stdout_chars": 0,
    }
    sent, events, raised = _ask(project, monkeypatch, error)

    assert raised is error and len(sent) == 1
    reported = [facts["reason"] for level, facts in events if level == "ERROR"]
    timed_out = isinstance(error, TimeoutError)
    assert reported == (["planner_no_model_output"] if timed_out else [])


def test_a_cut_task_says_so(contained, project):
    prompt = _prompt(project, "x" * MAX_TASK_CHARS + "TAIL")
    assert "TAIL" not in prompt
    assert "its last 4 characters are not shown" in prompt


def test_the_example_holds_only_what_the_route_can_apply_and_run(contained, project):
    (project / "notes.py").write_text("def body():\n    return ''\n", encoding="utf-8")
    (project / "tests" / "test_notes.py").write_text("import notes\n", encoding="utf-8")
    example = numbered_plan(
        json.loads(change_prompt._EXAMPLE.split("Example:\n", 1)[1])
    )
    _, left_out = settle_plan_checks(
        example,
        project_dir=project,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )
    assert left_out["test_run_added"] == ["python -m pytest tests/test_notes.py"]
    assert left_out["not_runnable_here"] == left_out["rewritten"] == []
    assert replace_mismatch_reasons(example, project) == []
    assert ValidatorService._plan_python_result_issues(example, project) == (
        [],
        [],
        [],
    )


def test_a_large_file_shows_what_the_task_names_and_what_that_uses(contained, tmp_path):
    filler = "".join(f"def other_{i}():\n    return {i}\n\n\n" for i in range(900))
    (tmp_path / "big.py").write_text(
        "import json\n\n\n"
        + filler
        + "def helper(x):\n    return json.dumps(x)\n\n\n"
        + filler.replace("other_", "more_")
        + "def export(rows):\n    return helper(rows)\n",
        encoding="utf-8",
    )
    source = sm.materialize_planner_source_context(
        tmp_path,
        task_description="Add an indent argument to export() in big.py.",
        expected_paths=["big.py"],
    )
    text = source.file_map()["big.py"].content
    assert "def export(rows):\n    return helper(rows)" in text
    assert "def helper(x):" in text
    assert "import json" in text
    assert len(text.encode()) <= sm.MAX_SOURCE_CONTENT_TOTAL_CHARS


def test_checks_that_cannot_run_are_left_out_and_reported(contained, project):
    plan, left_out = settle_plan_checks(
        [
            {
                "ops": [
                    {"op": "append_file", "path": "stats.py", "content": "X = 1\n"}
                ],
                "commands": ["ls -la", "python -m pytest -q tests/test_stats.py"],
                "verification": None,
            }
        ],
        project_dir=project,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )
    assert "ls -la" not in json.dumps(plan)
    assert "tests/test_stats.py" in json.dumps(plan)
    assert "ls -la" in json.dumps(left_out)


OWN = "tests/test_stats.py"


@pytest.mark.parametrize("topology", list(ExecutionTopology))
@pytest.mark.parametrize(
    ("source", "path", "operation", "run"),
    [
        ("notes.py", "tests/test_new.py", "write_file", "tests/test_new.py"),
        ("notes.py", "tests.py", "append_file", "tests.py"),
        # The project's own tests of the changed source belong to it.
        ("stats.py", "tests/test_new.py", "write_file", f"tests/test_new.py {OWN}"),
        # They do not stand in for a check: validation then says what is missing.
        ("stats.py", "tests/conftest.py", "write_file", None),
        ("stats.py", OWN, "delete_file", None),
    ],
)
def test_the_run_of_the_changed_tests_is_not_asked_of_the_model(
    contained, project, topology, source, path, operation, run
):
    answer = [
        {
            "description": "Change it",
            "ops": [
                {"op": "replace_in_file", "path": source, "old": "a", "new": "b"},
                {"op": operation, "path": path, "content": "X = 1\n"},
            ],
        }
    ]
    plan, report = settle_plan_checks(
        answer, project_dir=project, execution_topology=topology
    )
    assert report["changed"] is bool(run)
    if not run:
        assert plan is answer
        return
    first, last = PlannerService.sanitize_common_plan_issues(plan)
    assert first["expected_files"] == [source, path]
    assert first["commands"] == [] and first["verification"] is None
    assert last["commands"] == [f"python -m pytest {run}"]
    # Completion reads what checked the change from `verification`.
    assert last["verification"] == last["commands"][0]
    assert ValidatorService.validate_plan_schema([first, last])["valid"]


@pytest.mark.parametrize(
    ("own", "added"),
    [
        (f"python -m pytest {OWN}::test_mean", [f"python -m pytest {OWN}"]),
        ("python -m pytest tests/test_other.py", [f"python -m pytest {OWN}"]),
        (f"python -m pytest {OWN} tests/test_other.py", None),
        ("python -m pytest -q tests", None),
        ("python -m pytest -q", None),
    ],
)
def test_a_plan_can_add_checks_but_not_narrow_them(contained, project, own, added):
    (project / "tests" / "test_other.py").write_text("", encoding="utf-8")
    answer = [
        {"ops": [{"op": "append_file", "path": OWN, "content": "X = 1\n"}]},
        {"verification": own},
    ]
    plan, report = settle_plan_checks(
        answer,
        project_dir=project,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )
    assert report.get("test_run_added") == added
    # What the model asked for itself stays.
    assert own in json.dumps(plan)


def test_a_check_that_avoids_an_unusable_test_file_is_kept(contained, project):
    """tests/test_stats.py cannot run here, so the Plan names another file."""
    answer = [
        {"ops": [{"op": "replace_in_file", "path": "stats.py", "old": "a"}]},
        {"commands": ["python -m pytest tests/test_other.py"]},
    ]
    plan, report = settle_plan_checks(
        answer,
        project_dir=project,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )
    assert plan is answer and report == {"changed": False}


@pytest.mark.parametrize("route", ["contained", "local"])
def test_the_request_asks_only_for_what_the_engine_cannot_know(
    monkeypatch, project, route
):
    if route == "contained":
        monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
        monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    else:
        monkeypatch.delenv("WORKER_BRIDGE_MODE", raising=False)
    prompt = _prompt(project)
    assert "expected_files" not in prompt
    # Where nothing adds the test run, the model is still asked for it.
    assert ("The last step runs the tests" in prompt) is (route == "local")
