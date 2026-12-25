"""Provider-free P47 acquisition and Discovery-boundary regressions."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.orchestration.planning.read_only_discovery import (
    DiscoveryContractError,
    build_discovery_prompt,
    execute_discovery_request,
    materialize_observation_source_context,
    parse_discovery_request,
    run_discovery_stage,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)
from app.services.workspace.control_state_paths import ControlStateLocation

pytestmark = pytest.mark.usefixtures("small_source_budget")


def test_discovery_prompt_redacts_absolute_context_paths_and_guides_relative_paths():
    absolute = "/root/.openclaw/workspace/vault/orchestrator/runtime/tasks/209/432"
    windows_absolute = r"C:\\Users\\operator\\workspace\\project"

    prompt = build_discovery_prompt(
        "Find the relevant implementation.",
        "\n".join(
            (
                f"canonical project root: {absolute}",
                f"windows project root: {windows_absolute}",
                "source hint: src/click/core.py",
            )
        ),
    )

    assert absolute not in prompt
    assert windows_absolute not in prompt
    assert "<absolute-path-redacted>" in prompt
    assert "src/click/core.py" in prompt
    assert (
        "never copy an absolute, home-directory, runtime, or project-root path"
        in prompt
    )


def test_absolute_discovery_rejection_retains_exact_request_and_bounded_prompt(
    tmp_path: Path,
):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    absolute = str(project_dir.resolve())
    ctx = SimpleNamespace(
        read_only_discovery_completed=False,
        runtime_service=object(),
        prompt="Find the relevant implementation.",
        orchestration_state=SimpleNamespace(
            project_context=f"canonical project root: {absolute}",
            project_dir=project_dir,
        ),
        control_state_location=ControlStateLocation(
            legacy_root=tmp_path / "legacy-project",
            project_id=47,
            control_root=tmp_path / "control" / "projects" / "47",
        ),
        emit_live=lambda *args, **kwargs: None,
        session_id=47,
        task_id=405,
        task_execution_id=505,
    )

    class _Planner:
        @staticmethod
        async def _execute_task_with_planning_lock(*args, **kwargs):
            del args, kwargs
            return {
                "status": "completed",
                "output": json.dumps(
                    {
                        "action": "search_text",
                        "query": "target",
                        "paths": [absolute],
                    }
                ),
            }

    with pytest.raises(DiscoveryContractError, match="discovery_path_unsafe"):
        run_discovery_stage(
            ctx=ctx,
            planning_timeout_seconds=120,
            extract_structured_text=lambda value: str(value),
            planner_service=_Planner,
            emit_phase_event=lambda *args, **kwargs: None,
        )

    artifact_path = (
        tmp_path
        / "control"
        / "projects"
        / "47"
        / "discovery-contract-capture"
        / "session_47_task_405_execution_505.json"
    )
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert absolute not in artifact["request"]["user_prompt"]["value"]
    assert artifact["stages"]["parser_input"]
    assert absolute in artifact["stages"]["parser_input"]
    assert artifact["parser"] == {
        "success": False,
        "reason": "discovery_path_unsafe",
        "action": None,
    }


def test_valid_search_hit_reaches_bounded_target_materialization(tmp_path: Path):
    project_dir = tmp_path / "project"
    source = project_dir / "src" / "module.py"
    source.parent.mkdir(parents=True)
    lines = [f"prefix_{index} = {index}\n" for index in range(800)]
    lines[220] = "def target_symbol(value):\n"
    source.write_text("".join(lines), encoding="utf-8")

    request = parse_discovery_request(
        '{"action":"search_text","query":"target_symbol",' '"paths":["src"]}'
    )
    observation = execute_discovery_request(project_dir, request)
    assert observation.result_count == 1
    assert observation.hits[0].path == "src/module.py"

    materialization = materialize_observation_source_context(
        project_dir=project_dir,
        prompt="Correct the existing implementation.",
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )
    record = materialization.file_map()["src/module.py"]
    assert record.target_hint == "target_symbol"
    assert record.target_included is True
    # P47-CORE-14: the hit's region reaches Planning through the shared
    # projection, still carrying the target identity.
    assert record.selection_strategy == "selected_regions"
    assert record.start_line is not None and record.start_line > 1
    assert "target_symbol" in (record.content or "")
