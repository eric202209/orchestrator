"""P49-CORE-06 — minimal information continuity corrections (provider-free).

A. Target Selection forwards Planning's adapter evidence target, so its exact
   request/response is retained by the normal adapter owner when Planning
   evidence capture is enabled (P49-EVAL-05 H lost it).
B. The evidence collector reconciles identity from the producers' existing
   nested fields, paths and filenames (frozen EVAL-05 skeletons).
C. Verification output keeps its exception lines inside the same 4,000
   character budget, so Debug Repair sees them (EVAL-05 H excerpt ended
   before the exception line).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.services.agents.providers import openai_chat_adapter
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.orchestration.phases import plan_target_refinement as ptr
from app.services.orchestration.planning import planner as planner_module
from app.services.orchestration.planning.read_only_discovery import (
    DISCOVERY_MAX_OUTPUT_TOKENS,
)

TARGET = "pkg/mod.py"
SELECTION = json.dumps({"regions": [{"path": TARGET, "symbol": "Thing.run"}]})


class _Response:
    def __init__(self, body):
        self.status_code = 200
        self.headers = {"content-type": "application/json"}
        self.content = json.dumps(body).encode("utf-8")
        self._body = body

    def json(self):
        return self._body

    def raise_for_status(self):
        return None


class _AsyncClient:
    calls: list = []

    def __init__(self, **kwargs):
        self.event_hooks = kwargs.get("event_hooks") or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def post(self, url, *, headers, json):
        self.calls.append({"url": url, "json": json})
        request = httpx.Request("POST", url, headers=headers, json=json)
        for hook in self.event_hooks.get("request", []):
            result = hook(request)
            if asyncio.iscoroutine(result):
                await result
        return _Response(
            {
                "id": "chatcmpl-selection",
                "model": "synthetic-model",
                "choices": [
                    {
                        "message": {"role": "assistant", "content": SELECTION},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 9, "completion_tokens": 5},
            }
        )


@pytest.fixture
def selection_env(tmp_path, monkeypatch):
    _AsyncClient.calls = []
    # Pin a local endpoint: without .env (CI) the base URL defaults to the
    # official OpenAI host, whose payload uses max_completion_tokens.
    monkeypatch.setattr(
        openai_chat_adapter.settings,
        "OPENAI_CHAT_COMPLETIONS_BASE_URL",
        "http://127.0.0.1:9/v1",
    )
    monkeypatch.setattr(
        openai_chat_adapter.httpx, "AsyncClient", lambda **kw: _AsyncClient(**kw)
    )
    monkeypatch.setattr(
        planner_module, "OPENCLAW_PLANNING_LOCK_PATH", tmp_path / "planning.lock"
    )
    evidence_path = tmp_path / "planning-evidence" / "sel" / "provider-response.json"
    monkeypatch.setattr(
        planner_module,
        "planning_response_evidence_target_from_runtime",
        lambda _runtime: (str(evidence_path), "planning-response-sel"),
    )
    discovery_path = tmp_path / "discovery" / "session_1_task_2_execution_3.json"
    monkeypatch.setattr(
        ptr, "_default_discovery_capture_path", lambda _ctx: discovery_path
    )
    runtime = OpenAIChatCompletionsRuntime(None, session_id=None)
    ctx = SimpleNamespace(
        runtime_service=runtime, session_id=1, task_id=2, task_execution_id=3
    )
    return SimpleNamespace(
        ctx=ctx,
        evidence_path=evidence_path,
        discovery_selection_path=discovery_path.with_name(
            discovery_path.stem + f"_{ptr.SELECTION_STAGE}.json"
        ),
    )


def _select(env):
    text, failure, path = ptr._request_selection(env.ctx, "synthetic prompt", 30)
    selected, parse_failure = ptr.parse_selection_response(text, {TARGET})
    ptr._record_selection_parse_evidence(
        path,
        status="accepted" if parse_failure is None else "rejected",
        reason=parse_failure,
        selected=selected,
        output=text,
    )
    return text, failure, path, selected


def test_capture_on_retains_correlated_selection_request_response_and_outcome(
    selection_env, monkeypatch
):
    monkeypatch.setattr(
        ptr.settings, "PLANNING_PROVIDER_RESPONSE_EVIDENCE_CAPTURE", True
    )
    text, failure, path, selected = _select(selection_env)

    assert failure is None and selected == ((TARGET, "Thing.run"),)
    assert path == str(selection_env.evidence_path)
    artifact = json.loads(selection_env.evidence_path.read_text(encoding="utf-8"))
    assert artifact["correlation"]["provider_call_id"] == "planning-response-sel"
    wire = artifact["request"]["wire_payload"]["value"]
    assert wire == _AsyncClient.calls[0]["json"]
    assert artifact["representations"]["assistant_content"]["value"] == SELECTION
    assert artifact["stage_outcomes"]["target_selection_parse"]["status"] == "accepted"
    assert artifact["identity"]["task_execution_id"] == 3
    # The collector counts it as Target Selection, not as Planning.
    assert artifact["identity"]["stage"] == ptr.SELECTION_STAGE
    # No duplicate raw Discovery-style capture.
    assert not selection_env.discovery_selection_path.exists()


def test_capture_off_keeps_discovery_capture_and_identical_provider_request(
    selection_env, monkeypatch
):
    # Target Selection must keep its own token budget when Planning has no
    # optional generation contract to contribute.
    monkeypatch.setattr(
        planner_module.PlannerService,
        "planning_generation_invocation_options",
        staticmethod(lambda _runtime: None),
    )
    monkeypatch.setattr(
        selection_env.ctx.runtime_service,
        "backend_descriptor",
        replace(
            selection_env.ctx.runtime_service.backend_descriptor, name="provider-alias"
        ),
    )
    monkeypatch.setattr(
        ptr.settings, "PLANNING_PROVIDER_RESPONSE_EVIDENCE_CAPTURE", False
    )
    off = _select(selection_env)
    off_request = _AsyncClient.calls[-1]["json"]
    assert off[2] is None
    assert selection_env.discovery_selection_path.exists()
    assert not selection_env.evidence_path.exists()

    monkeypatch.setattr(
        ptr.settings, "PLANNING_PROVIDER_RESPONSE_EVIDENCE_CAPTURE", True
    )
    on = _select(selection_env)
    on_request = _AsyncClient.calls[-1]["json"]

    # Provider-visible request, parse and selection are capture-neutral.
    assert on_request == off_request
    assert on[0] == off[0] and on[1] == off[1] and on[3] == off[3]
    assert off_request["max_tokens"] == DISCOVERY_MAX_OUTPUT_TOKENS


def test_selection_keeps_its_own_contract_not_planning_schema(
    selection_env, monkeypatch
):
    monkeypatch.setattr(
        ptr.settings, "PLANNING_PROVIDER_RESPONSE_EVIDENCE_CAPTURE", True
    )
    monkeypatch.setattr(
        planner_module.settings, "PLANNING_JSON_SCHEMA_MODE_ENABLED", True
    )
    seen = {}
    real = planner_module.PlannerService._execute_task_with_planning_lock

    async def spy(cls, runtime_service, prompt, **kwargs):
        seen.update(kwargs)
        return await real.__func__(cls, runtime_service, prompt, **kwargs)

    monkeypatch.setattr(
        planner_module.PlannerService,
        "_execute_task_with_planning_lock",
        classmethod(spy),
    )
    _select(selection_env)
    options = seen["invocation_options"]
    contract = planner_module.PlannerService.planning_generation_invocation_options(
        selection_env.ctx.runtime_service
    )
    assert contract.response_schema is not None
    assert options.response_schema is None
    assert options.max_output_tokens == DISCOVERY_MAX_OUTPUT_TOKENS
    assert options.reasoning_enabled is contract.reasoning_enabled
    assert options.provider_response_evidence_path == str(selection_env.evidence_path)


# --- B. Collector identity reconciliation -----------------------------------

import argparse  # noqa: E402

from scripts.evals import collect_canonical_evidence as collector  # noqa: E402

FIXTURE = (
    Path(__file__).parent / "fixtures" / "p49_core06" / "eval05_identity_skeletons.json"
)


def _materialize(tmp_path, case, *, mutate=None):
    """Lay the frozen EVAL-05 identity skeletons out in the producers' layout."""

    ident = case["identity"]
    control = tmp_path / "control" / "projects" / str(ident["project_id"])
    events = control / "events"
    events.mkdir(parents=True)
    stem = f"session_{ident['session_id']}_task_{ident['task_id']}"
    (events / f"{stem}.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in case["events"]), encoding="utf-8"
    )
    (events / f"{stem}_state_snapshots.jsonl").write_text(
        json.dumps({"session_id": ident["session_id"], "task_id": ident["task_id"]})
        + "\n",
        encoding="utf-8",
    )
    paths = []
    for artifact in case["artifacts"]:
        artifact = json.loads(json.dumps(artifact))
        if mutate:
            mutate(artifact)
        path = control / artifact["relpath"]
        path.parent.mkdir(parents=True, exist_ok=True)
        if "rows" in artifact:
            text = "".join(json.dumps(row) + "\n" for row in artifact["rows"])
        else:
            text = json.dumps(artifact["payload"])
        path.write_text(text, encoding="utf-8")
        paths.append(str(path))
    logs = tmp_path / "log-entries.json"
    logs.write_text(json.dumps(case["log_entries"]), encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return argparse.Namespace(
        case_id="core06",
        repository_sha="synthetic",
        events_dir=str(events),
        model_workspace=str(workspace),
        output=str(tmp_path / "bundle"),
        artifact=paths,
        log_entries=str(logs),
        **ident,
    )


def _by_relpath(manifest, case):
    names = [Path(a["relpath"]).name for a in case["artifacts"]]
    selected = [a for a in manifest["artifacts"] if a["selected_by"] == "explicit_path"]
    assert [a["source_name"] for a in selected] == names
    return {a["relpath"]: entry for a, entry in zip(case["artifacts"], selected)}


def _expected_status(relpath):
    if relpath.startswith("planning-evidence/"):
        return "incomplete", ["task_execution_id"]  # never recorded by producer
    if relpath.startswith("change-sets/"):
        return "incomplete", ["session_id"]  # manifest records no Session
    return "matched", []


@pytest.mark.parametrize("key", ["a", "g", "h"])
def test_frozen_eval05_artifacts_reconcile_from_existing_identity_layouts(
    tmp_path, key
):
    case = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"][key]
    manifest = collector.collect(_materialize(tmp_path, case))
    entries = _by_relpath(manifest, case)
    for relpath, entry in entries.items():
        status, missing = _expected_status(relpath)
        assert (entry["identity_status"], entry["identity_missing"]) == (
            status,
            missing,
        ), relpath
        assert entry["identity_conflicts"] == []
    debug = [e for r, e in entries.items() if r.startswith("debug-repair-evidence/")]
    for entry in debug:  # P49-EVAL-05 H: nested owner identity is recognized
        assert (
            "debug_repair_identity"
            in entry["identity_confirmed_by"]["task_execution_id"]
        )
    stages = manifest["inference_reconciliation"]["stages"]
    if key == "h":
        # The historical Target Selection exchange is genuinely missing.
        assert stages["plan_target_selection"]["status"] == "reached_without_evidence"
        assert stages["debug_repair"]["status"] == "evidenced"
    # Unverifiable identity still keeps the bundle incomplete.
    assert manifest["bundle_complete"] is False
    assert not any("mismatch" in item for item in manifest["limitations"])


def _conflict(tmp_path, mutate):
    case = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]["h"]
    manifest = collector.collect(_materialize(tmp_path, case, mutate=mutate))
    return manifest, _by_relpath(manifest, case)


