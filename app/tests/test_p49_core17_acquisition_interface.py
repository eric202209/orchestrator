"""P49-CORE-17 provider-free acquisition-interface regressions."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.orchestration.planning import read_only_discovery as rod
from app.services.orchestration.planning.source_materialization import (
    MAX_SOURCE_CONTENT_TOTAL_CHARS,
    resolve_python_symbol,
    materialize_planner_source_context,
)


FUNCY_F_FIRST_QUERY = "@run_once|_run_once|run_once_cache|_memoize_once"
FUNCY_F_RECOVERY_QUERY = "def run_once|def _run_once|class RunOnce|_run_once_cache"


def _write_python(root: Path, relative_path: str, source: str) -> None:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


@pytest.mark.parametrize(
    ("relative_path", "source", "symbol"),
    [
        (
            "schema/__init__.py",
            "class Schema:\n    def validate(self, value):\n        return value\n",
            "Schema.validate",
        ),
        (
            "funcy/funcolls.py",
            "def once_per_args(function):\n    return function\n",
            "once_per_args",
        ),
    ],
)
def test_no_match_recovery_orients_small_models_with_authoritative_symbols(
    tmp_path: Path, relative_path: str, source: str, symbol: str
):
    _write_python(tmp_path, relative_path, source)
    parent = str(Path(relative_path).parent).replace("\\", "/")
    orientation = rod.render_deterministic_recovery_symbol_orientation(
        tmp_path,
        discovery_paths=(parent,),
        orientation_paths=(relative_path,),
        source_locations=(parent,),
    )

    assert "DETERMINISTIC REPOSITORY SYMBOL ORIENTATION" in orientation
    assert "not model-selected evidence" in orientation
    assert relative_path in orientation
    assert symbol in orientation
    assert "def validate" not in orientation
    assert len(orientation.encode("utf-8")) <= rod.MAX_RECOVERY_SYMBOL_ORIENTATION_BYTES

    observation = rod.DiscoveryObservation(
        action="search_text",
        status="completed",
        paths=(parent,),
        query="nonexistent_symbol",
        reason="no_matches",
    )
    context = rod._recovery_prompt_context(
        observation,
        rod.DiscoveryAdmission(
            rod.DISCOVERY_ADMISSION_REQUIRED, "discovery_observation_empty"
        ),
        source_locations=(parent,),
        orientation_paths=(relative_path,),
        project_dir=tmp_path,
    )
    prompt = rod.build_discovery_prompt(
        "Update the existing implementation.",
        action_sequence=2,
        recovery_context=context,
    )
    assert "DETERMINISTIC REPOSITORY SYMBOL ORIENTATION" in prompt
    assert "source_version_identity:" in prompt
    assert len(prompt.encode("utf-8")) <= 1800 + 4096 + 700 + 1800 + 1800


def test_existing_file_head_observation_remains_truthful_and_budgeted(tmp_path: Path):
    source = "".join(f"prefix_{index} = {index}\n" for index in range(260))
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
    lines = [f"prefix_{index} = {index}\n" for index in range(260)]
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


def test_frozen_funcy_f_no_match_recovery_gets_only_bounded_orientation(
    tmp_path: Path,
):
    _write_python(
        tmp_path,
        "funcy/funcolls.py",
        "def once_per_args(function):\n    return function\n",
    )
    observation = rod.DiscoveryObservation(
        action="search_text",
        status="completed",
        paths=(".",),
        query=FUNCY_F_FIRST_QUERY,
        reason="no_matches",
    )
    context = rod._recovery_prompt_context(
        observation,
        rod.DiscoveryAdmission(
            rod.DISCOVERY_ADMISSION_REQUIRED, "discovery_observation_empty"
        ),
        source_locations=("funcy",),
        orientation_paths=("funcy/funcolls.py",),
        project_dir=tmp_path,
    )
    assert FUNCY_F_FIRST_QUERY in context
    assert FUNCY_F_RECOVERY_QUERY not in context
    assert "once_per_args" in context
    assert "def once_per_args" not in context


def test_genuine_no_relevant_evidence_does_not_invent_orientation(tmp_path: Path):
    _write_python(tmp_path, "pkg/constants.py", "VALUE = 1\n")
    orientation = rod.render_deterministic_recovery_symbol_orientation(
        tmp_path,
        discovery_paths=("pkg",),
        orientation_paths=("pkg/constants.py",),
        source_locations=("pkg",),
    )
    assert orientation == ""


def test_canonical_discovery_recovery_prompt_carries_the_orientation(tmp_path: Path):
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
            action = (
                {"action": "search_text", "query": "missing_symbol", "paths": ["src"]}
                if len(self.prompts) == 1
                else {"action": "search_text", "query": "target_func", "paths": ["src"]}
            )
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

    assert len(planner.prompts) == 2
    assert "DETERMINISTIC REPOSITORY SYMBOL ORIENTATION" in planner.prompts[1]
    assert "src/pkg/core.py" in planner.prompts[1]
    assert "target_func" in planner.prompts[1]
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
