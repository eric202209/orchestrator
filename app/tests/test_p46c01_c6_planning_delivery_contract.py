"""P46C-01-C6: Planning output budget, truncation, edit targets and breaker admission.

Wire facts use the production adapter with a recorded transport.  Lifecycle
facts use the C3 harness: canonical Task API dispatch and the production Worker,
Planning, Validator, execution and completion.  Provider responses are scripted;
the truncated Plan is synthetic because the TE 415 response was not retained.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.models import (
    Project,
    Session as SessionModel,
    TaskCheckpoint,
    TaskExecution,
    TaskExecutionChangeSet,
    TaskStatus,
)
from app.services.agents.agent_runtime import BackendRole
from app.services.orchestration.phases.planning_support import MAX_PLANNING_RETRIES
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.read_only_discovery import (
    DISCOVERY_ADMISSION_REQUIRED,
    DISCOVERY_ADMISSION_SKIPPED,
    assess_discovery_admission,
)
from app.services.orchestration.planning.repair_prompts import (
    build_planning_repair_prompt_with_metadata,
)
from app.services.orchestration.planning.semantic_target_inventory import (
    SemanticTargetContractError,
    build_semantic_target_inventory,
    normalize_provider_semantic_intents,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
    provider_planning_contract_capabilities,
)
from app.services.orchestration.validation.parsing import parse_planning_json_document
from app.tasks import worker
from app.tests import test_p42v17g_discovery_generation_contract as discovery
from app.tests import test_p46c01_c3_planning_circuit_breaker as c3
from app.tests import test_phase34pgr1_planning_generation_contract as wire
from app.tests.test_p41_product_03_maintenance_e2e import (
    BUGGY_LINE,
    CORRECT_FIX,
    SLUG_SOURCE,
    _maintenance_plan,
)

product = c3.product

# More characters than 2048 output tokens held in TE 415 (6082 characters).
LARGE_TEST = "\n\ndef test_slugify_many_titles():\n" + "".join(
    f'    assert slugify("Title number {index}!") == "title-number-{index}"\n'
    for index in range(200)
)


def _plan(new: str = CORRECT_FIX, *, large: bool = False) -> str:
    plan = _maintenance_plan(new)
    if large:
        plan[1]["ops"][0]["content"] += LARGE_TEST
    return json.dumps(plan)


TRUNCATED = _plan(large=True)[:6082]
INVALID_SYNTAX = _plan("    return def re.sub(\n")
INVALID_SHELL = _plan().replace(
    '"commands": ["python3 -m pytest -q tests"]',
    '"commands": ["python3 -m pytest -q \'tests"]',
)


class _Scripted(c3._Provider):
    """Planning and Planning Repair consume one scripted response per request."""

    def __init__(self, calls: list, script: list) -> None:
        super().__init__(_maintenance_plan(CORRECT_FIX), "plan", calls)
        self.script = script

    def _next(self) -> dict[str, Any]:
        item = self.script.pop(0)
        text, finish = item if isinstance(item, tuple) else (item, "stop")
        return {
            "status": "completed",
            "output": text,
            "diagnostics": {"finish_reason": finish},
        }

    async def execute_task(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        result = await super().execute_task(prompt, **kwargs)
        if self.script and self.calls[-1]["kind"] == "planner_or_execution_reasoning":
            return self._next()
        return result

    async def invoke_prompt(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        if kwargs.get("session_prefix") == "planning-repair":
            self.calls.append({"kind": "planning_repair", "prompt": prompt, **kwargs})
            return self._next()
        return await super().invoke_prompt(prompt, **kwargs)


@pytest.fixture
def scripted(product, monkeypatch):
    def run(*script: Any, **body: Any):
        pending = list(script)
        with monkeypatch.context() as patch:
            patch.setattr(
                worker,
                "create_agent_runtime",
                lambda *a, **k: _Scripted(product.calls, pending),
            )
            attempt = product.attempt(**body)
        attempt.repairs = attempt.calls.count("planning_repair")
        attempt.unused = len(pending)
        return attempt

    return run


def _persist_failures(product, count: int) -> None:
    for _ in range(count):
        assert product.attempt("no_plan").status == TaskStatus.FAILED


def _breaker(attempt) -> dict[str, Any] | None:
    return next(
        (
            row
            for row in attempt.metadata
            if str(row.get("reason", "")).startswith("planning_circuit_breaker_opened")
        ),
        None,
    )


# --- Output budget --------------------------------------------------------


def _send(runtime, **options: Any) -> Any:
    return asyncio.run(
        PlannerService._execute_task_with_planning_lock(
            runtime,
            "Return a JSON plan array.",
            timeout_seconds=240,
            diagnostic_label="PLANNING",
            diagnostic_metadata={"planning_attempt": "initial"},
            **options,
        )
    )


@pytest.mark.parametrize("schema_mode", [False, True])
def test_canonical_planning_request_carries_the_authorized_budget(
    db_session, monkeypatch, schema_mode
):
    wire._planning_endpoint_configured(monkeypatch)
    monkeypatch.setattr(wire.settings, "PLANNING_JSON_SCHEMA_MODE_ENABLED", schema_mode)
    captured = wire._capture_dispatch(monkeypatch)
    runtime = wire._runtime(db_session, BackendRole.PLANNING)

    _send(runtime, **PlannerService.planning_generation_kwargs(runtime))

    assert captured["json"]["max_tokens"] == 4096
    assert ("response_format" in captured["json"]) is schema_mode


def test_discovery_request_keeps_its_budget(db_session, monkeypatch, tmp_path):
    discovery._settings(monkeypatch, tmp_path, l1=False)
    captured = discovery._client(monkeypatch, content='{"action":"stop"}')
    discovery.run_discovery_stage(
        ctx=discovery._ctx(tmp_path, discovery._runtime(db_session, l1=False)),
        planning_timeout_seconds=120,
        extract_structured_text=str,
        planner_service=PlannerService,
        emit_phase_event=lambda *args, **kwargs: None,
    )

    assert captured["json"]["max_tokens"] == 2048


def test_planning_repair_request_keeps_its_budget(product, scripted):
    attempt = scripted(INVALID_SYNTAX, _plan())

    assert attempt.status == TaskStatus.DONE
    (repair,) = [c for c in product.calls if c["kind"] == "planning_repair"]
    assert repair["invocation_options"].max_output_tokens == 2048


# --- Truncated responses --------------------------------------------------


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_adapter_reports_the_provider_finish_reason(db_session, monkeypatch, finish):
    wire._planning_endpoint_configured(monkeypatch)
    wire._capture_dispatch(monkeypatch)
    client = wire.openai_chat_adapter.httpx.AsyncClient
    post = client.post

    async def finishing(self, *args, **kwargs):
        response = await post(self, *args, **kwargs)
        body = response.json()
        body["choices"][0]["finish_reason"] = finish
        return SimpleNamespace(
            status_code=200,
            headers={},
            content=b"{}",
            json=lambda: body,
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr(client, "post", finishing)
    runtime = wire._runtime(db_session, BackendRole.PLANNING)

    result = _send(runtime, **PlannerService.planning_generation_kwargs(runtime))

    assert result["diagnostics"]["finish_reason"] == finish
    assert PlannerService.response_was_length_limited(result) is (finish == "length")


def test_length_limited_plan_is_never_accepted_and_repair_is_told_why(
    product, scripted
):
    """Even a response that happens to parse is incomplete when cut by the limit."""

    attempt = scripted((_plan(), "length"), _plan())

    assert attempt.status == TaskStatus.DONE
    assert attempt.repairs == 1
    (repair,) = [c for c in product.calls if c["kind"] == "planning_repair"]
    assert "Output was cut off mid-stream" in repair["prompt"]
    parse = [r for r in attempt.metadata if "parse_status" in r]
    assert [row["parse_status"] for row in parse] == ["rejected", "accepted"]
    assert parse[0]["parse_failure_category"] == "provider_output_length_limited"


def test_incomplete_json_without_finish_metadata_is_rejected(scripted):
    attempt = scripted((TRUNCATED, None), (TRUNCATED, None))

    assert attempt.status == TaskStatus.FAILED
    assert not c3._reached_execution(attempt)
    parse = [r for r in attempt.metadata if "parse_status" in r]
    assert parse[0]["parse_failure_category"] == "truncated_json"


def test_length_limited_repair_is_rejected_with_its_real_reason(scripted):
    attempt = scripted(INVALID_SYNTAX, (_plan(), "length"))

    assert attempt.status == TaskStatus.FAILED
    assert not c3._reached_execution(attempt)
    reasons = [r["contract_reason"] for r in attempt.metadata if "contract_reason" in r]
    assert reasons == [
        "repair response reached the provider output limit; expected a complete "
        "JSON array"
    ]


# --- Edit targets ---------------------------------------------------------

TALLY = (
    "def tally_votes(ballots):\n"
    '    """Count ballots."""\n'
    "    total = 0\n"
    "    for ballot in ballots:\n"
    "        total += 1\n"
    '    return {"mode_name": total}\n'
)
TASK = "Fix a counting bug (`tally_votes` in `votes/tally.py`)."


def _materialize(root, task: str, source: str = TALLY, path: str = "votes/tally.py"):
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")
    materialization = materialize_planner_source_context(
        root, task_description=task, expected_paths=[path]
    )
    (record,) = [f for f in materialization.files if f.relative_path == path]
    return materialization, record


def test_quoted_identifier_locates_source_but_is_not_a_replacement_region(tmp_path):
    materialization, record = _materialize(tmp_path, TASK)

    # Locator evidence is unchanged.
    assert (record.target_hint, record.target_hint_type) == (
        "tally_votes",
        "quoted_snippet",
    )
    assert record.target_match_count == 1 and record.target_included
    assert "def tally_votes" in record.content
    # It is not offered as an edit target, initially or to Planning Repair.
    inventory = build_semantic_target_inventory(materialization)
    assert inventory.handles == ()
    assert provider_planning_contract_capabilities(materialization) == (False, True)
    block = materialization.to_prompt_block(provider_safe=True)
    assert "target_id:" not in block
    assert "Legacy replace_in_file may use exact old/new" in block
    repair = build_planning_repair_prompt_with_metadata(
        TASK,
        "[]",
        tmp_path,
        guidance_block=block,
    ).prompt
    assert "target_region_text:" not in repair
    # A remembered handle cannot be used either.
    with pytest.raises(SemanticTargetContractError) as refused:
        normalize_provider_semantic_intents(
            [
                {
                    "ops": [
                        {
                            "op": "replace_in_file",
                            "path": "votes/tally.py",
                            "target_id": "tgt_b422c1f896f0322ba6306964",
                            "new": "    for ballot in ballots:\n",
                        }
                    ]
                }
            ],
            inventory=inventory,
            project_dir=tmp_path,
            source_materialization=materialization,
        )
    assert refused.value.code == "unknown_target_id"


def test_quoted_identifier_still_satisfies_discovery_admission(tmp_path):
    """A located name needs no extra Discovery request just because it is a locator."""

    materialization, _ = _materialize(tmp_path, TASK)
    admission = assess_discovery_admission(
        prompt=TASK, planner_contract=None, materialization=materialization
    )

    assert admission.status == DISCOVERY_ADMISSION_SKIPPED, admission

    # A definition hint was already a locator; its admission is unchanged.
    definition = "Fix the function tally_votes in votes/tally.py."
    materialization, record = _materialize(tmp_path, definition)
    assert record.target_hint_type == "symbol"
    assert record.target_region_eligibility_reason is None
    admission = assess_discovery_admission(
        prompt=definition, planner_contract=None, materialization=materialization
    )
    assert admission.status == DISCOVERY_ADMISSION_REQUIRED


@pytest.mark.parametrize(
    ("quoted", "region"),
    [
        ("total += 1", "total += 1"),
        ("for ballot in ballots:", None),
        ("tally_votes(ballots)", "tally_votes(ballots)"),
        # An identifier-shaped string value is data, not a code name.
        ("mode_name", "mode_name"),
    ],
)
def test_quoted_code_and_literal_regions_stay_available(tmp_path, quoted, region):
    materialization, _ = _materialize(
        tmp_path, f"In votes/tally.py change `{quoted}` as described."
    )
    handles = build_semantic_target_inventory(materialization).handles

    assert [handle.region_text for handle in handles] == ([region] if region else [])


# --- Circuit breaker admission --------------------------------------------


def test_te415_sequence_does_not_send_the_repair_the_breaker_would_discard(
    product, scripted
):
    """One persisted failure, a truncated Plan and one invalid repair."""

    _persist_failures(product, 1)

    attempt = scripted((TRUNCATED, "length"), INVALID_SYNTAX, _plan())

    assert attempt.repairs == 1
    assert attempt.unused == 1
    assert attempt.status == TaskStatus.FAILED
    breaker = _breaker(attempt)
    assert breaker["reason"] == c3.REFUSED
    assert (breaker["persisted_failures"], breaker["consecutive_failures"]) == (1, 2)
    assert attempt.retries == []
    assert "residual_reasoning" not in attempt.calls
    assert product.count(attempt.session_id) == 2


def test_eligible_repair_response_is_still_processed(product, scripted):
    _persist_failures(product, 1)

    attempt = scripted((TRUNCATED, "length"), _plan())

    assert attempt.repairs == 1
    assert _breaker(attempt) is None
    assert attempt.status == TaskStatus.DONE


@pytest.mark.parametrize(
    ("persisted", "plans", "repairs"), [(0, 1, 2), (1, 1, 1), (2, 1, 0), (3, 0, 0)]
)
def test_admission_is_consistent_for_every_persisted_count(
    product, scripted, persisted, plans, repairs
):
    _persist_failures(product, persisted)

    # Each response fails differently, so only the breaker ends the run.
    attempt = scripted((TRUNCATED, "length"), INVALID_SYNTAX, INVALID_SHELL, _plan())

    assert attempt.status == TaskStatus.FAILED
    assert _breaker(attempt)["total_failures"] == MAX_PLANNING_RETRIES
    assert attempt.calls.count("planner_or_execution_reasoning") == plans
    assert attempt.repairs == repairs
    assert attempt.retries == []
    assert "residual_reasoning" not in attempt.calls


def test_non_planning_history_does_not_limit_repairs(product, scripted):
    for _ in range(2):
        assert c3._reached_execution(product.candidate_rejected())

    attempt = scripted((TRUNCATED, "length"), INVALID_SYNTAX, _plan())

    assert attempt.repairs == 2
    assert attempt.status == TaskStatus.DONE


# --- Integrated lifecycle and the new-Session operation ---------------------


def _rows(db, model, **where):
    db.expire_all()
    return [
        {column.name: getattr(row, column.name) for column in model.__table__.columns}
        for row in db.query(model).filter_by(**where).order_by(model.id)
    ]


def test_large_plan_is_delivered_in_a_new_session_and_history_is_preserved(
    product, scripted
):
    """The public ``create_new_session`` retry is the existing isolated dispatch."""

    _persist_failures(product, 2)
    old = _rows(product.db, TaskExecution)
    old_session = old[0]["session_id"]
    history = {
        model: _rows(product.db, model)
        for model in (TaskExecution, TaskExecutionChangeSet, TaskCheckpoint)
    }
    session_before = _rows(product.db, SessionModel, id=old_session)
    task_before = product.db.get(c3.Task, product.task_id)
    project_id, description = task_before.project_id, task_before.description
    large = _plan(large=True)
    assert len(large) > 2 * 6082
    assert parse_planning_json_document(large).success

    pending = [large]
    product.monkeypatch.setattr(
        worker,
        "create_agent_runtime",
        lambda *a, **k: _Scripted(product.calls, pending),
    )
    queued = product.client.post(
        f"/api/v1/tasks/{product.task_id}/retry",
        json={"execution_scope": "new_session", "create_new_session": True},
    )
    assert queued.status_code == 200, queued.text
    product.deliver()
    product.db.expire_all()
    (execution,) = [
        row
        for row in product.db.query(TaskExecution)
        if row.id not in {item["id"] for item in old}
    ]

    assert execution.session_id != old_session
    assert execution.status == TaskStatus.DONE
    assert product.count(old_session) == 2
    assert product.count(execution.session_id) == 0
    assert not pending
    task = product.db.get(c3.Task, product.task_id)
    assert (task.project_id, task.description) == (project_id, description)
    assert product.db.query(Project).count() == 1

    # Held candidate with its own workspace and authority; baseline untouched.
    change_set = (
        product.db.query(TaskExecutionChangeSet)
        .filter_by(task_execution_id=execution.id)
        .one()
    )
    assert change_set.review_decision["outcome"] == "hold_for_review"
    assert change_set.target_path.endswith(f"/tasks/{project_id}/{execution.id}")
    (authority,) = [
        details["accepted_path_authority"]
        for row in _rows(
            product.db,
            TaskCheckpoint,
            session_id=execution.session_id,
            checkpoint_type="validation_plan",
        )
        if (details := json.loads(row["state_snapshot"])["details"]).get(
            "accepted_path_authority"
        )
    ]
    assert authority["workspace_identity"] == change_set.target_path
    assert (product.workspace / "textkit/slug.py").read_text() == SLUG_SOURCE
    assert BUGGY_LINE in SLUG_SOURCE

    # Every earlier record is byte-identical.
    for model, rows in history.items():
        ids = {row["id"] for row in rows}
        assert [row for row in _rows(product.db, model) if row["id"] in ids] == rows
    assert _rows(product.db, SessionModel, id=old_session) == session_before