def test_conflicting_nested_debug_repair_identity_is_a_mismatch(tmp_path):
    def mutate(artifact):
        payload = artifact.get("payload") or {}
        if "debug_repair" in payload:
            payload["debug_repair"]["identity"]["task_execution_id"] = 999

    manifest, entries = _conflict(tmp_path, mutate)
    entry = next(e for r, e in entries.items() if r.startswith("debug-repair"))
    assert entry["identity_status"] == "mismatch"
    assert {
        "key": "task_execution_id",
        "source": "debug_repair_identity",
        "value": 999,
    } in entry["identity_conflicts"]
    assert any("identity mismatch" in item for item in manifest["limitations"])


def test_path_identity_conflict_and_jsonl_row_conflict_are_mismatches(tmp_path):
    def mutate(artifact):
        if artifact["relpath"].startswith("change-sets/"):
            artifact["relpath"] = "change-sets/999/manifest.json"
        for row in artifact.get("rows", [])[-1:]:
            row["session_id"] = 1

    _manifest, entries = _conflict(tmp_path, mutate)
    manifest_entry = entries["change-sets/485/manifest.json"]  # moved to 999
    assert manifest_entry["identity_status"] == "mismatch"
    assert {
        "key": "task_execution_id",
        "source": "control_path",
        "value": 999,
    } in manifest_entry["identity_conflicts"]
    rows_entry = next(e for r, e in entries.items() if r.endswith(".jsonl"))
    assert rows_entry["identity_status"] == "mismatch"
    assert rows_entry["identity_conflicts"][0]["source"] == "jsonl_rows"


