"""Bounded Phase 29F-3A execution seam architecture checks."""

from __future__ import annotations

import ast
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[2]
EXECUTION_ROOT = REPO_ROOT / "app" / "services" / "execution"
EXECUTION_MODULES = tuple(
    sorted(
        ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts)
        for path in EXECUTION_ROOT.glob("*.py")
        if path.name != "__init__.py"
    )
)
WORKER = "app.tasks.worker"
PLANNING_SESSION = "app.services.planning.planning_session_service"
PLANNING_TASK = "app.tasks.planning_tasks"
BRIEF_STAGE = "app.services.orchestration.planning.planning_brief_stage"
STRUCTURED_STAGE = "app.services.orchestration.planning.structured_task_plan_stage"

FORBIDDEN_ORCHESTRATION_PREFIXES = (
    "app.services.orchestration.coordinators",
    "app.services.orchestration.phases",
    "app.services.orchestration.recovery",
    "app.services.orchestration.state",
    "app.services.orchestration.stage_engine",
)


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


def test_execution_services_do_not_import_concrete_task_modules() -> None:
    for module in EXECUTION_MODULES:
        assert not any(
            imported == "app.tasks" or imported.startswith("app.tasks.")
            for imported in _imports(module)
        ), module


def test_execution_domain_has_no_concrete_orchestration_dependency() -> None:
    for module in EXECUTION_MODULES:
        assert not any(
            imported.startswith(prefix)
            for imported in _imports(module)
            for prefix in FORBIDDEN_ORCHESTRATION_PREFIXES
        ), module


def test_task_adapter_owns_celery_registration() -> None:
    worker_tree = _tree(WORKER)
    receive_functions = [
        node
        for node in worker_tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "receive_execution_task_dispatch"
    ]
    assert len(receive_functions) == 1
    assert any(
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr == "task"
        for decorator in receive_functions[0].decorator_list
    )
    assert "app.services.execution.execution_task_dispatch_service" not in _imports(
        WORKER
    )


def test_existing_planning_cycles_and_canonical_stages_remain_stable() -> None:
    assert PLANNING_TASK not in _imports(PLANNING_SESSION)
    assert "app.services.planning.planning_brief_stage_support" in _imports(BRIEF_STAGE)
    assert "app.services.planning.structured_task_plan_stage_support" in _imports(
        STRUCTURED_STAGE
    )
