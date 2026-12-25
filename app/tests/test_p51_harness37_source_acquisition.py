"""Provider-free P51-HARNESS-37 source acquisition and policy regressions.

The Discovery answers are scripted. The workspace is synthetic: one module
whose edit site lies beyond the 4 KiB ``read_file`` prefix, the shape that
ended P51-MODEL-36-R1 without the needed function.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.agents.providers import openai_chat_adapter
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.runtime_configuration import (
    BackendRole,
    RoleRuntimeConfiguration,
)
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.read_only_discovery import (
    DISCOVERY_ADMISSION_NOT_REQUIRED,
    DISCOVERY_ADMISSION_REQUIRED,
    DISCOVERY_ADMISSION_SKIPPED,
    MAX_FILE_BYTES,
    DiscoveryContractError,
    prepare_discovery_context,
)
from app.services.orchestration.planning import source_materialization as sm
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
    requests_unnamed_implementation_change,
)
from app.services.orchestration.validation.rules import core_execution_capability

pytestmark = pytest.mark.usefixtures("small_source_budget")

# Requirement-shaped, like R1: its only directive verb is "Run".
TASK = (
    "convert('4.1m') returns 245, but the exact value is 246. Values whose exact "
    "result is a whole number must return that integer. Keep the existing "
    "behaviour otherwise. Run the project tests."
)
TARGET_BODY = (
    "def convert(sval):\n"
    "    total = 0.0\n"
    "    for unit, amount in parse_units(sval):\n"
    "        total += float(amount) * MULTIPLIERS[unit]\n"
    "    return int(total)\n"
)


def _module() -> str:
    header = "".join(f"# licence line {n:03d} " + "." * 40 + "\n" for n in range(70))
    helpers = "".join(
        f"def helper_{n}(value):\n"
        f'    """{"Documented helper behaviour. " * 6}"""\n'
        f"    return value + {n}\n\n\n"
        for n in range(8)
    )
    return (
        header
        + "MULTIPLIERS = {'m': 60, 'h': 3600}\n\n\n"
        + helpers
        + "def parse_units(sval):\n    return []\n\n\n"
        + TARGET_BODY
    )


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "pkg" / "convert.py").write_text(_module(), encoding="utf-8")
    (tmp_path / "pkg" / "tests").mkdir()
    (tmp_path / "pkg" / "tests" / "testconvert.py").write_text(
        "from pkg.convert import convert\n", encoding="utf-8"
    )
    return tmp_path


def _read(path: str) -> str:
    return json.dumps({"action": "read_file", "path": path})


def _run(root: Path, *outputs: str, task: str = TASK):
    prompts: list[str] = []
    events: list[dict] = []

    class Planner:
        @staticmethod
        async def _execute_task_with_planning_lock(_runtime, prompt, **_kwargs):
            prompts.append(prompt)
            return {"status": "completed", "output": outputs[len(prompts) - 1]}

    ctx = SimpleNamespace(
        read_only_discovery_completed=False,
        read_only_discovery_turns_used=0,
        read_only_observations=(),
        runtime_service=object(),
        prompt=task,
        planner_contract=None,
        orchestration_state=SimpleNamespace(project_dir=root, project_context=""),
        emit_live=lambda *a, **k: None,
        session_id=1,
        task_id=2,
        task_execution_id=3,
    )
    prepare_discovery_context(
        ctx=ctx,
        planning_timeout_seconds=1,
        extract_structured_text=lambda value: str(value),
        planner_service=Planner,
        emit_phase_event=lambda *a, **k: events.append(k.get("details") or {}),
        materialize=materialize_planner_source_context,
    )
    decisions = [
        (event["discovery_admission"], event["reason"])
        for event in events
        if event.get("stage") == "read_only_discovery_recovery_admission"
    ]
    return ctx, prompts, decisions


def test_fixture_reproduces_the_r1_shape(project: Path):
    size = (project / "pkg" / "convert.py").stat().st_size
    offset = _module().index("def convert")

    assert MAX_FILE_BYTES < offset and sm.MAX_SOURCE_CONTENT_TOTAL_CHARS < size
    assert not requests_unnamed_implementation_change(TASK)


def test_unseen_region_is_acquired_after_a_prose_wrapped_read(project: Path):
    """The action named inside prose runs; nothing is asked for twice."""

    ctx, prompts, decisions = _run(
        project,
        "Locating the parser first. " + _read("pkg/convert.py"),
        json.dumps(
            {
                "action": "search_text",
                "query": "def convert",
                "paths": ["pkg/convert.py"],
            }
        ),
    )

    assert len(prompts) == 2
    assert ctx.read_only_discovery_turns_used == 2
    assert decisions[0] == (
        DISCOVERY_ADMISSION_REQUIRED,
        "partial_source_shown",
    )
    recovery = prompts[1].split("RECOVERY ACTION 2 OF 2", 1)[1]
    assert "read only the beginning of the file" in recovery
    assert "convert (function)" in recovery  # the outline names the region

    record = ctx.planner_source_materialization.file_map()["pkg/convert.py"]
    assert TARGET_BODY in (record.content or "")
    assert record.truncated  # the whole file is still not shown
    assert (
        ctx.planner_source_materialization.materialized_source_bytes
        <= sm.MAX_SOURCE_CONTENT_TOTAL_CHARS
    )
    assert not record.expected and not record.creation_authorized


def test_repeated_prefix_read_reaches_planning_without_a_new_terminal(project: Path):
    """No action left: Planning starts as before, with the prefix marked partial."""

    ctx, prompts, decisions = _run(
        project, _read("pkg/convert.py"), _read("pkg/convert.py")
    )

    assert len(prompts) == 2
    assert decisions[0][0] == DISCOVERY_ADMISSION_REQUIRED
    assert decisions[-1][0] != DISCOVERY_ADMISSION_REQUIRED
    record = ctx.planner_source_materialization.file_map()["pkg/convert.py"]
    assert record.truncated and "def convert" not in (record.content or "")


def test_an_unreadable_second_answer_keeps_the_source_already_shown(project: Path):
    ctx, prompts, decisions = _run(
        project, _read("pkg/convert.py"), "_expire|_evict|_expire|_evict|"
    )

    assert len(prompts) == 2
    assert decisions[-1][0] == DISCOVERY_ADMISSION_SKIPPED
    assert ctx.planner_source_materialization.file_map()["pkg/convert.py"].content


def test_an_unsafe_second_request_still_ends_discovery(project: Path):
    with pytest.raises(DiscoveryContractError, match="discovery_path_unsafe"):
        _run(project, _read("pkg/convert.py"), _read("../secret.py"))


# --- P51-HARNESS-42: Task wording does not end acquisition -----------------

INFORMATIONAL = "Explain how amounts are rounded and report the findings."
NO_HIT = json.dumps({"action": "search_text", "query": "zzz", "paths": ["pkg"]})
FIND_TARGET = json.dumps(
    {"action": "search_text", "query": "def convert", "paths": ["pkg/convert.py"]}
)
STOP = json.dumps({"action": "stop"})


def test_misread_coding_task_keeps_its_second_action(project: Path):
    assert not requests_unnamed_implementation_change(TASK)

    ctx, prompts, decisions = _run(project, NO_HIT, FIND_TARGET)

    assert len(prompts) == 2
    assert decisions == [
        (DISCOVERY_ADMISSION_REQUIRED, "no_matches"),
        (DISCOVERY_ADMISSION_SKIPPED, "partial_source_after_action_bound"),
    ]
    record = ctx.planner_source_materialization.file_map()["pkg/convert.py"]
    assert TARGET_BODY in record.content
    # A further read-only action grants no edit or creation authority.
    assert not record.expected and not record.creation_authorized


@pytest.mark.parametrize("second", [STOP, "that is enough", NO_HIT])
def test_model_decides_whether_a_search_hit_is_enough(project: Path, second):
    """A hit is shown as a fact; no second answer can lose the source it found."""

    ctx, prompts, decisions = _run(project, FIND_TARGET, second)

    assert len(prompts) == 2
    assert decisions == [
        (DISCOVERY_ADMISSION_REQUIRED, "partial_source_shown"),
        (DISCOVERY_ADMISSION_SKIPPED, "partial_source_after_action_bound"),
    ]
    recovery = prompts[1].split("RECOVERY ACTION 2 OF 2", 1)[1]
    assert "pkg/convert.py:" in recovery
    assert "does not prove" in recovery
    record = ctx.planner_source_materialization.file_map()["pkg/convert.py"]
    assert TARGET_BODY in record.content
    assert not record.expected and not record.creation_authorized


def test_unsafe_second_action_stays_terminal_after_a_search_hit(project: Path):
    with pytest.raises(DiscoveryContractError, match="discovery_path_unsafe"):
        _run(project, FIND_TARGET, _read("../secret.py"))


@pytest.mark.parametrize("outputs", [(NO_HIT, NO_HIT), (NO_HIT, "no json"), (STOP,)])
def test_informational_task_still_reaches_planning_without_source(
    project: Path, outputs
):
    ctx, prompts, decisions = _run(project, *outputs, task=INFORMATIONAL)

    assert len(prompts) == len(outputs)
    assert decisions[-1] == (
        DISCOVERY_ADMISSION_NOT_REQUIRED,
        "task_does_not_request_implementation_change",
    )
    assert not any(
        item.expected or item.creation_authorized
        for item in ctx.planner_source_materialization.files
    )


def test_answers_that_never_ran_an_action_still_fail_closed(project: Path):
    with pytest.raises(DiscoveryContractError):
        _run(project, "no json", "no json", "no json", task=INFORMATIONAL)


# --- D1: invocation-role output bound --------------------------------------


def _runtime(role: BackendRole) -> OpenAIChatCompletionsRuntime:
    return OpenAIChatCompletionsRuntime(
        None,
        session_id=1,
        task_id=2,
        runtime_configuration=RoleRuntimeConfiguration(
            role=role,
            backend_name="openai_chat_completions",
            model_family="local-model",
            adaptation_profile="ollama_default",
            provider_endpoint="http://gateway.test/v1",
        ),
    )


@pytest.mark.parametrize(
    "role, policy, expected",
    [
        (BackendRole.EXECUTION, BackendRole.PLANNING.value, 4096),
        (BackendRole.EXECUTION, None, 2048),
        (BackendRole.PLANNING, None, 4096),
        (BackendRole.REPAIR, None, 2048),
    ],
)
def test_shared_runtime_applies_the_invoking_role_bound(
    monkeypatch, role, policy, expected
):
    monkeypatch.setattr(openai_chat_adapter, "enforcement_enabled", lambda: True)
    options = RuntimeInvocationOptions(output_policy_role=policy)

    assert _runtime(role)._enforced_output_bound(options) == expected


def test_output_bound_is_absent_without_enforcement(monkeypatch):
    monkeypatch.setattr(openai_chat_adapter, "enforcement_enabled", lambda: False)
    options = RuntimeInvocationOptions(output_policy_role=BackendRole.PLANNING.value)

    assert _runtime(BackendRole.EXECUTION)._enforced_output_bound(options) is None


def test_only_lifecycle_planning_contract_names_the_planning_policy():
    runtime = SimpleNamespace(
        backend_descriptor=SimpleNamespace(name="openai_chat_completions")
    )
    contract = PlannerService.planning_generation_invocation_options(runtime)

    assert contract.output_policy_role == BackendRole.PLANNING.value
    assert contract.max_output_tokens == 4096
    with pytest.raises(ValueError, match="output_policy_role"):
        RuntimeInvocationOptions(output_policy_role="administrator")


# --- D2: verification examples follow the workspace ------------------------


def _contained(monkeypatch):
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")


def test_absent_example_targets_are_not_advertised(monkeypatch, project: Path):
    _contained(monkeypatch)

    _, verifications = core_execution_capability.local_executor_command_examples(
        project
    )

    assert verifications == []
    assert "listing shows" in core_execution_capability._verification_fallback()


def test_existing_tests_directory_keeps_its_examples(monkeypatch, tmp_path: Path):
    _contained(monkeypatch)
    (tmp_path / "tests").mkdir()

    _, verifications = core_execution_capability.local_executor_command_examples(
        tmp_path
    )

    assert verifications[:2] == ["pytest -q tests", "python -m pytest -q tests"]


def test_no_code_execution_route_still_reports_none(monkeypatch):
    from app.services.orchestration.execution import sandbox_gateway

    monkeypatch.setattr(sandbox_gateway, "sandbox_c2_mode_enabled", lambda: False)
    monkeypatch.setattr(
        sandbox_gateway, "local_workspace_execution_admitted", lambda: False
    )

    assert core_execution_capability._verification_fallback() == "none admitted"
