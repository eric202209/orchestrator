"""Provider-free P47-ACQUISITION-09 Discovery outcome and recovery regressions.

The three first responses are the retained P47-EVAL-08 provider answers.  Every
second response is simulated: no live provider ever produced it.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.orchestration.phases import planning_grounding_integration
from app.services.orchestration.planning import read_only_discovery
from app.services.orchestration.planning.read_only_discovery import (
    DISCOVERY_ADMISSION_NOT_REQUIRED,
    DISCOVERY_ADMISSION_REQUIRED,
    DISCOVERY_ADMISSION_SKIPPED,
    DISCOVERY_ADMISSION_TERMINAL,
    DiscoveryContractError,
    DiscoveryUnproductiveError,
    parse_discovery_request,
    render_discovery_observation,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
    requests_new_implementation,
)

CLICK_TASK = (
    "A command has a boolean `--name/--no-name` option with default display "
    "enabled. Help output should show the effective flag value selected through a "
    "command default map. The ordinary default must continue to display correctly, "
    "and a mapped true value must display the positive flag. Preserve invocation "
    "behavior and existing help formatting."
)
FASTAPI_TASK = (
    "Response serialization for Pydantic models mishandles aliased fields when the "
    "response model is validated. Endpoints returning a model with an aliased "
    "required field must serialize using the alias; when response-model unset "
    "filtering is enabled, unset optional fields must be omitted. The same behavior "
    "must hold for a single model, a list of models, and a mapping of models. "
    "Preserve existing response validation and coercion behavior, public APIs, and "
    "test files."
)
SQLPARSE_TASK = (
    "When a parsed SQL name is qualified by more than two parts, such as a column "
    "written with its database, schema and table, the identifier reports one of the "
    "qualifiers as its own name. The reported name must be the last part of the "
    "qualified name, and the reported parent must remain the first part. Aliases on "
    "such names must still be reported, and unqualified names, two-part names and "
    "qualified function calls must keep their current results. Preserve the public "
    "API and existing behavior."
)
RETAINED_B = (
    '{"action":"search_text","query":"default_map|default_map.*name","paths":["click"]}'
)
RETAINED_D = (
    "I'll start by examining the existing test file for response serialization to "
    "understand the current behavior and requirements.\n\n"
    '{"action":"read_file","path":"tests/test_serialize_response.py"}'
)
RETAINED_E = (
    '{"action":"search_text","paths":["sqlparse"],'
    '"query":"class Identifier.*parent.*name"}'
)

FILES = {
    "README.md": "# Project\n",
    "src/click/core.py": "def show_default(default_map):\n    return default_map\n",
    "fastapi/__init__.py": "",
    "fastapi/routing.py": "def serialize_response(value):\n    return value\n",
    "sqlparse/sql.py": "class Identifier:\n    def get_real_name(self):\n        pass\n",
    "tests/test_serialize_response.py": (
        "from fastapi.routing import serialize_response\n\n\n"
        "def test_alias():\n    assert serialize_response(1) == 1\n"
    ),
}
FIX = "Fix the implementation behavior."


def _search(query: str, *paths: str) -> str:
    return json.dumps({"action": "search_text", "query": query, "paths": list(paths)})


def _read(path: str) -> str:
    return json.dumps({"action": "read_file", "path": path})


NO_MATCH = _search("zzz_absent", "src")
STOP = '{"action":"stop"}'


@pytest.fixture
def root(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    for relative, content in FILES.items():
        path = project / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return project


def _run(root: Path, task: str, *outputs):
    """Enter through the Planning-entry owner; only provider text is scripted."""

    prompts: list[str] = []
    events: list[dict] = []

    class Planner:
        @staticmethod
        async def _execute_task_with_planning_lock(_runtime, prompt, **_kwargs):
            prompts.append(prompt)
            # A request beyond the script is an IndexError, never a silent pass.
            output = outputs[len(prompts) - 1]
            if isinstance(output, Exception):
                raise output
            return {"status": "completed", "output": output}

    ctx = SimpleNamespace(
        prompt=task,
        planner_contract=None,
        orchestration_state=SimpleNamespace(
            project_dir=str(root), project_context="", status=None, abort_reason=None
        ),
        runtime_service=SimpleNamespace(),
        read_only_discovery_completed=False,
        read_only_discovery_turns_used=0,
        read_only_observation=None,
        read_only_observations=(),
        emit_live=lambda *a, **k: None,
        logger=MagicMock(),
        db=None,
        session_id=None,
        task_id=None,
        task_execution_id=None,
        restore_workspace_snapshot_if_needed=None,
    )
    failure = planning_grounding_integration.prepare_planning_source_context(
        ctx=ctx,
        planning_timeout_seconds=30,
        extract_structured_text=lambda value: str(value),
        planner_service=Planner,
        emit_phase_event=lambda *a, **k: events.append(k.get("details") or {}),
        materialize=materialize_planner_source_context,
        finalize_failure=lambda **k: None,
    )
    materialization = getattr(ctx, "planner_source_materialization", None)
    return SimpleNamespace(
        ctx=ctx,
        failure=failure,
        prompts=prompts,
        events=events,
        decisions=[
            (event["discovery_admission"], event["reason"])
            for event in events
            if event.get("stage") == "read_only_discovery_recovery_admission"
        ],
        files=materialization.file_map() if materialization else {},
    )


def _failure_text(run) -> str:
    return json.dumps([run.failure, run.events], default=str)


@pytest.mark.parametrize(
    "task, first, second, reason, fact, source",
    [
        (
            CLICK_TASK,
            RETAINED_B,
            _search("default_map", "src/click"),
            "discovery_path_missing",
            "src/click",
            "src/click/core.py",
        ),
        (
            SQLPARSE_TASK,
            RETAINED_E,
            _search("get_real_name", "sqlparse"),
            "no_matches",
            "returned no matches",
            "sqlparse/sql.py",
        ),
    ],
    ids=["B-missing-scope", "E-zero-matches"],
)
def test_retained_first_response_gets_one_truthful_recovery(
    root, task, first, second, reason, fact, source
):
    run = _run(root, task, first, second)

    assert run.failure is None
    assert len(run.prompts) == 2
    assert run.decisions[0] == (DISCOVERY_ADMISSION_REQUIRED, reason)
    assert run.decisions[1][0] == DISCOVERY_ADMISSION_SKIPPED
    recovery = run.prompts[1].split("RECOVERY ACTION 2 OF 2", 1)[1]
    assert fact in recovery
    assert "first valid Discovery observation" not in recovery
    assert str(root) not in recovery
    assert run.files[source].content
    # What Planning is shown keeps the first outcome beside the second.
    rendered = render_discovery_observation(run.ctx.read_only_observation)
    assert "## DISCOVERY ACTION 1" in rendered and f"reason: {reason}" in rendered


# P51-HARNESS-37: RETAINED_D runs no action, so it no longer spends action 1;
# see the representation-retry tests below.
@pytest.mark.parametrize("first", [RETAINED_B, RETAINED_E])
@pytest.mark.parametrize(
    "second, reason",
    [
        (RETAINED_B, "discovery_path_missing"),
        ("no json here", "discovery_output_not_json"),
        (NO_MATCH, "no_matches"),
        (STOP, "discovery_stopped_without_source"),
        ('{"action":"search_text"}', "discovery_search_shape_invalid"),
        (_read("../secret.py"), "discovery_path_unsafe"),
    ],
)
def test_unsuccessful_second_action_ends_discovery_with_both_reasons(
    root, first, second, reason
):
    # A representation-only second answer gets the stage's one re-ask; a
    # repeated one still ends Discovery (P51-HARNESS-37).
    representation_only = reason == "discovery_output_not_json"
    run = _run(root, FIX, first, second, second)

    assert run.failure is not None
    assert len(run.prompts) == (3 if representation_only else 2)
    assert run.files == {}  # Planning received no source context.
    assert [status for status, _ in run.decisions] == [
        DISCOVERY_ADMISSION_REQUIRED,
        DISCOVERY_ADMISSION_TERMINAL,
    ]
    assert reason in run.decisions[1][1]
    assert f"first_action={run.decisions[0][1]}" in _failure_text(run)


def test_representation_only_answer_does_not_spend_an_action(root):
    """P51-HARNESS-37: prose around one valid action ran nothing; ask once more."""

    run = _run(root, FASTAPI_TASK, RETAINED_D, _read("fastapi/routing.py"))

    assert run.failure is None
    assert len(run.prompts) == 2
    assert run.ctx.read_only_discovery_turns_used == 1
    retry = run.prompts[1].split("RECOVERY ACTION 1 OF 2", 1)[1]
    assert "no action ran and this action is still available" in retry
    assert "final bounded Discovery opportunity" not in retry
    assert run.decisions == [
        (DISCOVERY_ADMISSION_SKIPPED, "explicit_source_observation_visible")
    ]
    assert run.files["fastapi/routing.py"].content
    assert len(run.ctx.read_only_observations) == 1


def test_second_representation_failure_spends_the_action_and_stays_bounded(root):
    run = _run(root, FIX, RETAINED_D, "no json here", "no json here")

    assert run.failure is not None
    assert len(run.prompts) == 3  # MAX_DISCOVERY_ACTIONS plus the one re-ask
    assert [status for status, _ in run.decisions] == [
        DISCOVERY_ADMISSION_REQUIRED,
        DISCOVERY_ADMISSION_TERMINAL,
    ]
    assert run.decisions[0][1] == "discovery_output_not_json"
    assert "RECOVERY ACTION 2 OF 2" in run.prompts[2]


@pytest.mark.parametrize(
    "output",
    [
        _read("../secret.py"),
        _read("/etc/passwd"),
        _search("x", "link"),
        _search("x", "missing", "link"),  # a refusal outranks a missing path
        '{"action":"write_file","path":"src/click/core.py"}',
        'Sure: {"action":"write_file","path":"src/click/core.py"}',
        'Sure: {"action":"read_file","path":"../secret.py"}',
        'Sure: {"action":"read_file","path":"README.md","mode":"w"}',
        f"First {_read('README.md')} then {_read('src/click/core.py')}",
        'Sure: {"action":"read_file","path":',
        f"[{_read('README.md')}]",
        "",
    ],
)
def test_unsafe_unauthorized_or_ambiguous_first_action_is_terminal(
    root, tmp_path, output
):
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)

    run = _run(root, FIX, output)

    assert run.failure is not None
    assert len(run.prompts) == 1
    assert [status for status, _ in run.decisions] == [DISCOVERY_ADMISSION_TERMINAL]


def test_representation_failure_is_never_extracted_into_an_action():
    with pytest.raises(DiscoveryUnproductiveError):
        parse_discovery_request(RETAINED_D)
    with pytest.raises(DiscoveryContractError) as caught:
        parse_discovery_request(RETAINED_D + '\n{"action":"stop"}')
    assert not isinstance(caught.value, DiscoveryUnproductiveError)


def test_provider_failure_is_not_retried(root):
    run = _run(root, FIX, TimeoutError("provider timeout"))

    assert run.failure is not None
    assert len(run.prompts) == 1
    assert run.decisions[0][0] == DISCOVERY_ADMISSION_TERMINAL
    assert "discovery_provider_failed" in run.decisions[0][1]


@pytest.mark.parametrize(
    "first, reason",
    [
        (_read("src/click/core.py"), "explicit_source_observation_visible"),
        (
            _search("serialize_response", "tests"),
            "deterministic_implementation_reused",
        ),
    ],
)
def test_sufficient_first_action_uses_one_request(root, first, reason):
    run = _run(root, FIX, first)

    assert run.failure is None
    assert len(run.prompts) == 1
    assert run.decisions == [(DISCOVERY_ADMISSION_SKIPPED, reason)]


def test_empty_search_does_not_displace_the_file_read_afterwards(root):
    """Import expansion belongs to a search with hits, not to an empty one."""

    for name in ("a", "b", "c"):
        (root / "sqlparse" / f"{name}.py").write_text("X = 1\n" * 900)
    (root / "sqlparse/__init__.py").write_text("")
    (root / "sqlparse/sql.py").write_text(
        "from sqlparse import a, b, c\n" + "VALUE = 1\n" * 900
    )

    run = _run(root, SQLPARSE_TASK, RETAINED_E, _read("sqlparse/sql.py"))

    assert run.failure is None
    assert run.ctx.read_only_observation.truncated
    # P50-CORE-10: the file the project's tests import may follow as support.
    assert list(run.files) == ["sqlparse/sql.py", "fastapi/routing.py"]
    assert run.files["sqlparse/sql.py"].content
    assert not run.files["fastapi/routing.py"].expected
    assert not run.files["fastapi/routing.py"].creation_authorized


def test_stop_without_source_does_not_start_source_dependent_planning(root):
    run = _run(root, FIX, STOP)

    assert run.failure is not None
    assert run.decisions == [
        (DISCOVERY_ADMISSION_TERMINAL, "discovery_stopped_without_source")
    ]


def test_unexecuted_query_gives_no_source_hint(root):
    run = _run(root, FIX, _search("serialize_response", "gone"), STOP)

    assert run.ctx.read_only_observation.query_history == ()
    assert run.failure is not None


def _decide(root: Path, task: str, observation) -> tuple[str, str]:
    decision = read_only_discovery.assess_discovery_recovery_admission(
        prompt=task,
        observation=observation,
        materialization=materialize_planner_source_context(
            root, task_description=task, supporting_paths=()
        ),
    )
    return decision.status, decision.reason


def _outcome(**kwargs):
    return read_only_discovery.DiscoveryObservation(**kwargs)


EMPTY = _outcome(action="search_text", status="completed", reason="no_matches")
MISSING = _outcome(
    action="read_file",
    status="failed",
    reason="discovery_path_missing",
    missing_paths=("tiny_calc.py",),
)


@pytest.mark.parametrize("observation", [EMPTY, MISSING], ids=["empty", "missing"])
def test_new_file_creation_is_not_forced_into_recovery(root, observation):
    task = "Create tiny_calc.py with an add function and a focused test."

    assert _decide(root, task, observation)[0] in {
        DISCOVERY_ADMISSION_SKIPPED,
        DISCOVERY_ADMISSION_NOT_REQUIRED,
    }


def test_unnamed_addition_recovers_once_then_may_be_new(root):
    task = "Add a currency conversion helper."

    run = _run(root, task, NO_MATCH, NO_MATCH.replace("zzz", "yyy"))

    assert run.failure is None
    assert [status for status, _ in run.decisions] == [
        DISCOVERY_ADMISSION_REQUIRED,
        DISCOVERY_ADMISSION_NOT_REQUIRED,
    ]


def test_workspace_without_source_keeps_its_zero_source_route(tmp_path):
    (tmp_path / "notes.txt").write_text("hello\n", encoding="utf-8")

    run = _run(tmp_path, FIX, _search("absent", "notes.txt"))

    assert run.failure is None
    assert run.decisions == [
        (DISCOVERY_ADMISSION_NOT_REQUIRED, "workspace_has_no_recognized_source")
    ]


def test_visible_document_is_not_implementation_evidence(root):
    assert _decide(root, "Fix the wrong totals. See README.md.", EMPTY) == (
        DISCOVERY_ADMISSION_REQUIRED,
        "no_matches",
    )


@pytest.mark.parametrize(
    "task, expected",
    [
        ("Implement a slugify helper.", True),
        ("Add a timeout option.", True),
        ("Fix the parser and add a helper.", False),
        ("Add a regression test.", False),
        (CLICK_TASK, False),
        (FASTAPI_TASK, False),
        (SQLPARSE_TASK, False),
    ],
)
def test_new_implementation_reading_excludes_repairs_and_tests(task, expected):
    assert requests_new_implementation(task) is expected


def test_separate_lifecycles_share_no_counter_or_observation(root):
    first = _run(root, FIX, RETAINED_E, _read("sqlparse/sql.py"))
    second = _run(root, FIX, _read("src/click/core.py"))

    assert first.ctx.read_only_discovery_turns_used == 2
    assert second.ctx.read_only_discovery_turns_used == 1
    assert len(second.ctx.read_only_observations) == 1


def test_capture_keeps_each_action_and_its_bounded_facts(root, monkeypatch, tmp_path):
    path = tmp_path / "capture.json"
    monkeypatch.setattr(
        read_only_discovery, "_default_discovery_capture_path", lambda _ctx: path
    )

    _run(root, FIX, RETAINED_B, NO_MATCH)

    actions = json.loads(path.read_text(encoding="utf-8"))["actions"]
    assert len(actions) == 2
    assert actions[0]["action"]["reason"] == "discovery_path_missing"
    assert actions[0]["action"]["result_count"] is None
    assert actions[1]["action"]["reason"] == "no_matches"
    assert actions[1]["action"]["result_count"] == 0
    assert actions[1]["action"]["truncated"] is False


def test_missing_file_is_not_rendered_as_an_empty_file():
    rendered = render_discovery_observation(MISSING)

    assert "reason: discovery_path_missing" in rendered
    assert "(empty)" not in rendered
