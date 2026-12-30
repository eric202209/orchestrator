"""P52-EXEC-06: one model works on a Task by acting and observing.

Experimental and off by default: only Tasks named in
``ITERATIVE_EXECUTOR_TASK_IDS`` come here. There is no Plan. The attempt's own
scope is recorded before anything changes, each action goes through the owner
that a Plan-backed attempt uses for it, and the result is an ordinary candidate
for Completion and its mandatory review. Nothing here publishes.

The model never runs a command. Project code runs only as pytest in the
Sandbox, on a copy of the workspace. A temporary test of the model's own exists
only in such a copy (P52-VERIFY-07): it informs the model and counts nowhere.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.config import settings
from app.services.agents.interfaces import AgentRuntimeError
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from app.services.execution.workflow_lifecycle import (
    ITERATIVE_MAX_INPUT_BYTES,
    ITERATIVE_POLICY_ID,
    BudgetOutcome,
    WorkflowLifecycleError,
    WorkflowResourceExhausted,
    resolve_task_execution_workflow,
)
from app.services.orchestration.execution.baseline_comparison import (
    original_with_tests,
)
from app.services.orchestration.execution.executor import ExecutorService
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxAuthorityError,
    SandboxExecutionContext,
    SandboxLateResult,
    SandboxLocalExecutionRefused,
    _credential_like,
    resolve_attempt_authority,
    run_contained_tool,
    sandbox_candidate_operation,
)
from app.services.orchestration.execution.step_assessment import (
    _persist_terminal_execution_failure,
)
from app.services.orchestration.phases.execution_loop import (
    _reserve_mutation_authority,
)
from app.services.orchestration.planning.read_only_discovery import (
    DiscoveryContractError,
    DiscoveryRequest,
    _observe_entry,
    _validate_search_scope,
    execute_discovery_request,
)
from app.services.orchestration.prompt_templates import StepResult
from app.services.orchestration.run_state.transitions import TaskCompletionRejected
from app.services.orchestration.state.persistence import record_task_scope_authority
from app.services.orchestration.validation.path_authority import (
    EntryType,
    PathAuthorityError,
    observe,
)
from app.services.workspace.workspace_paths import is_hydration_excluded_path

BACKEND = "openai_chat_completions"
STAGE = "iterative_execution"
REQUEST_SECONDS = 240
TEST_SECONDS = 60
TEMPORARY_STAGE = "iterative_temporary_test"
TEMPORARY_TEST = "test_temporary_check.py"
MAX_OBSERVATION_CHARS = 10_000
MAX_READ_LINES = 400
MAX_LISTED_FILES = 200
# What the request holds besides the conversation and the tools.
_REQUEST_OVERHEAD_BYTES = 2_048
_REMOVED = "[Earlier output removed to save space. Repeat the action if you need it.]"

SYSTEM = """You fix one Task in an existing Python project.

Work in small steps: look at the relevant source, reproduce the problem with a \
temporary test, change the source, run the temporary test again and the existing \
tests that cover the change, and correct your change from what you observe.

