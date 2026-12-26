"""Provider-free P47-ACQUISITION-07 acquisition continuity regressions."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.orchestration.planning.read_only_discovery import (
    DiscoveryContractError,
    execute_discovery_request,
    materialize_observation_source_context,
    parse_discovery_request,
    prepare_discovery_context,
    run_discovery_stage,
)
from app.services.orchestration.planning.discovery_contract_capture import (
    DiscoveryContractCapture,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)


def _write(root: Path, relative_path: str, content: str) -> None:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _materialize_action(root: Path, task: str, action: str):
    observation = execute_discovery_request(root, parse_discovery_request(action))
    materialization = materialize_observation_source_context(
        project_dir=root,
        prompt=task,
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )
    return observation, materialization


def test_valid_test_observation_reuses_existing_import_grounding(tmp_path: Path):
    _write(tmp_path, "src/pkg/__init__.py", "")
    _write(
        tmp_path,
        "src/pkg/core.py",
        "def show_default(default_map):\n    return default_map\n",
    )
    _write(
        tmp_path,
        "tests/test_defaults.py",
        "from pkg.core import show_default\n\n"
        "def test_default_map():\n"
        "    assert show_default('default_map')\n",
    )

    observation, materialization = _materialize_action(
        tmp_path,
        "Fix the mapped default behavior in the implementation.",
        '{"action":"search_text","query":"default_map","paths":["tests"]}',
    )

    assert observation.materialization_paths() == ("tests/test_defaults.py",)
    assert "src/pkg/core.py" in materialization.file_map()
    assert materialization.file_map()["src/pkg/core.py"].content


def test_search_cap_does_not_discard_imported_implementation_evidence(
    tmp_path: Path,
):
    _write(tmp_path, "fastapi/__init__.py", "")
    _write(
        tmp_path,
        "fastapi/routing.py",
        "def serialize_response(value, *, response_model):\n"
        "    return response_model, value\n",
    )
    _write(
        tmp_path,
        "fastapi/applications.py",
        "from .routing import serialize_response\n"
        + "\n".join(f"response_model_{index} = set()" for index in range(24))
        + "\n",
    )

    observation, materialization = _materialize_action(
        tmp_path,
        "Fix response serialization in the implementation.",
        '{"action":"search_text","query":"def serialize_response|response_model|alias|exclude_unset",'
        '"paths":["fastapi"]}',
    )

    assert observation.truncated is True
    assert {hit.path for hit in observation.hits} == {"fastapi/applications.py"}
    assert "fastapi/routing.py" in materialization.file_map()
    routing = materialization.file_map()["fastapi/routing.py"]
    assert routing.target_hint == "serialize_response"
    assert "serialize_response" in (routing.content or "")


def _lifecycle_context(root: Path, prompt: str) -> SimpleNamespace:
    return SimpleNamespace(
        read_only_discovery_completed=False,
        read_only_discovery_turns_used=0,
        read_only_observations=(),
        runtime_service=object(),
        prompt=prompt,
        planner_contract=None,
        orchestration_state=SimpleNamespace(project_dir=root, project_context=""),
        emit_live=lambda *args, **kwargs: None,
        session_id=1,
        task_id=2,
        task_execution_id=3,
    )


class _SequencedPlanner:
    def __init__(self, outputs: list[str]):
        self.outputs = outputs
        self.calls = 0
        self.prompts: list[str] = []

    async def _execute_task_with_planning_lock(self, runtime, prompt, **kwargs):
        del runtime, kwargs
        self.prompts.append(prompt)
        output = self.outputs[self.calls]
        self.calls += 1
        return {"status": "completed", "output": output}


def _prepare_with_provider(
    root: Path, outputs: list[str], task: str = "Fix the implementation behavior."
):
    planner = _SequencedPlanner(outputs)
    ctx = _lifecycle_context(root, task)
    prepare_discovery_context(
        ctx=ctx,
        planning_timeout_seconds=1,
        extract_structured_text=lambda value: str(value),
        planner_service=planner,
        emit_phase_event=lambda *args, **kwargs: None,
        materialize=materialize_planner_source_context,
    )
    return ctx, planner


def test_incomplete_first_observation_gets_one_bounded_recovery_action(
    tmp_path: Path,
):
    _write(
        tmp_path, "tests/test_defaults.py", "def test_default_map():\n    assert True\n"
    )
    _write(
        tmp_path,
        "src/pkg/core.py",
        "def target_func(value):\n    return value\n",
    )

    ctx, planner = _prepare_with_provider(
        tmp_path,
        [
            json.dumps(
                {
                    "action": "search_text",
                    "query": "default_map",
                    "paths": ["tests"],
                }
            ),
            json.dumps(
                {
                    "action": "search_text",
                    "query": "def target_func",
                    "paths": ["src/pkg"],
                }
            ),
        ],
    )

    assert planner.calls == 2
    assert ctx.read_only_discovery_turns_used == 2
    assert len(ctx.read_only_observations) == 2
    assert ctx.read_only_observation.action == "recovery"
    assert "def target_func" in (
        ctx.planner_source_materialization.file_map()["src/pkg/core.py"].content or ""
    )

    with pytest.raises(DiscoveryContractError, match="discovery_action_limit_exceeded"):
        run_discovery_stage(
            ctx=ctx,
            planning_timeout_seconds=1,
            extract_structured_text=lambda value: str(value),
            planner_service=planner,
            emit_phase_event=lambda *args, **kwargs: None,
            action_sequence=3,
        )
    assert planner.calls == 2


def test_useful_first_implementation_observation_may_be_declared_enough(tmp_path: Path):
    _write(
        tmp_path,
        "src/pkg/_funcs.py",
        "def resolve_annotations(value):\n    return value\n",
    )

    ctx, planner = _prepare_with_provider(
        tmp_path,
        [
            json.dumps(
                {
                    "action": "search_text",
                    "query": "resolve_annotations|typing.get_type_hints",
                    "paths": ["src/pkg"],
                }
            ),
            json.dumps({"action": "stop"}),
        ],
    )

    assert planner.calls == 2
    assert ctx.read_only_discovery_turns_used == 2
    assert len(ctx.read_only_observations) == 2
    assert "resolve_annotations" in (
        ctx.planner_source_materialization.file_map()["src/pkg/_funcs.py"].content or ""
    )


def test_malformed_recovery_fails_closed_without_a_third_action(tmp_path: Path):
    _write(
        tmp_path, "tests/test_defaults.py", "def test_default_map():\n    assert True\n"
    )
    planner = _SequencedPlanner(
        [
            json.dumps(
                {
                    "action": "search_text",
                    "query": "default_map",
                    "paths": ["tests"],
                }
            ),
            '{"action":"search_text","paths":["src"]}',
        ]
    )
    ctx = _lifecycle_context(tmp_path, "Fix the implementation behavior.")

    with pytest.raises(DiscoveryContractError, match="discovery_search_shape_invalid"):
        prepare_discovery_context(
            ctx=ctx,
            planning_timeout_seconds=1,
            extract_structured_text=lambda value: str(value),
            planner_service=planner,
            emit_phase_event=lambda *args, **kwargs: None,
            materialize=materialize_planner_source_context,
        )
    assert planner.calls == 2
    with pytest.raises(DiscoveryContractError, match="discovery_action_limit_exceeded"):
        run_discovery_stage(
            ctx=ctx,
            planning_timeout_seconds=1,
            extract_structured_text=lambda value: str(value),
            planner_service=planner,
            emit_phase_event=lambda *args, **kwargs: None,
            action_sequence=3,
        )
    assert planner.calls == 2


def test_capture_retains_first_and_recovery_actions_separately(tmp_path: Path):
    path = tmp_path / "capture.json"
    DiscoveryContractCapture(path, action_sequence=1).record_discovery_request(
        user_prompt="first",
        diagnostic_label="PLANNING_DISCOVERY",
        session_id=1,
        task_id=2,
        task_execution_id=3,
    )
    first = DiscoveryContractCapture.load(path, action_sequence=1)
    first.record_parser_result(success=True, action="search_text")
    second = DiscoveryContractCapture(path, action_sequence=2)
    second.record_discovery_request(
        user_prompt="second",
        diagnostic_label="PLANNING_DISCOVERY",
        session_id=1,
        task_id=2,
        task_execution_id=3,
    )
    second.record_parser_result(success=True, action="read_file")

    document = json.loads(path.read_text(encoding="utf-8"))
    assert [item["sequence"] for item in document["actions"]] == [1, 2]
    assert document["actions"][0]["parser"]["action"] == "search_text"
    assert document["actions"][1]["parser"]["action"] == "read_file"
    assert document["request"]["user_prompt"]["value"] == "second"


def _search(query: str) -> str:
    return json.dumps(
        {"action": "search_text", "query": query, "paths": ["src/pkg/core.py"]}
    )


_READ_AGAIN = '{"action":"read_file","path":"src/pkg/core.py"}'


@pytest.mark.parametrize(
    ("outputs", "calls"),
    [
        ([_search("def target_func")], 1),
        (['{"action":"stop"}'], 1),
        # An action that shows nothing new does not use up the last one.
        ([_search("no_such_name"), _search("def target_func")], 2),
        ([_READ_AGAIN, _search("def target_func")], 2),
        (["no JSON", _search("def target_func")], 2),
    ],
)
def test_the_beginning_of_a_named_long_file_costs_no_request(
    tmp_path: Path, outputs: list[str], calls: int
):
    filler = "".join(
        f"def helper_{n}(x):\n    return x + {n}\n\n\n" for n in range(1500)
    )
    _write(
        tmp_path,
        "src/pkg/core.py",
        filler + "def target_func(value):\n    return value\n",
    )
    ctx, planner = _prepare_with_provider(
        tmp_path, outputs, "Fix the result in src/pkg/core.py."
    )
    assert planner.calls == calls
    # The first request already knows that the beginning was read.
    assert "read only the beginning of the file" in planner.prompts[0]
    assert ctx.read_only_observations[0].action == "read_file"
    source = ctx.planner_source_materialization.file_map()["src/pkg/core.py"].content
    assert ("def target_func" in source) is ("target_func" in outputs[-1])
