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
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.execution.workflow_budget import BudgetOutcome
from app.services.execution.workflow_lifecycle import WorkflowResourceExhausted
from app.services.orchestration.phases import planning_support
from app.services.orchestration.phases import plan_target_refinement as ptr
from app.services.orchestration.phases.planning_flow import execute_planning_phase
from app.services.orchestration.phases.post_plan_source_grounding import (
    FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE,
    POST_PLAN_GROUNDING_CAPACITY_EXCEEDED,
    POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
    ground_post_plan_source_materialization,
)
from app.services.orchestration.planning import repair_prompts
from app.services.orchestration.planning import source_materialization as sm
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.read_only_discovery import (
    DiscoveryObservation,
    SearchHit,
    execute_discovery_request,
    materialize_observation_source_context,
    observation_region_picks,
    parse_discovery_request,
    render_discovery_observation,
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
from app.services.orchestration.types import OrchestrationRunContext
from app.services.orchestration.validation.parsing import extract_structured_text
from app.services.orchestration.validation.validator import ValidatorService
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.observability.planning_provider_evidence import (
    PlanningRepairResponseEvidence,
)
from app.services.session.execution_policy import (
    classify_failure,
    is_celery_retry_exempt_category,
    is_retry_exempt_category,
)
from app.tests.planner_timeout_test_helpers import (
    _patch_planning_flow_external_writes,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")

TARGET = "pkg/core.py"
FILLER = "pkg/filler.py"
REJECTED_AFTER_REPAIR = planning_support.POST_PLAN_GROUNDING_REJECTED_AFTER_REPAIR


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
    rendered = render_discovery_observation(observation, materialization)

    assert [pick.label for pick in picks] == ["Base.help_record"]
    record = materialization.file_map()[TARGET]
    assert OLD_REF in record.content
    assert f"{TARGET}:{line} (shown under CURRENT SOURCE MATERIALIZATION)" in rendered
    assert "if self.is_flag" not in rendered
    # Without the canonical projection the legacy rendering is unchanged.
    assert "if self.is_flag" in render_discovery_observation(observation)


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
    # Hidden evidence never satisfies complete-visible-source (GR2).
    assert not sm.provider_complete_existing_source_available(
        dataclasses.replace(merged, files=(merged.file_map()[TARGET],))
    )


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


def _refine(ctx, retry_state=None):
    retry_state = retry_state or SimpleNamespace(plan_target_selection_used=False)
    report = ptr.refine_plan_target_evidence(
        ctx=ctx,
        retry_state=retry_state,
        planning_timeout_seconds=60,
        emit_phase_event=lambda *args, **kwargs: None,
    )
    return report, retry_state


def test_unique_old_text_is_located_without_a_request(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    _, materialization = _filled_materialization(root)
    calls = _Selection(monkeypatch, "{}")
    # The fenced old text occurs once; only its region was never shown.
    ctx = _refine_ctx(root, materialization, _plan(OLD_REF, NEW_REF))

    report, _ = _refine(ctx)

    assert calls.prompts == [] and report["requests"] == 0
    refined = ctx.planner_source_materialization
    assert OLD_REF in refined.file_map()[TARGET].content
    assert refined.file_map()[TARGET].planning_visible is True
    assert refined.materialized_source_bytes <= MAX_SOURCE_CONTENT_TOTAL_CHARS


def test_one_selection_request_puts_the_selected_region_in_view(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    _, materialization = _filled_materialization(root)
    calls = _Selection(
        monkeypatch,
        json.dumps({"regions": [{"path": TARGET, "symbol": "Option.help_record"}]}),
    )
    ctx = _refine_ctx(root, materialization, _plan(INVENTED_OLD, NEW_REF))

    report, retry_state = _refine(ctx)

    assert len(calls.prompts) == 1 and report["requests"] == 1
    assert calls.metadata[0]["stage"] == "plan_target_selection"
    assert retry_state.plan_target_selection_used is True
    assert report["outline_bytes"] <= ptr.MAX_OUTLINE_BYTES
    assert "- Base (class) lines" in calls.prompts[0]
    assert ": describe, help_record" in calls.prompts[0]
    assert report["resolution"] == [
        {"path": TARGET, "symbol": "Base.help_record", "status": "resolved"}
    ]
    refined = ctx.planner_source_materialization
    record = refined.file_map()[TARGET]
    assert OLD_REF in record.content and record.planning_visible
    assert refined.materialized_source_bytes <= MAX_SOURCE_CONTENT_TOTAL_CHARS
    # Earlier visible source that no longer fits is reported, not dropped silently.
    statuses = {entry["path"]: entry["status"] for entry in refined.region_report}
    assert statuses.get(FILLER) in {None, "displaced", "complete", "truncated"}
    block = refined.to_prompt_block(provider_safe=True)
    assert "Base.help_record lines" in block

    # Non-renewable: a second refinement sends nothing.
    again, _ = _refine(ctx, retry_state)
    assert len(calls.prompts) == 1 and again["requests"] == 0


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


@pytest.mark.parametrize(
    "response, outcome",
    [
        ("not json", "selection_response_malformed"),
        (json.dumps({"regions": [{"path": TARGET}]}), "selection_response_malformed"),
        (json.dumps({"regions": [], "extra": 1}), "selection_response_malformed"),
        (
            json.dumps({"regions": [{"path": "pkg/other.py", "symbol": "x"}]}),
            "selection_path_not_offered",
        ),
        (
            json.dumps(
                {"regions": [{"path": TARGET, "symbol": f"s{i}"} for i in range(5)]}
            ),
            "selection_too_many_regions",
        ),
    ],
)
def test_invalid_selection_responses_change_nothing(
    tmp_path, monkeypatch, response, outcome
):
    root = _workspace(tmp_path)
    _, materialization = _filled_materialization(root)
    _Selection(monkeypatch, response)
    ctx = _refine_ctx(root, materialization, _plan(INVENTED_OLD, NEW_REF))

    report, _ = _refine(ctx)

    assert report["selection"] == outcome
    assert report["outcome"] == "no_target_region_resolved"
    assert ctx.planner_source_materialization is materialization


def test_unknown_symbol_unsupported_language_and_too_many_targets(
    tmp_path, monkeypatch
):
    root = _workspace(tmp_path)
    (root / "pkg/view.js").write_text("function view() { return 1 }\n" * 90, "utf-8")
    _, materialization = _filled_materialization(root)

    _Selection(
        monkeypatch, json.dumps({"regions": [{"path": TARGET, "symbol": "nope"}]})
    )
    report, _ = _refine(
        _refine_ctx(root, materialization, _plan(INVENTED_OLD, NEW_REF))
    )
    assert report["resolution"] == [
        {"path": TARGET, "symbol": "nope", "status": "symbol_unknown"}
    ]

    js_plan = _plan(INVENTED_OLD, NEW_REF)
    js_plan[0]["ops"][0]["path"] = "pkg/view.js"
    calls = _Selection(monkeypatch, "{}")
    report, _ = _refine(_refine_ctx(root, materialization, js_plan))
    assert calls.prompts == []
    assert report["resolution"] == [
        {"path": "pkg/view.js", "status": "structural_selection_unsupported"}
    ]

    many = _plan(INVENTED_OLD, NEW_REF)
    for path in ("pkg/a.py", "pkg/b.py"):
        (root / path).write_text("def a():\n    return 1\n", "utf-8")
        many[0]["ops"].append(
            {"op": "replace_in_file", "path": path, "old": "x", "new": "y"}
        )
    report, _ = _refine(_refine_ctx(root, materialization, many))
    assert report == report | {"outcome": "too_many_targets", "requests": 0}


def test_small_target_is_shown_whole_without_a_request(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    source = "function view() { return 1 }\n"
    (root / "pkg/view.js").write_text(source, "utf-8")
    _, materialization = _filled_materialization(root)
    plan = _plan(INVENTED_OLD, NEW_REF)
    plan[0]["ops"][0]["path"] = "pkg/view.js"
    calls = _Selection(monkeypatch, "{}")
    ctx = _refine_ctx(root, materialization, plan)

    report, _ = _refine(ctx)

    assert calls.prompts == [] and report["requests"] == 0
    assert report["outcome"] == "target_evidence_visible"
    record = ctx.planner_source_materialization.file_map()["pkg/view.js"]
    assert record.planning_visible and source.strip() in record.content


def test_outline_is_bounded_with_truthful_omission():
    raw = "".join(
        f"def function_number_{i:04d}(value):\n    return value\n" for i in range(400)
    )

    outline, meta = ptr.build_selection_outline({"pkg/many.py": raw.encode()})

    assert meta["outline_bytes"] <= ptr.MAX_OUTLINE_BYTES
    assert meta["symbols_omitted"] > 0
    assert f"outline truncated: {meta['symbols_omitted']} symbols not shown" in outline


# --- Repair source consolidation ----------------------------------------------


def test_repair_builder_uses_the_canonical_materialization(tmp_path, monkeypatch):
    root = _workspace(tmp_path)
    _, materialization = _filled_materialization(root)

    def refuse(*args, **kwargs):
        raise AssertionError("repair builder re-materialized source")

    monkeypatch.setattr(repair_prompts, "materialize_planner_source_context", refuse)
    built = repair_prompts.build_planning_repair_prompt_with_metadata(
        TASK,
        json.dumps(_plan(INVENTED_OLD, NEW_REF)),
        root,
        rejection_reasons=["plan_target_ungroundable"],
        source_materialization=materialization,
    )

    metadata = built.metadata["planner_source_materialization"]
    assert metadata["role"] == "planning_attempt_materialization"
    assert built.prompt.count("## CURRENT SOURCE MATERIALIZATION") == 1


# --- Full Planning flow (provider seams scripted) ------------------------------


class _Calls:
    def __init__(self):
        self.discovery = 0
        self.selection = 0
        self.planning = 0
        self.repair_prompts: list[str] = []


def _install(monkeypatch, calls, initial, repaired, selection):
    async def lock(cls, runtime_service, prompt, **kwargs):
        metadata = kwargs.get("diagnostic_metadata") or {}
        if metadata.get("stage") == "plan_target_selection":
            calls.selection += 1
            return {"status": "completed", "output": selection}
        if kwargs.get("diagnostic_label") == "PLANNING_DISCOVERY":
            calls.discovery += 1
            return {
                "status": "completed",
                "output": json.dumps({"action": "read_file", "path": FILLER}),
            }
        calls.planning += 1
        return {"status": "completed", "output": json.dumps(initial)}

    async def repair(runtime_service, repair_prompt, repair_timeout, **kwargs):
        calls.repair_prompts.append(repair_prompt)
        return {"status": "completed", "output": json.dumps(repaired)}

    monkeypatch.setattr(
        PlannerService, "_execute_task_with_planning_lock", classmethod(lock)
    )
    monkeypatch.setattr(PlannerService, "_invoke_repair_prompt", staticmethod(repair))


@pytest.fixture
def _flow(monkeypatch):
    _patch_planning_flow_external_writes(monkeypatch)
    monkeypatch.setattr(
        "app.services.orchestration.phases.planning_flow._build_reasoning_artifact",
        lambda *args, **kwargs: {
            "intent": "Correct the flag help",
            "workspace_facts": [],
            "planned_actions": [],
            "verification_plan": ["Compile the module"],
        },
    )
    monkeypatch.setattr(
        ValidatorService,
        "validate_reasoning_artifact",
        staticmethod(
            lambda *args, **kwargs: type(
                "Verdict", (), {"accepted": True, "status": "accepted", "reasons": []}
            )()
        ),
    )
    monkeypatch.setattr(
        repair_prompts.settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 32768
    )


class _WorkspaceViolation(Exception):
    pass


def _run(tmp_path, monkeypatch, initial, repaired, selection="{}"):
    root = _workspace(tmp_path)
    calls = _Calls()
    _install(monkeypatch, calls, initial, repaired, selection)
    terminal = []
    original = planning_support._finalize_planning_terminal_failure

    def record(**kwargs):
        terminal.append(kwargs)
        return original(**kwargs)

    for owner in ("planning_support", "planning_operation_repair_control"):
        monkeypatch.setattr(
            f"app.services.orchestration.phases.{owner}."
            "_finalize_planning_terminal_failure",
            record,
        )
    state = MagicMock()
    state.project_dir = root
    state.project_context = ""
    state.plan = []
    state.current_step_index = 0
    state.reasoning_artifact = None

    class Runtime:
        def get_backend_metadata(self):
            return {}

    task = MagicMock()
    task.title = "Correct the flag help"
    task.description = TASK
    ctx = OrchestrationRunContext(
        db=MagicMock(),
        session=MagicMock(),
        project=MagicMock(),
        task=task,
        session_task_link=MagicMock(),
        session_id=1414,
        task_id=1414,
        prompt=TASK,
        timeout_seconds=300,
        execution_profile="full_lifecycle",
        validation_profile="standard",
        runs_in_canonical_baseline=False,
        orchestration_state=state,
        runtime_service=Runtime(),
        task_service=MagicMock(),
        logger=logging.getLogger("test.core14"),
        emit_live=lambda *args, **kwargs: None,
        error_handler=MagicMock(),
    )
    ctx.error_handler.attempt_json_parsing = lambda output, **kwargs: (
        True,
        json.loads(output),
        "json",
    )
    result = execute_planning_phase(
        ctx=ctx,
        workspace_review={"has_existing_files": True},
        extract_structured_text=extract_structured_text,
        extract_plan_steps=lambda value: value if isinstance(value, list) else None,
        looks_like_truncated_multistep_plan=lambda text, plan: False,
        normalize_plan_with_live_logging=lambda *args, **kwargs: args[3],
        workspace_violation_error_cls=_WorkspaceViolation,
    )
    return root, ctx, calls, terminal, result


def test_flow_a_correct_plan_needs_zero_added_requests(tmp_path, monkeypatch, _flow):
    plan = _plan(OLD_REF, NEW_REF)
    root, ctx, calls, terminal, result = _run(tmp_path, monkeypatch, plan, plan)

    assert result == {"status": "completed"}, terminal
    assert (calls.selection, len(calls.repair_prompts)) == (0, 0)
    assert calls.planning == 1
    assert (root / TARGET).read_text(encoding="utf-8") == CORE


SELECT_REGION = json.dumps(
    {"regions": [{"path": TARGET, "symbol": "Option.help_record"}]}
)
TESTS = "tests/test_core.py"


def _plan_with_test(old: str) -> list[dict]:
    """The source fix plus a generated test appended to an unseen file."""

    return [
        *_plan(old, NEW_REF),
        {
            "step_number": 2,
            "description": "Cover the flag help",
            "commands": [],
            "verification": f"python -m pytest -q {TESTS}",
            "rollback": None,
            "expected_files": [TESTS],
            "ops": [
                {
                    "op": "append_file",
                    "path": TESTS,
                    "content": "\n\ndef test_last():\n"
                    "    assert Option(['a', 'b']).help_record(None) == 'b'\n",
                }
            ],
        },
    ]


def _repairs(old: str, **identity) -> dict:
    operation = {"op": "replace_in_file", "path": TARGET, "old": old, "new": NEW_REF}
    return {
        "repairs": [
            {
                "step_number": 1,
                "operation_index": 1,
                "replacement_operation": operation,
                **identity,
            }
        ]
    }


@pytest.fixture
def _existing_tests(monkeypatch):
    original = _workspace

    def workspace(root):
        root = original(root)
        (root / "tests").mkdir()
        (root / TESTS).write_text(
            "from pkg.core import Option\n\n\ndef test_opts():\n"
            "    assert Option(['a']).opts == ['a']\n",
            encoding="utf-8",
        )
        return root

    monkeypatch.setitem(globals(), "_workspace", workspace)


def test_flow_b_grounding_failure_corrects_one_operation_and_keeps_the_rest(
    tmp_path, monkeypatch, _flow, _existing_tests
):
    initial = _plan_with_test(INVENTED_OLD)
    full_repairs = []
    monkeypatch.setattr(
        PlannerService,
        "repair_output",
        classmethod(lambda cls, **kwargs: full_repairs.append(kwargs)),
    )
    root, ctx, calls, terminal, result = _run(
        tmp_path, monkeypatch, initial, _repairs(OLD_REF), SELECT_REGION
    )

    assert result == {"status": "completed"}, terminal
    assert (calls.selection, len(calls.repair_prompts)) == (1, 1)
    assert full_repairs == []
    plan = ctx.orchestration_state.plan
    assert plan[0]["ops"] == _plan(OLD_REF, NEW_REF)[0]["ops"]
    assert plan[1]["ops"] == initial[1]["ops"]
    assert plan[1]["verification"] == initial[1]["verification"]
    # The one request shows the Task, the acquired source and the kept test.
    envelope = json.loads(calls.repair_prompts[0])
    (rejected,) = envelope["rejected_operations"]
    assert envelope["task"].startswith(TASK)
    assert OLD_REF in rejected["source_evidence"]["content"]
    assert envelope["preserved_plan"][1]["ops"] == initial[1]["ops"]
    assert "INVENTED" not in json.dumps(rejected) and INVENTED_OLD not in (
        json.dumps(rejected)
    )
    # Newly shown source grants no authority of its own.
    assert not ctx.planner_source_materialization.file_map()[TARGET].expected


@pytest.mark.parametrize(
    "answer",
    [
        _repairs(INVENTED_OLD),  # still not in the source
        _repairs("def tail_3(value):\n"),  # in the file, but never shown
        _repairs("    return value\n"),  # ambiguous
        _repairs(OLD_REF, step_number=2),  # a preserved operation
        _plan(OLD_REF, NEW_REF),  # a regenerated Plan
    ],
)
def test_flow_b_unverified_operation_answer_ends_after_one_request(
    tmp_path, monkeypatch, _flow, _existing_tests, answer
):
    root, ctx, calls, terminal, result = _run(
        tmp_path, monkeypatch, _plan_with_test(INVENTED_OLD), answer, SELECT_REGION
    )

    assert result == {"status": "failed", "reason": "planning_operation_repair_failed"}
    assert (calls.selection, len(calls.repair_prompts)) == (1, 1)
    category = classify_failure(
        f"{result['reason']}: {terminal[0]['failure_reason']}",
        "",
        {"failure_phase": "execution"},
    )
    assert is_retry_exempt_category(category)
    assert (root / TARGET).read_text(encoding="utf-8") == CORE


@pytest.mark.parametrize("raised", [True, False])
def test_flow_b_provider_failure_is_not_a_rejected_repair_answer(
    tmp_path, monkeypatch, _flow, raised
):
    """The provider's own error is reported, and no other request follows."""

    requests = []

    def unavailable(cls, **kwargs):
        requests.append(kwargs)
        if raised:
            raise RuntimeError("PROVIDER_REQUEST_BUDGET_EXHAUSTED")
        return {"status": "failed", "error": "PROVIDER_REQUEST_BUDGET_EXHAUSTED"}

    monkeypatch.setattr(PlannerService, "repair_operations", classmethod(unavailable))
    root, ctx, calls, terminal, result = _run(
        tmp_path, monkeypatch, _plan(INVENTED_OLD, NEW_REF), [], SELECT_REGION
    )

    assert result["status"] == "failed"
    assert result["reason"] != "planning_operation_repair_failed"
    assert "PROVIDER_REQUEST_BUDGET_EXHAUSTED" in ctx.orchestration_state.abort_reason
    assert len(requests) == 1 and calls.repair_prompts == []


def test_flow_b_a_spent_request_budget_keeps_its_own_category(
    tmp_path, monkeypatch, _flow
):
    """As a parse error it would be retried, although no request is left."""

    def refused(cls, **kwargs):
        raise WorkflowResourceExhausted(
            BudgetOutcome.PROVIDER_REQUEST_BUDGET_EXHAUSTED,
            stage="planning_repair",
            runtime_role="repair",
        )

    monkeypatch.setattr(PlannerService, "repair_operations", classmethod(refused))
    *_, result = _run(
        tmp_path, monkeypatch, _plan(INVENTED_OLD, NEW_REF), [], SELECT_REGION
    )
    assert result["failure_category"] == "resource_exhaustion"
    assert is_celery_retry_exempt_category(
        classify_failure(
            result["reason"], "", {"failure_category": "resource_exhaustion"}
        )
    )


def test_flow_c_a_plan_with_another_defect_still_gets_the_full_repair(
    tmp_path, monkeypatch, _flow
):
    initial = _plan(INVENTED_OLD, NEW_REF)
    initial[0]["verification"] = "echo ok"
    root, ctx, calls, terminal, result = _run(
        tmp_path, monkeypatch, initial, _plan(OLD_REF, NEW_REF), SELECT_REGION
    )

    assert result == {"status": "completed"}, terminal
    assert (calls.selection, len(calls.repair_prompts)) == (1, 1)
    assert "rejected_operations" not in calls.repair_prompts[0]
    assert OLD_REF in calls.repair_prompts[0]


def test_flow_d_repeated_invented_text_terminates_after_one_repair(
    tmp_path, monkeypatch, _flow
):
    invented = _plan(INVENTED_OLD, NEW_REF)
    root, ctx, calls, terminal, result = _run(
        tmp_path, monkeypatch, invented, invented, "not json"
    )

    assert result == {"status": "failed", "reason": REJECTED_AFTER_REPAIR}
    assert calls.selection == 1 and len(calls.repair_prompts) == 1
    assert [call["failure_type"] for call in terminal] == [REJECTED_AFTER_REPAIR]
    assert POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE in terminal[0]["failure_reason"]
    category = classify_failure(
        terminal[0]["failure_reason"] + " " + REJECTED_AFTER_REPAIR,
        "",
        {"failure_phase": "execution"},
    )
    assert is_retry_exempt_category(category)
    assert (root / TARGET).read_text(encoding="utf-8") == CORE


def test_flow_e_unseen_whole_file_rewrite_keeps_the_correct_operation(
    tmp_path, monkeypatch, _flow
):
    """The ARCH-11 loss: full Repair regenerated a correct unaffected edit."""

    units, labels = "pkg/units.py", "pkg/labels.py"
    old_units = "FACTOR = 1\n\n\ndef convert(amount):\n    return amount\n"
    original = _workspace

    def workspace(root):
        root = original(root)
        (root / units).write_text(old_units, encoding="utf-8")
        (root / labels).write_text(
            "from pkg.units import convert\n\n\ndef label(amount):\n"
            "    return str(convert(amount))\n",
            encoding="utf-8",
        )
        return root

    monkeypatch.setitem(globals(), "_workspace", workspace)
    # Discovery's one read already shows the filler; both targets are unseen.
    monkeypatch.setitem(globals(), "FILLER", "pkg/__init__.py")

    def step(number, path, operation):
        return {
            "step_number": number,
            "description": f"Correct {path}",
            "commands": [],
            "verification": f"python -m py_compile {path}",
            "rollback": None,
            "expected_files": [path],
            "ops": [{"path": path, **operation}],
        }

    rewritten = old_units.replace("return amount", "return amount * FACTOR")
    label = (
        "from pkg.units import convert\n\n\ndef label(amount):\n"
        "    return f'{convert(amount)} g'\n"
    )
    initial = [
        step(
            1,
            units,
            {
                "op": "replace_in_file",
                "old": "    return amount\n",
                "new": "    return amount * FACTOR\n",
            },
        ),
        step(
            2,
            labels,
            {"op": "write_file", "content": "def label(amount):\n    return 'g'\n"},
        ),
    ]
    answer = {
        "repairs": [
            {
                "step_number": 2,
                "operation_index": 1,
                "replacement_operation": {
                    "op": "write_file",
                    "path": labels,
                    "content": label,
                },
            }
        ]
    }
    root, ctx, calls, terminal, result = _run(tmp_path, monkeypatch, initial, answer)

    assert result == {"status": "completed"}, terminal
    assert len(calls.repair_prompts) == 1
    plan = ctx.orchestration_state.plan
    assert plan[0] == initial[0]
    assert plan[1]["ops"][0]["content"] == label
    (rejected,) = json.loads(calls.repair_prompts[0])["rejected_operations"]
    assert rejected["identity"]["relative_path"] == labels
    assert "from pkg.units import convert" in rejected["source_evidence"]["content"]
    assert "anchor_id" not in json.loads(calls.repair_prompts[0])["instruction"]
    assert rewritten not in calls.repair_prompts[0]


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


def test_opt_in_target_selection_uses_private_provider_capture_without_raw_duplicate(
    tmp_path, monkeypatch
):
    evidence_path = tmp_path / "planning-evidence" / "selection" / "provider.json"
    evidence = PlanningRepairResponseEvidence(
        evidence_path,
        correlation_id="selection-call",
        backend="openai_chat_completions",
        model="synthetic-model",
        role="planning",
        endpoint="http://provider.test/v1/chat/completions",
        logical_timeout_seconds=30,
        transport_timeout_seconds=30,
        capture_scope="planning_generation",
    )
    evidence.start(
        prompt="synthetic selection prompt",
        payload_keys=["model", "messages"],
        wire_payload={
            "model": "synthetic-model",
            "messages": [{"role": "user", "content": "synthetic"}],
        },
        identity={
            "project_id": 1,
            "task_id": 2,
            "session_id": 3,
            "task_execution_id": 4,
            "attempt": 1,
            "stage": "plan_target_selection",
        },
    )
    evidence.complete()
    discovery_capture_path = tmp_path / "discovery" / "raw.json"
    seen = {}

    async def lock(cls, runtime_service, prompt, **kwargs):
        seen.update(kwargs)
        return {
            "status": "completed",
            "output": json.dumps(
                {"regions": [{"path": TARGET, "symbol": "Option.help_record"}]}
            ),
            "diagnostics": {"provider_response_evidence": {"path": str(evidence_path)}},
        }

    monkeypatch.setattr(
        ptr.settings, "PLANNING_PROVIDER_RESPONSE_EVIDENCE_CAPTURE", True
    )
    monkeypatch.setattr(
        ptr, "_default_discovery_capture_path", lambda _ctx: discovery_capture_path
    )
    monkeypatch.setattr(
        PlannerService,
        "planning_generation_invocation_options",
        staticmethod(
            lambda _runtime: RuntimeInvocationOptions(
                provider_response_evidence_path=str(evidence_path),
                provider_response_evidence_correlation_id="selection-call",
            )
        ),
    )
    monkeypatch.setattr(
        PlannerService, "_execute_task_with_planning_lock", classmethod(lock)
    )

    ctx = _refine_ctx(tmp_path, SimpleNamespace(files=(), file_map=lambda: {}), [])
    text, failure, returned_path = ptr._request_selection(ctx, "synthetic prompt", 30)
    selected, parse_failure = ptr.parse_selection_response(text, {TARGET})
    ptr._record_selection_parse_evidence(
        returned_path,
        status="accepted" if parse_failure is None else "rejected",
        reason=parse_failure,
        selected=selected,
        output=text,
    )

    document = PlanningRepairResponseEvidence.load(evidence_path).document
    assert failure is None and parse_failure is None
    assert returned_path == str(evidence_path)
    assert seen["diagnostic_metadata"]["stage"] == "plan_target_selection"
    assert "invocation_options" in seen
    assert not discovery_capture_path.exists()
    assert document["stage_outcomes"]["target_selection_parse"]["status"] == "accepted"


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
