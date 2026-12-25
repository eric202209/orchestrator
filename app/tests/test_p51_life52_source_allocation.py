"""Planning receives usable source: whole regions, callers and fair shares."""

from __future__ import annotations

import json

import pytest

from app.config import settings
from app.services.orchestration.diagnostics.debug_feedback import (
    build_bounded_debug_repair_changed_file_context,
    build_debug_feedback_envelope,
)
from app.services.orchestration.planning import planner, read_only_discovery as rod
from app.services.orchestration.planning import source_materialization as sm

TASK = (
    "Add copy_key(path, old, new) next to set_key and unset_key, and a copy "
    "command to the command line tool. Add tests to tests/test_store.py and "
    "tests/test_cli.py."
)


def _body(name: str, size: int) -> str:
    lines = "".join(f"    step_{i} = {i}  # detail\n" for i in range(size))
    return f"def {name}(path, key):\n{lines}    return path, key\n\n\n"


@pytest.fixture
def project(tmp_path):
    (tmp_path / "tool").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "tool/__init__.py").write_text("")
    (tmp_path / "tool/store.py").write_text(
        "import os\nimport shutil\n\n\n"
        + _body("load", 150)
        + _body("set_key", 80)
        + _body("unset_key", 60)
        + _body("dump", 150)
    )
    (tmp_path / "tool/cli.py").write_text(
        '"""Command line."""\n\nfrom .store import dump, set_key, unset_key\n\n\n'
        + _body("render", 200)
        + "@command('set')\ndef set_command(path, key):\n"
        "    if not set_key(path, key):\n        exit(1)\n\n\n" + _body("other", 200)
    )
    for name in ("store", "cli"):
        (tmp_path / f"tests/test_{name}.py").write_text(
            f"from tool import {name}\n\n\n" + _body("test_all", 200)
        )
    return tmp_path


def _observe(project, *actions, task=TASK):
    seen = [
        rod.execute_discovery_request(
            project, rod.parse_discovery_request(json.dumps(action))
        )
        for action in actions
    ]
    observation = seen[0] if len(seen) == 1 else rod.merge_discovery_observations(*seen)
    return rod.materialize_observation_source_context(
        project_dir=project,
        prompt=task,
        planner_contract=None,
        observation=observation,
        materialize=sm.materialize_planner_source_context,
        implementation_paths=("tool/cli.py",),
    )


def test_selected_functions_arrive_whole_with_the_modules_imports(project):
    shown = _observe(
        project,
        {"action": "search_text", "query": "set_key", "paths": ["tool/store.py"]},
    )

    record = shown.file_map()["tool/store.py"]
    status = {item["label"]: item["status"] for item in shown.region_report}
    assert status["set_key"] == status["unset_key"] == "complete"
    assert record.content.startswith("import os\nimport shutil\n")
    assert shown.materialized_source_bytes <= shown.maximum_total_source_bytes


def test_every_named_file_and_the_module_it_tests_are_represented(project):
    files = _observe(
        project,
        {"action": "search_text", "query": "set_key", "paths": ["tool/store.py"]},
        {"action": "read_file", "path": "tool/store.py"},
    ).file_map()

    for path in ("tests/test_store.py", "tests/test_cli.py"):
        assert files[path].content.startswith("from tool import")
    # The command that already calls the function the Task names, whole.
    assert "@command('set')" in files["tool/cli.py"].content
    assert "if not set_key(path, key):\n        exit(1)" in files["tool/cli.py"].content
    assert not files["tool/cli.py"].creation_authorized


def test_a_region_that_does_not_fit_never_shrinks_the_others(project):
    records, report = sm.project_source_regions(
        project,
        [
            sm.SourceRegionPick("tool/store.py", name, "t", lines)
            for name, lines in (
                ("small", tuple(range(1, 40))),
                ("huge", tuple(range(1, 400))),
                ("last", tuple(range(420, 450))),
            )
        ],
        workspace_identity="w",
        budget_bytes=2500,
    )

    assert [item["status"] for item in report] == ["complete", "truncated", "complete"]
    assert records[0].included_source_bytes <= 2500


