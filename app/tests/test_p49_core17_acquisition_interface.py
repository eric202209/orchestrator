"""P49-CORE-17/22 provider-free acquisition-interface regressions."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.orchestration.execution.project_observation import (
    MAX_DISCOVERY_QUERY_CHARS,
)
from app.services.orchestration.planning import read_only_discovery as rod
from app.services.orchestration.planning.source_materialization import (
    MAX_SOURCE_CONTENT_TOTAL_CHARS,
    resolve_python_symbol,
    materialize_planner_source_context,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")


FUNCY_F_FIRST_QUERY = "@run_once|_run_once|run_once_cache|_memoize_once"
INSTRUCTION = "Use exactly one new bounded read-only action"


def _write_python(root: Path, relative_path: str, source: str) -> None:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def _recovery(observation, reason="no_matches", locations=()):
    return rod._recovery_prompt_context(
        observation,
        rod.DiscoveryAdmission(rod.DISCOVERY_ADMISSION_REQUIRED, reason),
        locations,
    )


def _act(root: Path, **action):
    return rod.execute_discovery_request(
        root, rod.parse_discovery_request(json.dumps(action))
    )


def test_existing_file_head_observation_remains_truthful_and_budgeted(tmp_path: Path):
    source = "".join(f"prefix_{index} = {index}\n" for index in range(800))
    source = source.replace(
        "prefix_220 = 220\n", "def target_symbol(value):\n    return value\n"
    )
    _write_python(tmp_path, "pkg/module.py", source)
    observation = rod.execute_discovery_request(
        tmp_path,
        rod.parse_discovery_request('{"action":"read_file","path":"pkg/module.py"}'),
    )

    materialization = rod.materialize_observation_source_context(
        project_dir=tmp_path,
        prompt="Correct the existing implementation.",
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )
    record = materialization.file_map()["pkg/module.py"]
    assert record.truncated is True
    assert record.target_hint is None
    assert "target_symbol" not in (record.content or "")
    assert materialization.materialized_source_bytes <= MAX_SOURCE_CONTENT_TOTAL_CHARS
    assert observation.structural_outline_status == "complete"
    assert "target_symbol" in (observation.structural_outline or "")


def test_frozen_schema_e_read_file_actions_keep_the_head_projection_truthful(
    tmp_path: Path,
):
    lines = [f"prefix_{index} = {index}\n" for index in range(800)]
    lines[220] = "def validate(value):\n    return value\n"
    _write_python(tmp_path, "schema/__init__.py", "".join(lines))
    (tmp_path / "test_schema.py").write_text(
        "from schema import validate\n\n\ndef test_validate():\n    assert validate(1) == 1\n",
        encoding="utf-8",
    )
    first = rod.execute_discovery_request(
        tmp_path,
        rod.parse_discovery_request(
            '{"action":"read_file","path":"schema/__init__.py"}'
        ),
    )
    second = rod.execute_discovery_request(
        tmp_path,
        rod.parse_discovery_request('{"action":"read_file","path":"test_schema.py"}'),
    )
    materialization = rod.materialize_observation_source_context(
        project_dir=tmp_path,
        prompt="Fix the existing validation behavior.",
        planner_contract=None,
        observation=rod.merge_discovery_observations(first, second),
        materialize=materialize_planner_source_context,
        source_cache={},
    )
    record = materialization.file_map()["schema/__init__.py"]
    assert first.truncated is True and second.truncated is False
    assert record.truncated is True
    assert "def validate" not in (record.content or "")
    assert "validate" in (first.structural_outline or "")
    assert materialization.materialized_source_bytes <= MAX_SOURCE_CONTENT_TOTAL_CHARS


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("funcy/funcolls.py", "def once_per_args(function):\n    return function\n"),
        ("src/index.js", "export function renderTable() {}\n"),
        ("docs/guide.txt", "No source here.\n"),
    ],
    ids=["python", "javascript", "no-source"],
)
def test_no_match_recovery_states_only_what_the_search_established(
    tmp_path: Path, path: str, source: str
):
    """P49-CORE-22: unmatched files are never offered as orientation."""

    _write_python(tmp_path, path, source)
    observation = _act(
        tmp_path, action="search_text", query=FUNCY_F_FIRST_QUERY, paths=["."]
    )
    assert observation.reason == "no_matches"

    context = _recovery(observation)

    assert f"first_query: {FUNCY_F_FIRST_QUERY}" in context
    assert "does not show that the behavior is absent" in context
    assert INSTRUCTION in context
    assert path not in context
    assert "once_per_args" not in context and "renderTable" not in context


def test_recovery_statements_match_the_actual_actions(tmp_path: Path):
    body = "x = 1\n" * 300 + "def target_func(value):\n    return value\n"
    _write_python(tmp_path, "pkg/core.py", body)

    def search(query: str) -> int:
        return _act(
            tmp_path, action="search_text", query=query, paths=["pkg"]
        ).result_count

    # A name without a match has none with `def` added; case is significant.
    assert search("run_once") == 0 and search("def run_once") == 0
    assert search("TARGET_FUNC") == 0
    # Only the search reaches the region that both reads leave out.
    first = _act(tmp_path, action="read_file", path="pkg/core.py")
    again = _act(tmp_path, action="read_file", path="pkg/core.py")
    assert first.truncated and first.content == again.content
    assert "target_func" not in first.content
    assert search("target_func") == 1

    recovery = _recovery(first, "truncated_source_observation_requires_region_recovery")
    assert "read only the beginning of the file" in recovery
    assert "returns the same text; use search_text on its path" in recovery
    assert "narrower read" not in recovery
    assert "target_func (function)" in recovery
    assert INSTRUCTION in recovery

    prompt = rod.build_discovery_prompt("Fix the behavior.")
    assert f"{rod.MAX_FILE_BYTES} bytes or {rod.MAX_FILE_LINES} lines" in prompt
    assert "search_text is case-sensitive" in prompt


def test_oversized_recovery_facts_never_displace_the_instruction():
    observation = rod.DiscoveryObservation(
        action="search_text",
        status="completed",
        paths=tuple(f"{letter}/{'d' * 250}" for letter in "abcd"),
        query="q" * MAX_DISCOVERY_QUERY_CHARS,
        reason="no_matches",
    )
    context = _recovery(observation)
    assert len(context.encode("utf-8")) == 1800
    assert INSTRUCTION in context


def test_canonical_no_match_recovery_keeps_bounds_and_model_selection(tmp_path: Path):
    _write_python(
        tmp_path,
        "src/pkg/core.py",
        "def target_func(value):\n    return value\n",
    )
    ctx = SimpleNamespace(
        read_only_discovery_completed=False,
        read_only_discovery_turns_used=0,
        read_only_observations=(),
        runtime_service=object(),
        prompt="Fix the implementation behavior.",
        planner_contract=None,
        orchestration_state=SimpleNamespace(project_dir=tmp_path, project_context=""),
        emit_live=lambda *args, **kwargs: None,
        session_id=1,
        task_id=2,
        task_execution_id=3,
    )

    class _Planner:
        def __init__(self):
            self.prompts: list[str] = []

        async def _execute_task_with_planning_lock(self, _runtime, prompt, **_kwargs):
            self.prompts.append(prompt)
            query = "missing_symbol" if len(self.prompts) == 1 else "target_func"
            action = {"action": "search_text", "query": query, "paths": ["src"]}
            return {"status": "completed", "output": json.dumps(action)}

    planner = _Planner()
    rod.prepare_discovery_context(
        ctx=ctx,
        planning_timeout_seconds=1,
        extract_structured_text=lambda value: str(value),
        planner_service=planner,
        emit_phase_event=lambda *args, **kwargs: None,
        materialize=materialize_planner_source_context,
    )

    assert len(planner.prompts) == rod.MAX_DISCOVERY_ACTIONS == 2
    # The path stays visible through repository orientation; its symbols do not.
    assert "src/pkg/core.py" in planner.prompts[1]
    assert "target_func" not in planner.prompts[1]
    assert ctx.read_only_observation.result_count == 1


def test_ambiguous_symbol_and_unsafe_or_unsupported_actions_remain_fail_closed():
    with pytest.raises(ValueError, match="symbol_ambiguous"):
        resolve_python_symbol(
            "module.py",
            (
                b"class A:\n    def run(self):\n        pass\n\n"
                b"class B:\n    def run(self):\n        pass\n"
            ),
            "run",
        )
    with pytest.raises(rod.DiscoveryContractError, match="discovery_path_unsafe"):
        rod.parse_discovery_request('{"action":"read_file","path":"../outside.py"}')
    with pytest.raises(
        rod.DiscoveryContractError, match="discovery_action_unsupported"
    ):
        rod.parse_discovery_request('{"action":"list_repository"}')