Rules:
- Every answer is a tool call.
- You can change existing Python source of the project's packages. You cannot \
change tests, configuration or documentation, and cannot add or delete files.
- run_tests and run_temporary_test are the only ways to execute code. Both use a \
copy of the project, without network. An existing test can also fail without your \
change.
- A temporary test is thrown away after its run and is not part of the change. It \
does not replace the existing tests.
- Make the smallest change that does what the Task says. Do not change other \
behavior.
- Call finish when the change is complete. A person reviews it."""


def _tool(name: str, description: str, required: str, **properties: Any) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {
                    key: value if isinstance(value, dict) else {"type": value}
                    for key, value in properties.items()
                },
                "required": required.split(),
            },
        },
    }


TOOLS = (
    _tool("list_files", "List project files below a folder.", "path", path="string"),
    _tool(
        "read_file",
        f"Read a file, at most {MAX_READ_LINES} lines from start_line (default 1).",
        "path",
        path="string",
        start_line="integer",
    ),
    _tool(
        "search",
        "Search file contents below a folder or in a file with a regular "
        "expression. Shows the first 20 matching lines with their numbers.",
        "pattern path",
        pattern="string",
        path="string",
    ),
    _tool(
        "edit_file",
        "Replace text in an existing source file. old must be copied exactly, "
        "with its indentation, and occur exactly once.",
        "path old new",
        path="string",
        old="string",
        new="string",
    ),
    _tool(
        "run_tests",
        "Run existing test files, folders or single tests (path::name) with pytest.",
        "paths",
        paths={"type": "array", "items": {"type": "string"}},
    ),
    _tool(
        "run_temporary_test",
        "Run your own pytest file once on a copy of the project with your current "
        "changes. code is the complete file: imports and test functions. Printed "
        "output is shown.",
        "code",
        code="string",
    ),
    _tool(
        "finish", "End the work; the change is complete.", "summary", summary="string"
    ),
)


class IterativeStop(Exception):
    """The attempt ends without a candidate, for a named reason."""

    def __init__(self, reason: str, message: str, category: str = "execution_failure"):
        super().__init__(message)
        self.reason, self.category = reason, category


class _Refused(Exception):
    """An action that did not happen; the model is told why and goes on."""


def _clip(text: str, *, keep_end: bool = False) -> str:
    if len(text) <= MAX_OBSERVATION_CHARS:
        return text
    if keep_end:
        return "[beginning left out]\n" + text[-MAX_OBSERVATION_CHARS:]
    return text[:MAX_OBSERVATION_CHARS] + "\n[rest left out]"


@dataclass
class _Workspace:
    """The actions of one attempt, each through its existing owner."""

    ctx: Any
    context: SandboxExecutionContext
    root: Path
    scope: Any
    deadline_at: datetime
    # The last outcome of each test selection since the last edit.
    checks: dict[str, tuple[bool, str]] = field(default_factory=dict)

    def require_attempt(self) -> None:
        """This Worker still owns a running attempt, or everything ends here."""

        try:
            resolve_attempt_authority(self.context)
        except SandboxAuthorityError as exc:
            raise TaskCompletionRejected(f"iterative_{exc.reason}") from exc

    def seconds_left(self) -> float:
        left = (self.deadline_at - datetime.now(timezone.utc)).total_seconds()
        if left <= 0:
            raise IterativeStop(
                "iterative_time_limit",
                "The time limit was reached before the work was finished",
                "resource_exhaustion",
            )
        return left

    def list_files(self, path: str) -> str:
        scope = _validate_search_scope(path)
        base = self.root
        if scope != ".":
            _observe_entry(self.root, scope)
            base = self.root / scope
        if base.is_file():
            return scope
        found = []
        for folder, folders, names in os.walk(base):
            here = Path(folder).relative_to(self.root)
            folders[:] = sorted(
                name for name in folders if not is_hydration_excluded_path(here / name)
            )
            found += [
                (here / name).as_posix()
                for name in sorted(names)
                if not is_hydration_excluded_path(here / name)
            ]
            if len(found) > MAX_LISTED_FILES:
                rest = "[more files; list a folder below this one]"
                return "\n".join([*found[:MAX_LISTED_FILES], rest])
        return "\n".join(found) or "No files."

    def read_file(self, path: str, start_line: int = 1) -> str:
        if _credential_like(Path(path).name):
            raise _Refused("this file may hold credentials and is not shown")
        seen = _observe_entry(self.root, path, require_file=True)
        name = seen.path.value
        descriptor = os.open(self.root / name, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines(keepends=True)
        first = max(1, start_line)
        shown, size = [], 0
        for line in lines[first - 1 : first - 1 + MAX_READ_LINES]:
            size += len(line)
            if size > MAX_OBSERVATION_CHARS and shown:
                break
            shown.append(line)
        last = first + len(shown) - 1
        header = f"{name}, lines {first}-{last} of {len(lines)}:\n"
        return header + _clip("".join(shown))

    def search(self, pattern: str, path: str) -> str:
        found = execute_discovery_request(
            self.root,
            DiscoveryRequest(
                "search_text", query=pattern, paths=(_validate_search_scope(path),)
            ),
        )
        lines = [
            f"{hit.path}:{hit.line_number}:{hit.snippet}"
            for hit in found.hits
            if not _credential_like(Path(hit.path).name)
        ]
        if found.truncated:
            lines.append(
                "[more matches; search a smaller folder or a narrower pattern]"
            )
        return "\n".join(lines) or "No matches."

    def edit_file(self, path: str, old: str, new: str) -> str:
        seen = _observe_entry(self.root, path, require_file=True)
        source = (self.root / seen.path.value).read_bytes().decode("utf-8")
        if "\r\n" in source:
            # read_file shows plain line ends; the file keeps its own.
            old, new = (
                text.replace("\r\n", "\n").replace("\n", "\r\n") for text in (old, new)
            )
        count = source.count(old)
        if not old or count != 1:
            raise _Refused(f"old occurs {count if old else 0} times, not exactly once")
        result = ExecutorService.execute_file_ops(
            self.root,
            # Whole content: replace_in_file also accepts near matches and
            # rewrites line ends. Without a creation grant this adds no file.
            [
                {
                    "op": "write_file",
                    "path": path,
                    "content": source.replace(old, new),
                }
            ],
            accepted_path_authority=self.scope,
            authority_check=lambda: _reserve_mutation_authority(
                self.ctx.db, self.ctx.session_id, self.ctx.task_id
            ),
            attempt_context=self.context,
        )
        # Ends the reservation, which holds the database's only write lock.
        self.ctx.db.commit()
        if result.get("failure_category") == "execution_authority_lost":
            raise TaskCompletionRejected(f"iterative_{result['authority_lost']}")
        if not result.get("success"):
            raise _Refused(str(result.get("output")))
        self.checks.clear()
        return f"Changed {seen.path.value}. Earlier test results no longer count."

    def run_tests(self, paths: list[str]) -> str:
        if not paths or any(
            not p or p.startswith("-") or p.split() != [p] for p in paths
        ):
            raise _Refused("name test files, folders or path::name, without options")
        selection = " ".join(paths)
        command = f"python -m pytest -q --tb=short {selection}"
        operation = sandbox_candidate_operation(command, self.root)
        if operation is None:
            raise _Refused("these tests cannot be selected in the Sandbox")
        code, result, output = self._contained(
            self.context, *operation, self.root, command
        )
        if code != 5:
            self.checks[selection] = (code == 0, output)
        return f"{result}\n{_clip(output, keep_end=True)}"

    def run_temporary_test(self, code: str) -> str:
        """Observation only: neither the workspace nor ``checks`` learns of it."""

        if os.path.lexists(self.root / TEMPORARY_TEST):
            raise _Refused(f"the project has its own {TEMPORARY_TEST}")
        with original_with_tests(self.root, self.root, ()) as copy:
            (copy / TEMPORARY_TEST).write_text(code, encoding="utf-8")
            _, result, output = self._contained(
                replace(self.context, verification_stage=TEMPORARY_STAGE),
                "pytest",
                ["-q", "--tb=short", "-rP", TEMPORARY_TEST],
                copy,
            )
        return f"Temporary test: {result}\n{_clip(output, keep_end=True)}"

    def _contained(
        self,
        context: SandboxExecutionContext,
        tool: str,
        args: list[str],
        place: Path,
        command: str | None = None,
    ) -> tuple[int | None, str, str]:
        """One Sandbox run: its exit code, what that means, and the output."""

        seconds = max(1, int(min(TEST_SECONDS, self.seconds_left())))
        try:
            code, output = run_contained_tool(
                context, tool, args, place, seconds, command=command
            )
        except SandboxLateResult as exc:
            raise TaskCompletionRejected(str(exc)) from exc
        except OSError as exc:
            self.require_attempt()
            raise _Refused(f"the tests did not run: {exc}") from exc
        result = {
            0: "PASSED",
            5: "No test ran: pytest collected none.",
            None: f"STOPPED after {seconds} seconds",
        }.get(code, f"FAILED (exit code {code})")
        return code, result, output

    def changed_files(self) -> list[str]:
        """Authorized files whose content differs from the original project."""

        changed = []
        for grant in self.scope.grants:
            seen = observe(self.root, grant.path)
            if seen.entry_type is not EntryType.REGULAR_FILE:
                raise IterativeStop(
                    "iterative_workspace_unsafe",
                    f"{grant.path.value} is no longer a regular file",
                    "validation_failure",
                )
            if seen.content_sha256 != grant.baseline_content_hash:
                changed.append(grant.path.value)
        return changed


_ARGUMENTS: dict[str, dict[str, tuple[type, bool]]] = {
    tool["function"]["name"]: {
        name: (
            {"string": str, "integer": int, "array": list}[schema["type"]],
            name in tool["function"]["parameters"]["required"],
        )
        for name, schema in tool["function"]["parameters"]["properties"].items()
    }
    for tool in TOOLS
}


def _arguments(name: str, raw: Any) -> dict[str, Any]:
    """The arguments of a known tool, exactly as it declares them."""

    declared = _ARGUMENTS.get(name)
    if declared is None:
        raise _Refused(f"there is no tool {name!r}; use {', '.join(_ARGUMENTS)}")
    try:
        given = json.loads(raw or "")
    except (TypeError, ValueError):
        raise _Refused("the arguments are not valid JSON") from None
    if not isinstance(given, dict):
        raise _Refused("the arguments are not a JSON object")
    for key, value in given.items():
        if key not in declared or type(value) is not declared[key][0]:
            raise _Refused(f"argument {key!r} is unknown or has the wrong type")
    if any(type(item) is not str for item in given.get("paths", [])):
        raise _Refused("argument 'paths' must hold strings")
    missing = [
        key for key, (_, needed) in declared.items() if needed and key not in given
    ]
    if missing:
        raise _Refused(f"missing arguments: {', '.join(missing)}")
    return given


def _fit(messages: list[dict[str, Any]]) -> None:
    """Drop the oldest tool output until the request fits its input limit."""

    limit = ITERATIVE_MAX_INPUT_BYTES - _REQUEST_OVERHEAD_BYTES

    def size() -> int:
        return len(json.dumps([messages, TOOLS]))

    if size() <= limit:
        return
    # Well below the limit, so that the next requests can reuse the server's
    # cache; the newest output always stays.
    outputs = [message for message in messages if message["role"] == "tool"]
    for message in outputs[:-1]:
        message["content"] = _REMOVED
        if size() <= limit * 3 // 4:
            return
    if size() > limit:
        raise IterativeStop(
            "iterative_input_limit",
            "The conversation no longer fits the input limit",
            "resource_exhaustion",
        )


def _ask(ctx: Any, messages: list[dict[str, Any]]) -> dict[str, Any]:
    """One request through the product's client, which counts and limits it."""

    try:
        result = asyncio.run(
            ctx.runtime_service.execute_task(
                ctx.prompt,
                timeout_seconds=REQUEST_SECONDS,
                diagnostic_label=STAGE,
                diagnostic_metadata={"stage": STAGE},
                invocation_options=RuntimeInvocationOptions(
                    temperature=0.0,
                    reasoning_enabled=False,
                    conversation=tuple(messages),
                    tools=TOOLS,
                ),
            )
        )
    except WorkflowResourceExhausted as exc:
        limit = {
            BudgetOutcome.PROVIDER_REQUEST_BUDGET_EXHAUSTED: "iterative_request_limit",
            BudgetOutcome.WORKFLOW_INFERENCE_DEADLINE_EXCEEDED: "iterative_time_limit",
        }.get(exc.outcome, "iterative_request_refused")
        raise IterativeStop(limit, str(exc), "resource_exhaustion") from exc
    except (AgentRuntimeError, WorkflowLifecycleError) as exc:
        raise IterativeStop(
            "iterative_provider_failed", str(exc)[:500], "provider_failure"
        ) from exc
    return json.loads(result["output"])