def test_the_budget_follows_the_request_bound(monkeypatch):
    assert sm.visible_source_budget(TASK) == sm.MAX_SOURCE_CONTENT_TOTAL_CHARS
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_INPUT_BYTES", 16_384)
    assert sm.visible_source_budget(TASK) == sm.MIN_SOURCE_CONTENT_TOTAL_CHARS


def test_advisory_blocks_give_way_before_source(project, monkeypatch):
    built = []

    def build(*args, **kwargs):
        built.append(kwargs)
        size = 9_000 * bool(kwargs["project_structure_capsule"])
        return "s" * (15_000 + size + 9_000 * bool(kwargs["read_only_observation"]))

    class Stop(Exception):
        pass

    def send(cls, *args, **kwargs):
        raise Stop(len(args[1]))

    service = planner.PlannerService
    monkeypatch.setattr(service, "build_minimal_planning_prompt", staticmethod(build))
    monkeypatch.setattr(
        service, "_build_project_structure_capsule", staticmethod(lambda _: "map")
    )
    monkeypatch.setattr(
        service,
        "include_execution_capability_contract",
        classmethod(lambda cls, prompt, **_: prompt),
    )
    monkeypatch.setattr(service, "_execute_task_with_planning_lock", classmethod(send))
    with pytest.raises(Stop) as sent:
        service.retry_with_minimal_prompt(
            runtime_service=None,
            task_description=TASK,
            project_dir=project,
            timeout_seconds=5,
            logger=__import__("logging").getLogger("t"),
            emit_live=lambda *a, **k: None,
            reason="dense_planning_context",
            source_materialization="source",
            read_only_observation="observation",
        )

    assert sent.value.args == (24_000,)
    assert [bool(item["project_structure_capsule"]) for item in built] == [True, False]
    assert all(item["source_materialization"] == "source" for item in built)


def test_the_package_that_exports_a_selected_module_is_shown(project):
    exports = "from .store import dump, set_key, unset_key\n"
    (project / "tool/__init__.py").write_text(
        f'"""Tool."""\n\nfrom .cli import other\n{exports}\n'
        '__all__ = ["dump", "set_key", "unset_key"]\n' + "# note\n" * 300
    )
    shown = _observe(
        project,
        {"action": "search_text", "query": "set_key", "paths": ["tool/store.py"]},
        {"action": "read_file", "path": "tool/store.py"},
    )

    record = shown.file_map()["tool/__init__.py"]
    assert exports in record.content and "__all__ = " in record.content
    assert "# note\n# note" not in record.content
    assert shown.materialized_source_bytes <= shown.maximum_total_source_bytes


@pytest.mark.parametrize(
    "error",
    [
        "AttributeError: module 'tool.filters' has no attribute 'MaskFilter'",
        "ImportError: cannot import name 'MaskFilter' from 'tool.filters' (x.py)",
    ],
)
def test_repair_sees_the_module_that_lacks_a_name(tmp_path, error):
    (tmp_path / "tool/filters").mkdir(parents=True)
    (tmp_path / "tool/filters/__init__.py").write_text("from .case import Case\n")
    (tmp_path / "tool/formatter.py").write_text("from tool import filters\n")
    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command="python -m pytest -q",
        workspace_path=str(tmp_path),
        changed_files=["tool/formatter.py"],
        stdout=f"= FAILURES =\n_ test_mask _\nE   {error}\ntool/formatter.py:1: Error\n",
    )
    text, _metadata = build_bounded_debug_repair_changed_file_context(
        envelope, read_only_unless_in=["tool/formatter.py"]
    )

    assert "--- tool/filters/__init__.py [READ-ONLY" in text
    assert "from .case import Case" in text
