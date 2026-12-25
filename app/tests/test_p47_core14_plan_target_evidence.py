"""P47-CORE-14 — Plan-target evidence continuity and projection consolidation.

Provider-free.  Synthetic workspaces only; the provider seams are scripted.
Covers the shared selection-preserving projection, separate visible and hidden
budgets, one routing class for Plan-target evidence failures, the bounded
target-selection request, repair-source consolidation and observation
deduplication.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.orchestration.planning.change_prompt import (
    render_observation_for_change,
)
from app.services.orchestration.phases import plan_target_refinement as ptr
from app.services.orchestration.phases.post_plan_source_grounding import (
    FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE,
    POST_PLAN_GROUNDING_CAPACITY_EXCEEDED,
    POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
    ground_post_plan_source_materialization,
)
from app.services.orchestration.planning import source_materialization as sm
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.read_only_discovery import (
    DiscoveryObservation,
    SearchHit,
    execute_discovery_request,
    materialize_observation_source_context,
    observation_region_picks,
    parse_discovery_request,
)
from app.services.orchestration.planning.source_materialization import (
    MAX_HIDDEN_VERIFICATION_SOURCE_BYTES,
    MAX_SOURCE_CONTENT_TOTAL_CHARS,
    SELECTION_SELECTED_REGIONS,
    SOURCE_STATUS_EXISTING,
    SOURCE_STATUS_OMITTED,
    SourceRegionPick,
    materialize_planner_source_context,
    project_source_regions,
    resolve_python_symbol,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")

TARGET = "pkg/core.py"
FILLER = "pkg/filler.py"


def _function(name: str, body_lines: int) -> str:
    body = "".join(f"    value_{i} = {i}  # {name} detail\n" for i in range(body_lines))
    return f"def {name}(value):\n{body}    return value\n\n\n"


CORE = (
    '"""Core module."""\n\n\n'
    + "".join(_function(f"helper_{i}", 14) for i in range(12))
    + "class Base:\n"
    "    def describe(self):\n"
    "        return 'base'\n\n"
    "    def help_record(self, ctx):\n"
    "        if self.is_flag:\n"
    "            return self.opts[0]\n"
    "        return None\n\n\n"
    "class Option(Base):\n"
    "    is_flag = True\n\n"
    "    def __init__(self, opts):\n"
    "        self.opts = opts\n\n\n"
    + "".join(_function(f"tail_{i}", 14) for i in range(4))
)
OLD_REF = "        if self.is_flag:\n            return self.opts[0]\n"
NEW_REF = "        if self.is_flag:\n            return self.opts[-1]\n"
INVENTED_OLD = "    if option.flag:\n        return option.names[0]\n"
TASK = (
    "Help output for a boolean flag shows the wrong name. Correct the "
    "implementation so the effective flag value is displayed."
)


def _workspace(root: Path) -> Path:
    root = root.resolve()
    (root / "pkg").mkdir(parents=True)
    (root / "pkg/__init__.py").write_text("", encoding="utf-8")
    (root / TARGET).write_text(CORE, encoding="utf-8")
    (root / FILLER).write_text(
        "".join(_function(f"fill_{i}", 12) for i in range(12)), encoding="utf-8"
    )
    return root


def _lines_of(text: str, start: str, end_exclusive: str | None = None):
    lines = text.splitlines()
    first = next(i for i, line in enumerate(lines) if line.startswith(start)) + 1
    if end_exclusive is None:
        return first, first
    last = next(
        i
        for i, line in enumerate(lines)
        if i >= first and line.startswith(end_exclusive)
    )
    return first, last


def _plan(old: str, new: str) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": f"Correct the flag help in {TARGET}",
            "commands": [],
            "verification": f"python -m py_compile {TARGET}",
            "rollback": None,
            "expected_files": [TARGET],
            "ops": [{"op": "replace_in_file", "path": TARGET, "old": old, "new": new}],
        }
    ]


def _filled_materialization(root: Path):
    """Discovery read the filler module; the visible budget is nearly full."""

    observation = execute_discovery_request(
        root,
        parse_discovery_request(json.dumps({"action": "read_file", "path": FILLER})),
    )
    materialization = materialize_observation_source_context(
        project_dir=root,
        prompt=TASK,
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )
    return observation, materialization


# --- Shared projection ------------------------------------------------------


def test_projection_keeps_multiple_whole_regions_beyond_2000_bytes(tmp_path):
    root = _workspace(tmp_path)
    lines = CORE.splitlines()
    big = tuple(range(1, 80))  # > 2,000 bytes, < 5,000
    first, last = _lines_of(CORE, "class Base:", "class Option")
    small = tuple(range(first, last))

    records, report = project_source_regions(
        root,
        (
            SourceRegionPick(TARGET, "head", "t", big),
            SourceRegionPick(TARGET, "Base", "t", small),
        ),
        workspace_identity=str(root),
        budget_bytes=5000,
    )

    (record,) = records
    region_bytes = sum(len(lines[n - 1]) + 1 for n in big)
    assert region_bytes > sm.MAX_SOURCE_CONTENT_PER_FILE_CHARS
    assert [entry["status"] for entry in report] == ["complete", "complete"]
    assert record.selection_strategy == SELECTION_SELECTED_REGIONS
    assert record.included_source_bytes <= MAX_SOURCE_CONTENT_TOTAL_CHARS
    assert [(span.start_line, span.end_line) for span in record.spans] == [
        (1, 79),
        (first, last - 1),
    ]
    assert "class Base:" in record.content and "def helper_0" in record.content


def test_projection_truncates_truthfully_and_never_substitutes_the_file_head(
    tmp_path,
):
    root = _workspace(tmp_path)
    first, last = _lines_of(CORE, "def tail_0", "def tail_3")
    deep = tuple(range(first, last))

    records, report = project_source_regions(
        root,
        (SourceRegionPick(TARGET, "tail", "t", deep),),
        workspace_identity=str(root),
        budget_bytes=600,
    )

    (record,) = records
    assert report[0]["status"] == "truncated"
    assert report[0]["reason"] == "maximum_total_source_bytes"
    assert 0 < report[0]["shown_bytes"] < report[0]["region_bytes"]
    assert record.spans[0].start_line == first
    assert '"""Core module."""' not in record.content
    assert record.included_source_bytes <= 600


def test_projection_bounds_regions_and_reports_every_pick_in_order(tmp_path):
    root = _workspace(tmp_path)
    picks = tuple(
        SourceRegionPick(TARGET, f"helper_{i}", "t", (1 + i * 20, 2 + i * 20))
        for i in range(10)
    ) + (
        SourceRegionPick("pkg/absent.py", "x", "t", (1,)),
    )

    records, report = project_source_regions(
        root,
        picks,
        workspace_identity=str(root),
        budget_bytes=5000,
        maximum_regions=8,
    )

    assert [entry["label"] for entry in report] == [pick.label for pick in picks]
    statuses = [entry["status"] for entry in report]
    assert statuses[:8] == ["complete"] * 8
    assert [entry["reason"] for entry in report[8:10]] == ["maximum_regions"] * 2
    assert report[10] == report[10] | {
        "status": "omitted",
        "reason": "expected_path_missing",
    }
    assert sum(record.included_source_bytes for record in records) <= 5000


def test_shared_lines_are_paid_once(tmp_path):
    root = _workspace(tmp_path)
    pick = SourceRegionPick(TARGET, "a", "t", tuple(range(1, 30)))

    single, _ = project_source_regions(
        root, (pick,), workspace_identity=str(root), budget_bytes=5000
    )
    twice, _ = project_source_regions(
        root,
        (pick, dataclasses.replace(pick, label="b")),
        workspace_identity=str(root),
        budget_bytes=5000,
    )

    assert twice[0].included_source_bytes == single[0].included_source_bytes


# --- Deterministic symbol resolution ----------------------------------------


def test_symbol_resolution_is_deterministic_and_bounded():
    raw = CORE.encode("utf-8")
    first, _ = _lines_of(CORE, "    def help_record")

    assert resolve_python_symbol(TARGET, raw, "Base.help_record")[0] == (
        "Base.help_record"
    )
    # Bare unique name and same-file inheritance.
    assert resolve_python_symbol(TARGET, raw, "help_record")[1][0] == first
    assert resolve_python_symbol(TARGET, raw, "Option.help_record")[0] == (
        "Base.help_record"
    )
    for symbol, reason in (
        ("missing_symbol", "symbol_unknown"),
        ("Option.missing", "symbol_unknown"),
        ("", "symbol_invalid"),
    ):
        with pytest.raises(ValueError, match=reason):
            resolve_python_symbol(TARGET, raw, symbol)
    with pytest.raises(ValueError, match="structural_selection_unsupported"):
        resolve_python_symbol("pkg/core.js", raw, "help_record")
    ambiguous = b"class A:\n    def run(self):\n        pass\n\n\nclass B:\n    def run(self):\n        pass\n"
    with pytest.raises(ValueError, match="symbol_ambiguous"):
        resolve_python_symbol("m.py", ambiguous, "run")
    external = b"from x import Remote\n\n\nclass Local(Remote):\n    pass\n"
    with pytest.raises(ValueError, match="symbol_inheritance_unresolved"):
        resolve_python_symbol("m.py", external, "Local.run")


# --- Discovery selections and observation dedupe ----------------------------


def test_search_hit_selects_the_enclosing_symbol_and_observation_has_no_source(
    tmp_path,
):
    root = _workspace(tmp_path)
    line, _ = _lines_of(CORE, "        if self.is_flag:")
    observation = DiscoveryObservation(
        action="search_text",
        status="completed",
        hits=(SearchHit(TARGET, line, "        if self.is_flag:"),),
    )

    picks = observation_region_picks(root, observation)
    materialization = materialize_observation_source_context(
        project_dir=root,
        prompt=TASK,
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )
    rendered = render_observation_for_change(observation, materialization)

    assert [pick.label for pick in picks] == ["Base.help_record"]
    record = materialization.file_map()[TARGET]
    assert OLD_REF in record.content
    # A line the shown source holds is not repeated; one it lacks is.
    assert "if self.is_flag" not in rendered
    assert "if self.is_flag" in render_observation_for_change(observation, None)


# --- Separate budgets and routing --------------------------------------------


def test_correct_plan_for_an_unseen_target_grounds_with_a_full_visible_budget(
    tmp_path,
):
    root = _workspace(tmp_path)
    _, materialization = _filled_materialization(root)
    assert TARGET not in materialization.file_map()
    assert materialization.materialized_source_bytes >= 4000

    result = ground_post_plan_source_materialization(
        _plan(OLD_REF, NEW_REF),
        project_dir=root,
        source_materialization=materialization,
    )

    assert result.ok, result.to_dict()
    merged = result.materialization
    assert merged.materialized_source_bytes == materialization.materialized_source_bytes
    assert (
        0
        < merged.hidden_verification_source_bytes
        <= MAX_HIDDEN_VERIFICATION_SOURCE_BYTES
    )
    assert merged.file_map()[TARGET].planning_visible is False


def test_recoverable_target_evidence_failures_share_one_class(tmp_path):
    root = _workspace(tmp_path)
    _, materialization = _filled_materialization(root)

    absent = ground_post_plan_source_materialization(
        _plan(INVENTED_OLD, NEW_REF),
        project_dir=root,
        source_materialization=materialization,
    )
    hidden = ground_post_plan_source_materialization(
        _plan(OLD_REF, NEW_REF),
        project_dir=root,
        source_materialization=dataclasses.replace(
            materialization, maximum_hidden_verification_source_bytes=10
        ),
    )
    capacity = ground_post_plan_source_materialization(
        _plan(OLD_REF, NEW_REF),
        project_dir=root,
        source_materialization=dataclasses.replace(
            materialization, maximum_files=len(materialization.files)
        ),
    )

    assert absent.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE
    assert hidden.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE
    assert capacity.failure_code == POST_PLAN_GROUNDING_CAPACITY_EXCEEDED
    assert capacity.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE


def test_partly_visible_target_with_absent_old_text_is_the_same_class(tmp_path):
    root = _workspace(tmp_path)
    line, _ = _lines_of(CORE, "def helper_0")
    observation = DiscoveryObservation(
        action="search_text",
        status="completed",
        hits=(SearchHit(TARGET, line, "def helper_0(value):"),),
    )
    materialization = materialize_observation_source_context(
        project_dir=root,
        prompt=TASK,
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )
    assert materialization.file_map()[TARGET].truncated

    result = ground_post_plan_source_materialization(
        _plan(INVENTED_OLD, NEW_REF),
        project_dir=root,
        source_materialization=materialization,
    )

    assert result.failure_code == POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE
    assert result.failure_class == FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE


# --- Bounded target selection -------------------------------------------------


class _Selection:
    def __init__(self, monkeypatch, response):
        self.prompts: list[str] = []
        self.metadata: list[dict] = []

        async def lock(cls, runtime_service, prompt, **kwargs):
            self.prompts.append(prompt)
            self.metadata.append(kwargs.get("diagnostic_metadata") or {})
            assert kwargs.get("diagnostic_label") == "PLANNING_DISCOVERY"
            return {"status": "completed", "output": response}

        monkeypatch.setattr(
            PlannerService, "_execute_task_with_planning_lock", classmethod(lock)
        )


def _refine_ctx(root: Path, materialization, plan):
    return SimpleNamespace(
        planner_source_materialization=materialization,
        orchestration_state=SimpleNamespace(project_dir=root, plan=plan),
        prompt=TASK,
        runtime_service=object(),
        session_id=None,
        task_id=None,
        task_execution_id=None,
        emit_live=lambda *args, **kwargs: None,
    )


def test_plan_target_refit_shares_budget_with_prior_visible_evidence(tmp_path):
    root = _workspace(tmp_path)
    small_source = "def normalize_flag(value):\n    return bool(value)\n"
    (root / "pkg/support.py").write_text(small_source, encoding="utf-8")
    documentation = []
    for index in range(4):
        relative = f"docs/context-{index}.rst"
        path = root / relative
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            "".join(
                f"Existing supporting note {index}-{line}: " + ("context " * 20) + "\n"
                for line in range(40)
            ),
            encoding="utf-8",
        )
        documentation.append(relative)

    materialization = materialize_planner_source_context(
        root,
        task_description=TASK,
        supporting_paths=["pkg/support.py", *documentation],
        workspace_identity=str(root),
    )
    assert materialization.materialized_source_bytes >= 4800
    wrong_but_parseable_regions = []
    for index in range(4):
        start, end = _lines_of(CORE, f"def helper_{index}", f"def helper_{index + 1}")
        wrong_but_parseable_regions.append(
            SourceRegionPick(
                TARGET,
                f"model-selected helper_{index}",
                "plan_target_selection",
                tuple(range(start, end)),
            )
        )

    refit, report = ptr._refit_visible_materialization(
        materialization,
        root,
        tuple(wrong_but_parseable_regions),
    )

    target = refit.file_map()[TARGET]
    retained_docs = [
        refit.file_map()[path]
        for path in documentation
        if path in refit.file_map() and refit.file_map()[path].content is not None
    ]
    retained_small_source = refit.file_map()["pkg/support.py"]
    assert target.content is not None
    assert retained_docs
    assert refit.materialized_source_bytes >= refit.maximum_total_source_bytes - 400
    assert refit.materialized_source_bytes <= refit.maximum_total_source_bytes
    assert retained_small_source.content == small_source
    assert retained_small_source.truncated is False
    assert retained_small_source.included_source_bytes == len(
        small_source.encode("utf-8")
    )
    assert retained_small_source.version_identity
    assert target.expected is False and target.creation_authorized is False
    target_regions = [entry for entry in report if entry["path"] == TARGET]
    assert len(target_regions) == 4
    assert all(entry["status"] == "complete" for entry in target_regions)
    assert target.content_hash == hashlib.sha256(target.content.encode()).hexdigest()
    assert all(
        item.expected is False and item.creation_authorized is False
        for item in retained_docs
    )
    assert any(
        entry["path"] in documentation and entry["status"] == "truncated"
        for entry in report
    )
    assert any(
        entry["path"] in documentation and entry["status"] == "omitted"
        for entry in report
    )


# --- Repair source consolidation ----------------------------------------------


# --- Full Planning flow (provider seams scripted) ------------------------------


SELECT_REGION = json.dumps(
    {"regions": [{"path": TARGET, "symbol": "Option.help_record"}]}
)
TESTS = "tests/test_core.py"


def test_flow_omitted_record_is_replaced_not_duplicated(tmp_path):
    root = _workspace(tmp_path)
    _, materialization = _filled_materialization(root)
    omitted = sm.MaterializedSourceFile(
        relative_path=TARGET,
        workspace_identity=materialization.workspace_identity,
        content=None,
        content_hash=None,
        version_identity=None,
        status=SOURCE_STATUS_OMITTED,
        truncated=False,
        source_length=None,
        source_length_chars=None,
        included_prompt_length=0,
        omission_reason="maximum_total_source_bytes",
    )
    with_omitted = dataclasses.replace(
        materialization, files=(*materialization.files, omitted)
    )

    result = ground_post_plan_source_materialization(
        _plan(OLD_REF, NEW_REF), project_dir=root, source_materialization=with_omitted
    )

    assert result.ok, result.to_dict()
    paths = [item.relative_path for item in result.materialization.files]
    assert paths.count(TARGET) == 1
    assert result.materialization.file_map()[TARGET].status == SOURCE_STATUS_EXISTING


def test_a_symbol_the_task_names_is_shown_whole_before_other_selections(tmp_path):
    """Selected regions share the budget, but not at the cost of the target."""

    root = _workspace(tmp_path)

    def pick(name, following):
        first, last = _lines_of(CORE, f"def {name}", f"def {following}")
        return SourceRegionPick(
            TARGET, name, sm.REGION_ORIGIN_SEARCH_HIT, tuple(range(first, last))
        )

    others = tuple(pick(f"helper_{i}", f"helper_{i + 1}") for i in range(1, 8))
    target = pick("tail_1", "tail_2")
    materialization = materialize_planner_source_context(
        root,
        task_description="tail_1 returns the wrong value; it works like helper_2.",
        region_picks=(*others, target),
        maximum_total_source_bytes=1500,
    )

    status = {item["label"]: item["status"] for item in materialization.region_report}
    assert status["tail_1"] == "complete"
    assert status["helper_1"] != "complete"
    assert materialization.materialized_source_bytes <= 1500