def _work(ctx: Any, workspace: _Workspace) -> str:
    """Ask, act and observe until the model finishes; returns its summary."""

    actions: dict[str, Callable[..., str]] = {
        name: getattr(workspace, name) for name in _ARGUMENTS if name != "finish"
    }
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM},
        {
            "role": "user",
            "content": f"Task:\n{ctx.prompt}\n\nProject files:\n"
            + _clip(workspace.list_files(".")),
        },
    ]
    while True:
        workspace.require_attempt()
        workspace.seconds_left()
        _fit(messages)
        # The budget writes on its own connection; hold no read snapshot open.
        ctx.db.commit()
        try:
            answer = _ask(ctx, messages)
        except IterativeStop:
            # Say what really ended the work: a stop closes the budget as well,
            # and the budget cuts a request off at the time limit.
            workspace.require_attempt()
            workspace.seconds_left()
            raise
        calls = answer.get("tool_calls") or []
        cut_off = answer.get("finish_reason") == "length"
        messages.append({"role": "assistant", "content": answer.get("content") or ""})
        if not calls:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Your answer was cut off at the output limit. Use a shorter call."
                        if cut_off
                        else "Answer with a tool call. Call finish when you are done."
                    ),
                }
            )
            continue
        messages[-1]["tool_calls"] = kept = []
        for index, call in enumerate(calls):
            function = call.get("function") or {}
            name, raw = str(function.get("name") or ""), function.get("arguments")
            identity = str(call.get("id") or f"call-{len(messages)}-{index}")
            workspace.require_attempt()
            workspace.seconds_left()
            done, sent = False, raw
            try:
                given = _arguments(name, raw)
                if name == "finish":
                    return given["summary"]
                observation, done = actions[name](**given), True
            except (_Refused, DiscoveryContractError, PathAuthorityError) as exc:
                observation = f"Not done: {exc}"
            except (OSError, UnicodeError) as exc:
                observation = f"Not done: {type(exc).__name__}"
            except SandboxLocalExecutionRefused as exc:
                workspace.require_attempt()
                raise IterativeStop(
                    "iterative_action_refused", str(exc), "validation_failure"
                ) from exc
            else:
                sent = json.dumps(given)
            if sent is raw:
                # A server may parse earlier calls again and refuse broken ones.
                try:
                    sent = json.dumps(dict(json.loads(raw)))
                except (TypeError, ValueError):
                    sent = "{}"
                if cut_off:
                    observation += " (your answer was cut off at the output limit)"
            kept.append(
                {
                    "id": identity,
                    "type": "function",
                    "function": {"name": name or "unknown", "arguments": sent},
                }
            )
            messages.append(
                {"role": "tool", "tool_call_id": identity, "content": observation}
            )
            ctx.emit_live(
                "INFO",
                f"[ITERATIVE] {name or 'unknown tool'}: {'done' if done else 'not done'}",
                metadata={
                    "phase": STAGE,
                    "action": name[:80],
                    "done": done,
                    "result": observation.partition("\n")[0][:200],
                },
            )