def test_path_identity_is_not_recognized_outside_the_journal_control_root(tmp_path):
    case = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]["h"]
    args = _materialize(tmp_path, case)
    stray = tmp_path / "elsewhere" / "projects" / "262" / "discovery-contract-capture"
    stray.mkdir(parents=True)
    copy = stray / "session_338_task_389_execution_485.json"
    copy.write_text(json.dumps({"schema_version": "phase34c5"}), encoding="utf-8")
    args.artifact = [str(copy)]
    manifest = collector.collect(args)
    entry = manifest["artifacts"][-1]
    assert entry["identity_status"] == "incomplete"
    assert entry["identity_missing"] == list(collector.IDENTITY_KEYS)


# --- C. Verification output projection ---------------------------------------

from app.services.orchestration.diagnostics.debug_feedback import (  # noqa: E402
    _BOUNDED_DEBUG_REPAIR_FAILURE_EXCERPT_MAX_CHARS,
    _render_bounded_failure_excerpts,
    build_debug_feedback_envelope,
)
from app.services.orchestration.execution.execution_flow import (  # noqa: E402
    VERIFICATION_OUTPUT_MAX_CHARS,
    project_verification_output,
)
from app.tests import test_p44_core01_typed_refusal_routing as p44  # noqa: E402
from app.tests.test_p44_core01_typed_refusal_routing import (  # noqa: E402
    PYTEST,
    _gateway,
    _loop,
    _ops_fix,
    _result,
    _run,
)

