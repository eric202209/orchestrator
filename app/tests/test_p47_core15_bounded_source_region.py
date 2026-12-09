"""P47-CORE-15 provider-free regression seams.

These tests exercise the production Discovery, shared structural outline and
retry-policy owners without a provider, queue, database or Runtime Workspace.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.services.orchestration.planning import read_only_discovery as rod
from app.services.orchestration.phases import planning_support
from app.services.orchestration.phases import plan_target_refinement as ptr
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.read_only_discovery import (
    assess_discovery_recovery_admission,
    execute_discovery_request,
    materialize_observation_source_context,
    parse_discovery_request,
    render_discovery_observation,
)
from app.services.orchestration.planning.source_materialization import (
    REGION_ORIGIN_PLAN_TARGET,
    SourceRegionPick,
    materialize_planner_source_context,
    project_source_regions,
    resolve_python_symbol,
)


def _large_python_workspace(root: Path) -> Path:
    package = root / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    methods = "".join(
        f"    def member_{index}(self, value):\n"
        f"        marker = {index}\n"
        "        return value + marker\n\n"
        for index in range(90)
    )
    (package / "large.py").write_text(
        "class Large:\n" + methods,
        encoding="utf-8",
    )
    return root


def test_large_read_file_retains_bounded_structural_facts(tmp_path):
    root = _large_python_workspace(tmp_path)
    observation = execute_discovery_request(
        root,
        parse_discovery_request(
            json.dumps({"action": "read_file", "path": "pkg/large.py"})
        ),
    )

    assert observation.truncated is True
    assert observation.structural_outline
    assert "Large.member_40" in observation.structural_outline
    rendered = render_discovery_observation(observation)
    assert "structural outline" in rendered.lower()
    assert "Large.member_40" in rendered


def test_truncated_read_file_keeps_the_remaining_investigation_opportunity(tmp_path):
    root = _large_python_workspace(tmp_path)
    observation = execute_discovery_request(
        root,
        parse_discovery_request(
            json.dumps({"action": "read_file", "path": "pkg/large.py"})
        ),
    )
    materialization = materialize_observation_source_context(
        project_dir=root,
        prompt="Fix the implementation behavior in the package.",
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )

    decision = assess_discovery_recovery_admission(
        prompt="Fix the implementation behavior in the package.",
        observation=observation,
        materialization=materialization,
    )

    assert decision.status == rod.DISCOVERY_ADMISSION_REQUIRED
    assert decision.reason == "truncated_source_observation_requires_region_recovery"
    recovery = rod._recovery_prompt_context(observation, decision)
    assert "bounded_structural_outline" in recovery
    assert "Large.member_0" in recovery


def test_oversized_selection_outline_exposes_member_identity_and_boundaries():
    raw = (
        "class Large:\n"
        + "".join(
            f"    def member_{index}(self, value):\n"
            f"        return value + {index}\n\n"
            for index in range(90)
        )
    ).encode()

    outline, metadata = ptr.build_selection_outline({"pkg/large.py": raw})

    assert metadata["outline_bytes"] <= ptr.MAX_OUTLINE_BYTES
    assert "Large (class) lines" in outline
    assert "Large.member_40" in outline
    assert "lines" in outline.split("Large.member_40", 1)[1].splitlines()[0]


def test_completed_repair_response_is_marked_without_retrying_provider(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(planning_support, "_collect_repair_guidance", lambda _ctx: "")
    monkeypatch.setattr(
        PlannerService,
        "repair_output",
        staticmethod(lambda **_kwargs: {"status": "completed", "output": "[]"}),
    )
    ctx = type(
        "RepairContext",
        (),
        {
            "db": None,
            "project": type(
                "Project", (), {"name": "fixture", "workspace_path": str(tmp_path)}
            )(),
            "session_id": 1,
            "task_id": 1,
            "prompt": "Fix the implementation.",
            "execution_profile": "full_lifecycle",
            "runtime_service": object(),
            "orchestration_state": type(
                "State",
                (),
                {"project_dir": str(tmp_path), "project_workspace_path": str(tmp_path)},
            )(),
            "logger": None,
            "emit_live": lambda *args, **kwargs: None,
            "workflow_profile": "default",
            "planner_contract": None,
            "grounding_planning_context": "",
            "planning_repair_evidence_seq": 0,
            "planning_repair_response_completed": False,
        },
    )()

    result = planning_support._repair_planning_output(
        ctx=ctx,
        planning_timeout_seconds=10,
        malformed_output="[]",
        reason="planning_json_error",
    )

    assert result == {"status": "completed", "output": "[]"}
    assert ctx.planning_repair_response_completed is True


def test_member_selection_is_complete_while_class_selection_is_truthfully_bounded(
    tmp_path,
):
    package = tmp_path / "pkg"
    package.mkdir()
    source = "class Schema:\n" + "".join(
        f"    def field_{index}(self, value):\n"
        "        value = value + 1\n"
        "        value = value * 2\n"
        "        return value\n\n"
        for index in range(60)
    )
    source += "    def validate(self, value):\n" "        return value is not None\n"
    path = package / "schema.py"
    path.write_text(source, encoding="utf-8")
    raw = source.encode("utf-8")

    outline, _ = ptr.build_selection_outline({"pkg/schema.py": raw})
    assert "Schema.validate" in outline
    qualified, member_lines = resolve_python_symbol(
        "pkg/schema.py", raw, "Schema.validate"
    )
    assert qualified == "Schema.validate"
    member_records, member_report = project_source_regions(
        tmp_path,
        (
            SourceRegionPick(
                "pkg/schema.py",
                qualified,
                REGION_ORIGIN_PLAN_TARGET,
                member_lines,
            ),
        ),
        workspace_identity=str(tmp_path),
        budget_bytes=5000,
    )
    assert member_report[0]["status"] == "complete"
    assert "def validate" in member_records[0].content

    class_qualified, class_lines = resolve_python_symbol("pkg/schema.py", raw, "Schema")
    assert class_qualified == "Schema"
    class_records, class_report = project_source_regions(
        tmp_path,
        (
            SourceRegionPick(
                "pkg/schema.py",
                class_qualified,
                REGION_ORIGIN_PLAN_TARGET,
                class_lines,
            ),
        ),
        workspace_identity=str(tmp_path),
        budget_bytes=5000,
    )
    assert class_report[0]["status"] == "truncated"
    assert class_records[0].truncated is True
    assert class_report[0]["region_lines"][0] == class_lines[0]