def _prepare(ctx: Any, project_root: Path) -> _Workspace:
    """Refuse what this route does not support, then fix the attempt's scope."""

    from app.models import TaskExecution

    attempt = ctx.db.get(TaskExecution, ctx.task_execution_id)
    budget = resolve_task_execution_workflow(ctx.db, ctx.task_execution_id)
    backend = getattr(
        getattr(ctx.runtime_service, "backend_descriptor", None), "name", None
    )
    for supported, reason in (
        (budget and budget.policy_id == ITERATIVE_POLICY_ID, "budget_missing"),
        (backend == BACKEND, "backend_unsupported"),
        (ctx.runtime_workspace_used, "workspace_not_isolated"),
        (ctx.execution_profile == "full_lifecycle", "profile_unsupported"),
        (not ctx.task.steps and not ctx.orchestration_state.plan, "plan_present"),
    ):
        if not supported:
            raise IterativeStop(
                f"iterative_{reason}",
                "The iterative executor does not support this attempt",
                "validation_failure",
            )
    root = Path(ctx.orchestration_state.project_dir).resolve()
    context = SandboxExecutionContext(
        db=ctx.db,
        task_execution_id=ctx.task_execution_id,
        session_id=ctx.session_id,
        task_id=ctx.task_id,
        session_instance_id=ctx.claimed_session_instance_id,
        verification_stage=STAGE,
    )
    workspace = _Workspace(ctx, context, root, None, budget.deadline_at)
    workspace.require_attempt()
    workspace.scope = record_task_scope_authority(
        ctx.db,
        project=ctx.project,
        task=ctx.task,
        task_execution=attempt,
        project_root=project_root,
        workspace=root,
    )
    ctx.db.commit()
    return workspace