c2_env = p44.c2_env

EXCEPTION = "E           TypeError: '>' not supported between 'float' and 'NoneType'"


def _long_traceback_output(failures=6, echoed_lines=70, totals=True):
    """pytest -q output whose first exception follows a long echoed source."""

    blocks = ["F" * failures + "                                [100%]"]
    blocks.append("=" * 30 + " FAILURES " + "=" * 30)
    for n in range(failures):
        blocks += [
            f"{'_' * 20} StoreTest.test_case_{n} {'_' * 20}",
            "",
            f"self = <tests.test_store.StoreTest testMethod=test_case_{n}>",
            "",
            f"    def test_case_{n}(self):",
            ">       self.store.put(1, 1)",
            "",
            f"tests/test_store.py:{40 + n}: ",
            "_ " * 30,
            "",
            "    def put(self, key, value):",
            *[
                f"        # deliberation {i}: whether the deadline should be "
                "computed before or after eviction of older entries"
                for i in range(echoed_lines)
            ],
            ">       if now > self.deadline:",
            EXCEPTION,
            "",
            "pkg/store.py:212: TypeError",
        ]
    if totals:
        blocks += [
            "=" * 20 + " short test summary info " + "=" * 20,
            *[
                f"FAILED tests/test_store.py::StoreTest::test_case_{n} - TypeError"
                for n in range(failures)
            ],
            f"{failures} failed in 0.42s",
        ]
    return "\n".join(blocks)


def _rendered_excerpts(output):
    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        failed_command=PYTEST,
        stdout=output,
        stderr=output,
    )
    excerpts = {
        key: getattr(envelope, key)
        for key in ("stdout_excerpt", "stderr_excerpt", "pytest_excerpt")
    }
    return envelope, _render_bounded_failure_excerpts(excerpts)


def test_short_ordinary_pytest_output_is_unchanged():
    output = (
        "F                                                    [100%]\n"
        "=== FAILURES ===\n_____ test_value _____\n\n"
        "    def test_value():\n>       assert VALUE == 1\nE       assert 3 == 1\n\n"
        "tests/test_demo.py:5: AssertionError\n1 failed in 0.01s"
    )

    assert project_verification_output(output) == output
    assert project_verification_output("") == ""


