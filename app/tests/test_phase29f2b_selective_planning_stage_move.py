"""Focused Phase 29F-2B architecture and compatibility checks."""

from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
PLANNING_BRIEF_SUPPORT = "app.services.planning.planning_brief_stage_support"
STRUCTURED_SUPPORT = "app.services.planning.structured_task_plan_stage_support"
BRIEF_ADAPTER = "app.services.orchestration.planning.planning_brief_stage"
STRUCTURED_ADAPTER = "app.services.orchestration.planning.structured_task_plan_stage"
STAGE_SEQUENCE = "app.services.orchestration.planning.stage_sequence"


def _path(module_name: str) -> Path:
    return REPO_ROOT / (module_name.replace(".", "/") + ".py")


def _tree(module_name: str) -> ast.Module:
    return ast.parse(_path(module_name).read_text(encoding="utf-8"))


def _imports(module_name: str) -> set[str]:
    result: set[str] = set()
    for node in ast.walk(_tree(module_name)):
        if isinstance(node, ast.Import):
            result.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            result.add(node.module)
    return result


def test_canonical_adapters_are_one_way_and_support_stays_planning_owned():
    brief_imports = _imports(BRIEF_ADAPTER)
    structured_imports = _imports(STRUCTURED_ADAPTER)
    assert STRUCTURED_ADAPTER not in brief_imports
    assert BRIEF_ADAPTER not in structured_imports
    assert PLANNING_BRIEF_SUPPORT in brief_imports
    assert STRUCTURED_SUPPORT in structured_imports
    for module_name in (PLANNING_BRIEF_SUPPORT, STRUCTURED_SUPPORT):
        assert not any(
            imported.startswith("app.services.orchestration")
            for imported in _imports(module_name)
        ), module_name
    assert {BRIEF_ADAPTER, STRUCTURED_ADAPTER} <= _imports(STAGE_SEQUENCE)


def test_each_stage_class_has_one_canonical_implementation():
    brief_class_modules = (BRIEF_ADAPTER, PLANNING_BRIEF_SUPPORT)
    task_class_modules = (
        STRUCTURED_ADAPTER,
        STRUCTURED_SUPPORT,
    )
    assert (
        sum(
            node.name == "PlanningBriefStage"
            for module_name in brief_class_modules
            for node in ast.walk(_tree(module_name))
            if isinstance(node, ast.ClassDef)
        )
        == 1
    )
    assert (
        sum(
            node.name == "StructuredTaskPlanStage"
            for module_name in task_class_modules
            for node in ast.walk(_tree(module_name))
            if isinstance(node, ast.ClassDef)
        )
        == 1
    )


def test_planning_stage_sequence_preserves_order_prerequisites_and_fingerprint():
    from app.services.orchestration.planning.stage_sequence import (
        PlanningStageSequence,
        build_protocol_v2_stage_configuration,
        build_protocol_v2_stage_definitions,
    )

    provider = object()
    definitions = build_protocol_v2_stage_definitions(None, planning_provider=provider)
    assert [definition.identifier for definition in definitions] == [
        "planning_brief",
        "structured_task_plan",
    ]
    assert definitions[0].prerequisites == ()
    assert definitions[1].prerequisites == ("planning_brief",)
    assert [
        item.identifier for item in PlanningStageSequence(provider).definitions()
    ] == [
        "planning_brief",
        "structured_task_plan",
    ]
    assert build_protocol_v2_stage_configuration(definitions)["stages"] == [
        {
            "identifier": "planning_brief",
            "version": 1,
            "prerequisites": [],
        },
        {
            "identifier": "structured_task_plan",
            "version": 1,
            "prerequisites": ["planning_brief"],
        },
    ]


def test_stage_contract_identity_remains_shared_with_lifecycle_engine():
    from app.services.orchestration.stage_engine import (
        StageDefinition as EngineDefinition,
    )
    from app.services.planning.stage_contract import StageDefinition

    assert StageDefinition is EngineDefinition


def test_planning_session_and_task_cycle_remains_absent():
    assert "app.tasks.planning_tasks" not in _imports(
        "app.services.planning.planning_session_service"
    )


def test_retired_compatibility_paths_stay_retired():
    """P48-ARCH-06 retired the two Planning re-export modules."""

    for module_name in (
        "app.services.planning.planning_brief_stage",
        "app.services.planning.structured_task_plan_stage",
    ):
        assert not _path(module_name).exists(), module_name