def execute_iterative_attempt(*, ctx: Any, project_root: Path) -> dict[str, Any]:
    """Produce a candidate for Completion, or end the attempt with its reason."""

    try:
        workspace = _prepare(ctx, project_root)
        summary = _work(ctx, workspace)
        workspace.require_attempt()
        changed = workspace.changed_files()
        if not changed:
            raise IterativeStop(
                "iterative_no_effective_change",
                "The model finished without changing the project's source",
            )
    except (IterativeStop, PathAuthorityError) as exc:
        reason = getattr(exc, "reason", None) or getattr(
            exc, "code", "iterative_failed"
        )
        category = getattr(exc, "category", "validation_failure")
        ctx.db.rollback()
        _persist_terminal_execution_failure(
            db=ctx.db,
            session=ctx.session,
            task=ctx.task,
            session_task_link=ctx.session_task_link,
            task_execution_id=ctx.task_execution_id,
            error_message=f"{reason}: {exc}",
            failure_category=category,
        )
        return {"status": "failed", "reason": reason, "failure_category": category}
    failed = [output for passed, output in workspace.checks.values() if not passed]
    outputs = failed or [output for _, output in workspace.checks.values()]
    ctx.orchestration_state.execution_results = [
        StepResult(
            step_number=1,
            status="failed" if failed else "success",
            output=summary[:2000],
            # Only runs on the final content; none means none.
            verification_output="\n".join(outputs)[-4000:],
            files_changed=changed,
            task_execution_id=ctx.task_execution_id,
            workspace_identity=str(workspace.root),
        )
    ]
    return {"status": "completed"}