def test_long_traceback_keeps_exception_lines_within_the_same_budget():
    output = _long_traceback_output()
    assert output.index(EXCEPTION) > VERIFICATION_OUTPUT_MAX_CHARS
    head_only = output[:VERIFICATION_OUTPUT_MAX_CHARS]

    projected = project_verification_output(output)

    assert len(projected) <= VERIFICATION_OUTPUT_MAX_CHARS
    assert EXCEPTION not in head_only and EXCEPTION in projected
    assert "pkg/store.py:212: TypeError" in projected
    assert "6 failed in 0.42s" in projected
    # The head is verbatim; echoed source after it is marked, not copied.
    assert projected.startswith(output[:1200])
    assert "lines omitted ...]" in projected
    assert projected.count("# deliberation") < output.count("# deliberation")
    assert projected.endswith(f"{len(output)} characters in the captured output]")
    # Every projected line exists in the output, apart from the markers.
    head_chars = int(re.search(r"first (\d+) characters verbatim", projected)[1])
    assert projected.startswith(output[:head_chars] + "\n")
    source_lines = set(output.splitlines())
    for line in projected[head_chars:].splitlines():
        # pytest's closing list is reduced to the test names.
        named = line.startswith("FAILED ") and f"\n{line} - " in output
        assert named or line in source_lines or line.startswith("["), line

    _, before = _rendered_excerpts(head_only)
    envelope, after = _rendered_excerpts(projected)
    assert EXCEPTION.strip() not in before
    assert EXCEPTION.strip() in envelope.pytest_excerpt
    assert EXCEPTION.strip() in after
    assert len(after) <= _BOUNDED_DEBUG_REPAIR_FAILURE_EXCERPT_MAX_CHARS
    assert envelope.failure_class == _rendered_excerpts(head_only)[0].failure_class


def test_absent_exception_information_is_not_invented():
    output = "\n".join(
        [f"log line {i}: building cache index entry" for i in range(300)] + ["Killed"]
    )

    projected = project_verification_output(output)

    assert len(projected) <= VERIFICATION_OUTPUT_MAX_CHARS
    assert projected.startswith(output[:1200])
    assert "Error" not in projected and "\nE " not in projected
    assert "then 0 of" in projected
    envelope, _ = _rendered_excerpts(projected)
    assert "Error" not in envelope.pytest_excerpt


def test_truncated_output_keeps_its_incompleteness_visible():
    output = _long_traceback_output(totals=False)

    projected = project_verification_output(output)

    assert EXCEPTION in projected
    assert " failed in " not in projected
    envelope, _ = _rendered_excerpts(projected)
    assert "captured output ends before the pytest totals" in (envelope.pytest_excerpt)


def test_overlong_single_line_is_cut_and_marked():
    output = "x" * 5000 + "\nE   ValueError: " + "y" * 900 + "\n1 failed in 0.1s"

    projected = project_verification_output(output)

    assert len(projected) <= VERIFICATION_OUTPUT_MAX_CHARS
    assert "E   ValueError: " in projected and "[line cut]" in projected


def test_contained_route_debug_repair_prompt_receives_the_exception(
    db_session, tmp_path, monkeypatch, c2_env
):
    output = _long_traceback_output()
    gateway = _gateway(
        monkeypatch,
        [
            _result("EXECUTION_FAILED", 1, output),
            _result("SUCCESS", 0, "1 passed"),
        ],
    )
    ctx, _, runtime, debug_runtime, _, _ = _loop(
        db_session,
        tmp_path,
        monkeypatch,
        verification=PYTEST,
        debug_responses=[_ops_fix(PYTEST)],
    )

    result = _run(ctx)

    assert [kind for kind, _ in gateway.calls] == ["pytest", "pytest"]
    assert len(debug_runtime.prompts) == 1 and runtime.prompts == []
    assert EXCEPTION.strip() in debug_runtime.prompts[0]
    assert result["status"] == "completed", result


def test_local_route_projects_verification_but_not_inspection_output(
    tmp_path, monkeypatch
):
    from app.services.orchestration.execution import execution_flow

    gateway = "app.services.orchestration.execution.sandbox_gateway."
    monkeypatch.setattr(gateway + "sandbox_c2_mode_enabled", lambda: False)
    long_text = _long_traceback_output()
    (tmp_path / "notes.txt").write_text(long_text, encoding="utf-8")

    def run(command, admitted):
        monkeypatch.setattr(
            gateway + "local_workspace_execution_admitted", lambda: admitted
        )
        return execution_flow.execute_verification_command(
            project_dir=tmp_path,
            command=command,
            check_structured_verification=False,
        )

    inspection = run("cat notes.txt", admitted=False)
    verification = run(
        "python3 -c \"import sys; print(open('notes.txt').read()); sys.exit(1)\"",
        admitted=True,
    )

    assert inspection["success"] is True
    assert inspection["output"] == long_text[:VERIFICATION_OUTPUT_MAX_CHARS]
    assert verification["success"] is False
    assert EXCEPTION in verification["output"]
    assert len(verification["output"]) <= VERIFICATION_OUTPUT_MAX_CHARS
