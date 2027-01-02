"""One model works on a Task by acting and observing (P52-EXEC-06, P52-EXEC-17).

Only attempts whose recorded workflow is ``iterative`` come here; the operator
chooses it per Task and the Plan workflow is the default. There is no Plan. The attempt's own
scope is recorded before anything changes, each action goes through the owner
that a Plan-backed attempt uses for it, and the result is an ordinary candidate
for Completion and its mandatory review. Nothing here publishes.

The model never runs a command. Project code runs only as pytest in the
Sandbox, on a copy of the workspace. A temporary test of the model's own exists
only in such a copy (P52-VERIFY-07): it informs the model and counts nowhere.

After Request Changes the attempt starts from the recorded change. It is written
into the new workspace under the new attempt's own scope, like any other edit;
no authority, approval or verdict of the earlier attempt is carried over.

An attempt that reaches a limit fails and says which one. Its change is kept,
checked once more without the model when time is left, and can be continued.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field, replace
from difflib import unified_diff
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.config import settings
from app.services.agents.agent_runtime import configured_context_tokens
from app.services.agents.interfaces import AgentRuntimeError
from app.services.agents.runtime_configuration import BackendRole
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
    BaselineComparison,
    compare_with_original_project,
    comparison_evidence,
    describe_comparison,
    original_with_tests,
)
from app.services.orchestration.execution.executor import ExecutorService
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxAuthorityError,
    SandboxExecutionContext,
    SandboxLateResult,
    SandboxLocalExecutionRefused,
    _credential_like,
    bound_sandbox_execution_context,
    resolve_attempt_authority,
    run_contained_tool,
    sandbox_candidate_operation,
)
from app.services.orchestration.execution.step_assessment import (
    _persist_terminal_execution_failure,
)
from app.services.orchestration.execution.type_check import (
    checks_types_of,
    errors_to_correct,
    observation,
    observe_type_check,
)
from app.services.orchestration.lifecycle.transitions import (
    reserve_mutation_authority,
)
from app.services.orchestration.execution.project_observation import (
    DiscoveryContractError,
    DiscoveryRequest,
    execute_discovery_request,
    observe_entry,
    validate_search_scope,
)
from app.services.orchestration.context.assembly import (
    _recent_operator_guidance,
    render_active_human_guidance_section,
)
from app.services.orchestration.phases.reviewed_change import (
    earlier_failures,
    reviewer_request,
    sent_back_change,
)
from app.services.orchestration.prompt_templates import StepResult
from app.services.orchestration.run_state.transitions import TaskCompletionRejected
from app.services.orchestration.state.persistence import (
    record_task_scope_authority,
    recorded_original_hashes,
)
from app.services.orchestration.validation.candidate_checks import (
    candidate_delta_identity,
    earlier_failures_record,
    existing_regression_tests,
)
from app.services.orchestration.validation.integrity import is_python_test_path
from app.services.orchestration.validation.path_authority import (
    EntryType,
    GrantClass,
    PathAuthorityError,
    declare,
    observe,
    publication_scope_violations,
)
from app.services.orchestration.validation.task_scope_authority import _project_files
from app.services.workspace.changeset_service import EXECUTION_NOT_COMPLETED_OUTCOME
from app.services.workspace.workspace_paths import is_hydration_excluded_path

STAGE = "iterative_execution"
REQUEST_SECONDS = 240
TEST_SECONDS = 60
TEMPORARY_STAGE = "iterative_temporary_test"
TEMPORARY_TEST = "test_temporary_check.py"
MAX_OBSERVATION_CHARS = 10_000
MAX_PASSED_CHARS = 1_000
MAX_CONTEXT_CHARS = 4_000
# Time kept from the model for the checks at a time limit: this much, or a tenth
# of the whole allowance if that is less.
FINISH_SECONDS = 60
# The model is told what is left when only this many requests remain.
FEW_REQUESTS = 4
MAX_ANSWERS_WITHOUT_CALL = 3
MAX_READ_LINES = 400
MAX_LISTED_FILES = 200
# What the request holds besides the conversation and the tools.
_REQUEST_OVERHEAD_BYTES = 2_048
_REMOVED = "[Earlier output removed to save space. Repeat the action if you need it.]"

SYSTEM = """You work on one Task in a project.

Work in small steps: look at the relevant source, reproduce the problem with a \
temporary test, change the source, run the temporary test again and the existing \
tests that cover the change, and correct your change from what you observe. When a \
test contradicts what you expect, look at the source again before you decide which \
of them is wrong.

Rules:
- Every answer is a tool call. Send related actions together in one answer, for \
example reading several files, or several edits and the test that checks them.
- You can change and add files where the Task needs it, also tests, data and \
project configuration. Add a test to the project when the Task asks for one or \
nothing existing checks the change. Do not weaken existing tests.
- You can delete only files that the Task declares for deletion, and files you \
added yourself.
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
        f"Read a file from start_line (default 1) to end_line, at most "
        f"{MAX_READ_LINES} lines.",
        "path",
        path="string",
        start_line="integer",
        end_line="integer",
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
        "Replace text in an existing file. old must be copied exactly, "
        "with its indentation, and occur exactly once.",
        "path old new",
        path="string",
        old="string",
        new="string",
    ),
    _tool(
        "create_file",
        "Add a new text file with its complete content. Missing folders are made.",
        "path content",
        path="string",
        content="string",
    ),
    _tool("delete_file", "Delete a file.", "path", path="string"),
    _tool(
        "run_tests",
        "Run the project's test files, folders or single tests (path::name) with "
        "pytest.",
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


# Ends that say nothing against the change made so far.
_KEEPS_THE_CHANGE = frozenset(
    {
        "resource_exhaustion",
        "provider_failure",
        "provider_request_contract_rejected",
    }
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
    original: Path
    # Kept free of model requests; see ``FINISH_SECONDS``.
    reserve_seconds: float = 0
    # The recorded change this attempt continues, as {path: content hash}.
    continued: dict[str, str | None] = field(default_factory=dict)
    # Whether the attempt it comes from had finished its work.
    continues_finished: bool = False
    # The last outcome of each test selection since the last edit; None when the
    # run was stopped before its end.
    checks: dict[str, tuple[bool | None, str]] = field(default_factory=dict)
    # Selections that did not pass before an edit. Only a run on the final change
    # settles them.
    unsettled: set[str] = field(default_factory=set)
    # Type check runs by content, so that the original is checked once.
    type_runs: dict = field(default_factory=dict)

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

    def request_seconds(self) -> int:
        """How long the next model request may take."""

        left = int(self.seconds_left() - self.reserve_seconds)
        if left < 1:
            raise IterativeStop(
                "iterative_time_limit",
                "The time for model requests was used before the work was finished",
                "resource_exhaustion",
            )
        return min(REQUEST_SECONDS, left)

    def list_files(self, path: str) -> str:
        scope = validate_search_scope(path)
        base = self.root
        if scope != ".":
            observe_entry(self.root, scope)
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

    def _readable(self, path: str) -> Any:
        if _credential_like(Path(path).name):
            raise _Refused("this file may hold credentials and is not shown")
        return observe_entry(self.root, path, require_file=True)

    def read_file(self, path: str, start_line: int = 1, end_line: int = 0) -> str:
        seen = self._readable(path)
        name = seen.path.value
        descriptor = os.open(self.root / name, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(descriptor, encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines(keepends=True)
        first = max(1, start_line)
        end = first - 1 + MAX_READ_LINES
        if end_line >= first:
            end = min(end, end_line)
        shown, size = [], 0
        for line in lines[first - 1 : end]:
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
                "search_text", query=pattern, paths=(validate_search_scope(path),)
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
        seen = self._readable(path)
        source = (self.root / seen.path.value).read_bytes().decode("utf-8")
        if "\r\n" in source:
            # read_file shows plain line ends; the file keeps its own.
            old, new = (
                text.replace("\r\n", "\n").replace("\n", "\r\n") for text in (old, new)
            )
        count = source.count(old)
        if not old or count != 1:
            raise _Refused(f"old occurs {count if old else 0} times, not exactly once")
        # Whole content: replace_in_file also accepts near matches and rewrites
        # line ends.
        self._apply(
            {"op": "write_file", "path": path, "content": source.replace(old, new)}
        )
        return f"Changed {self._changed(seen.path.value)}"

    def create_file(self, path: str, content: str) -> str:
        name = declare(path)
        if os.path.lexists(self.root / name.value):
            raise _Refused("this path exists; change a file with edit_file")
        self._apply({"op": "write_file", "path": path, "content": content})
        return f"Added {self._changed(name.value)}"

    def _changed(self, name: str) -> str:
        said = f"{name}. Earlier test results no longer count."
        if checks_types_of(name, self.root):
            # Said here, so that only a project with TypeScript hears of it.
            said += " run_tests with this path alone checks its types."
        return said

    def delete_file(self, path: str) -> str:
        name = observe_entry(self.root, path, require_file=True).path
        self._apply({"op": "delete_file", "path": path})
        return f"Deleted {name.value}. Earlier test results no longer count."

    def _apply(self, *operations: dict[str, str]) -> None:
        """Write through the owner of mutations, or raise and say why not."""

        for operation in operations:
            # Refused before the file is opened, which would already empty it.
            operation.get("content", "").encode("utf-8")
        result = ExecutorService.execute_file_ops(
            self.root,
            list(operations),
            accepted_path_authority=self.scope,
            authority_check=lambda: reserve_mutation_authority(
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
        self.unsettled |= {
            selection for selection, (passed, _) in self.checks.items() if not passed
        }
        self.checks.clear()

    def run_tests(self, paths: list[str]) -> str:
        if not paths or any(
            not p or p.startswith("-") or p.split() != [p] for p in paths
        ):
            raise _Refused("name test files, folders or path::name, without options")
        if all(checks_types_of(path, self.root) for path in paths):
            return self._check_types(paths)
        selection = " ".join(paths)
        command = f"python -m pytest -q --tb=short {selection}"
        operation = sandbox_candidate_operation(command, self.root)
        if operation is None:
            raise _Refused("these tests cannot be selected in the Sandbox")
        code, result, output = self._contained(
            self.context, *operation, self.root, command
        )
        if code != 5:
            self.checks[selection] = (None if code is None else code == 0, output)
            self.unsettled.discard(selection)
        if code == 0 and len(output) > MAX_PASSED_CHARS:
            return f"{result}\n[...]\n{output[-MAX_PASSED_CHARS:]}"
        return f"{result}\n{_clip(output, keep_end=True)}"

    def _check_types(self, paths: list[str]) -> str:
        """What Completion will find. An observation: Completion checks again."""

        names = [self._readable(path).path.value for path in paths]
        try:
            with bound_sandbox_execution_context(self.context):
                record = observe_type_check(
                    self.root,
                    {"snapshot_path": str(self.original)},
                    names,
                    timeout_seconds=max(1, int(min(TEST_SECONDS, self.seconds_left()))),
                    cache=self.type_runs,
                )
        except SandboxLateResult as exc:
            raise TaskCompletionRejected(str(exc)) from exc
        self.require_attempt()
        return (
            _clip(observation(record)) if record else "These files have no type check."
        )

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
        """Files that differ from the original project, each within the scope."""

        def unsafe(path: str) -> IterativeStop:
            return IterativeStop(
                "iterative_workspace_unsafe",
                f"{path} is no longer a regular file",
                "validation_failure",
            )

        changed = []
        for grant in self.scope.grants:
            path = grant.path.value
            seen = observe(self.root, grant.path)
            if seen.entry_type is EntryType.MISSING and not seen.symlink_segment:
                if grant.grant_class is GrantClass.DELETION_AUTHORIZED:
                    changed.append(path)
                elif grant.grant_class is not GrantClass.CREATION_AUTHORIZED:
                    raise unsafe(path)
            elif seen.entry_type is not EntryType.REGULAR_FILE:
                raise unsafe(path)
            elif seen.content_sha256 != grant.baseline_content_hash:
                changed.append(path)
        known = {grant.path.value for grant in self.scope.grants}
        known.update(self.scope.withheld or ())
        for path, content in _project_files(self.root).items():
            if path in known:
                continue
            if content.startswith("not_grantable:"):
                raise unsafe(path)
            changed.append(path)
        return changed

    def content(self, paths: list[str]) -> dict[str, str | None]:
        return {
            path: observe(self.root, declare(path)).content_sha256 for path in paths
        }

    def compared_failures(self) -> BaselineComparison | None:
        """The runs on the final change that did not pass, against the original."""

        failed = {
            selection: output
            for selection, (passed, output) in self.checks.items()
            if not passed
        }
        paths = dict.fromkeys(
            path for selection in failed for path in selection.split()
        )
        try:
            return compare_with_original_project(
                self.context,
                project_dir=self.root,
                pytest_args=["-q", *paths],
                output=next(iter(failed.values())) if len(failed) == 1 else "",
                repair_is_over=True,
            )
        except SandboxLateResult as exc:
            raise TaskCompletionRejected(str(exc)) from exc

    def final_checks(self, changed: list[str]) -> tuple[str, BaselineComparison | None]:
        """One bounded run on the change as it is, without the model."""

        if self.checks:
            self.settle()
        else:
            tests = [path for path in changed if is_python_test_path(path, self.root)]
            tests = [path for path in tests if (self.root / path).is_file()]
            tests += existing_regression_tests(self.root, changed)
            tests += self._unsettled_places()
            if not tests:
                return "No test is known to cover the change, so none was run.", None
            try:
                self.run_tests(list(dict.fromkeys(tests)))
            except (_Refused, IterativeStop) as exc:
                return f"Its tests did not run: {exc}.", None
        if not self.checks:
            return "Its test files hold no test that pytest runs.", None
        return self.judged_checks()

    def _unsettled_places(self) -> list[str]:
        """Files and folders whose earlier failure no present run covers."""

        covered = [path for selection in self.checks for path in selection.split()]
        places = {
            path.partition("::")[0]
            for selection in self.unsettled
            for path in selection.split()
        }
        return sorted(
            place
            for place in places
            if (self.root / place).exists()
            and not any(
                place == path or Path(path) in Path(place).parents for path in covered
            )
        )

    def settle(self) -> None:
        """Run on the final change what failed on an earlier version of it.

        Otherwise a failure the model saw and did not look at again is lost.
        """

        places = self._unsettled_places()
        if not places:
            return
        try:
            self.run_tests(places)
        except (_Refused, IterativeStop) as exc:
            self.checks[" ".join(places)] = (None, f"It was not run again: {exc}")

    def judged_checks(self) -> tuple[str, BaselineComparison | None]:
        """What the runs on the final change show, and the comparison behind it."""

        said = {True: "Passed", False: "Failed", None: "Stopped before its end"}
        text = (
            "; ".join(
                f"{said[passed]}: {selection}"
                for selection, (passed, _) in self.checks.items()
            )
            + "."
        )
        if all(passed for passed, _ in self.checks.values()):
            return text, None
        comparison = self.compared_failures()
        return f"{text} {describe_comparison(comparison)}.", comparison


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
        # Some servers send the arguments as text, some already decoded.
        given = raw if isinstance(raw, dict) else json.loads(raw or "")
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


def _input_bytes_limit() -> int:
    """The product's ceiling, or less for a model with a smaller context.

    A quarter of the declared context is left for the answer. Three bytes to a
    token is a careful estimate for code; only the server counts exactly.
    """

    declared = configured_context_tokens(BackendRole.EXECUTION)
    return min(ITERATIVE_MAX_INPUT_BYTES, (declared or 1_000_000) * 3 // 4 * 3)


def _fit(messages: list[dict[str, Any]]) -> None:
    """Drop the oldest tool output until the request fits its input limit."""

    limit = _input_bytes_limit() - _REQUEST_OVERHEAD_BYTES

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


def _ask(ctx: Any, messages: list[dict[str, Any]], seconds: int) -> dict[str, Any]:
    """One request through the product's client, which counts and limits it."""

    try:
        result = asyncio.run(
            ctx.runtime_service.execute_task(
                ctx.prompt,
                timeout_seconds=seconds,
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
        if getattr(exc, "provider_failure_classification", None) == (
            "provider_request_contract_rejected"
        ):
            raise IterativeStop(
                "iterative_tool_calls_unsupported",
                "The model server refused a request that offers tools. This way of "
                f"working needs a server and model with tool calls: {exc}"[:500],
                "provider_request_contract_rejected",
            ) from exc
        raise IterativeStop(
            "iterative_provider_failed", str(exc)[:500], "provider_failure"
        ) from exc
    return json.loads(result["output"])


def _allowance(ctx: Any) -> tuple[int, int]:
    """Requests left, and the input tokens the server reported so far.

    Both are the budget owner's own records.
    """

    from app.models import TaskExecution

    budget = resolve_task_execution_workflow(ctx.db, ctx.task_execution_id)
    attempt = ctx.db.get(TaskExecution, ctx.task_execution_id)
    ctx.db.refresh(attempt)
    return budget.max_requests - budget.reserved_requests, attempt.tokens_in or 0


def _work(ctx: Any, workspace: _Workspace, background: str) -> str:
    """Ask, act and observe until the model finishes; returns its summary."""

    actions: dict[str, Callable[..., str]] = {
        name: getattr(workspace, name) for name in _ARGUMENTS if name != "finish"
    }
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM},
        {
            "role": "user",
            "content": f"Task:\n{ctx.prompt}\n\n{background}Project files:\n"
            + _clip(workspace.list_files(".")),
        },
    ]
    # Input tokens count whether cached or not: caching changes what a server
    # computes, not what the model was given. A request without reported usage is
    # counted by its size, four bytes to a token.
    used = reported = last = last_size = without_call = 0
    while True:
        workspace.require_attempt()
        seconds = workspace.request_seconds()
        _fit(messages)
        size = len(json.dumps([messages, TOOLS]))
        # An estimate from the last request: the exact count is known only after
        # the server has answered, and the first request has nothing to go by.
        expected = last * size // last_size if last_size else 0
        if used + expected > settings.ITERATIVE_EXECUTOR_MAX_INPUT_TOKENS:
            raise IterativeStop(
                "iterative_input_token_limit",
                f"The model was given {used} input tokens, and the next request, "
                f"about {expected}, would exceed the limit",
                "resource_exhaustion",
            )
        # The budget writes on its own connection; hold no read snapshot open.
        ctx.db.commit()
        try:
            answer = _ask(ctx, messages, seconds)
        except IterativeStop:
            # Say what really ended the work: a stop closes the budget as well,
            # and the budget cuts a request off at the time limit.
            workspace.require_attempt()
            workspace.request_seconds()
            raise
        requests_left, total = _allowance(ctx)
        last, last_size, reported = total - reported or size // 4, size, total
        used += last
        calls = answer.get("tool_calls") or []
        cut_off = answer.get("finish_reason") == "length"
        messages.append({"role": "assistant", "content": answer.get("content") or ""})
        without_call = 0 if calls else without_call + 1
        if without_call == MAX_ANSWERS_WITHOUT_CALL:
            raise IterativeStop(
                "iterative_tool_calls_unsupported",
                f"The model answered {without_call} times in a row without a tool "
                "call. This way of working needs a model that calls tools",
                "provider_request_contract_rejected",
            )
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
                if name in {"list_files", "read_file", "search"} and _still_shown(
                    messages, observation
                ):
                    observation = "Unchanged. The same output is still shown above."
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
            if index == len(calls) - 1 and requests_left <= FEW_REQUESTS:
                messages[-1]["content"] += (
                    f"\n[{requests_left} requests left. Call finish when the change "
                    "is complete.]"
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


def _still_shown(messages: list[dict[str, Any]], observation: str) -> bool:
    return len(observation) > 400 and any(
        message["role"] == "tool" and message["content"].startswith(observation)
        for message in messages
    )


def _continue(ctx: Any, workspace: _Workspace) -> str:
    """Start from the change the reviewer sent back; says what it is.

    Refused, each by its reason, when the project's files are no longer those the
    change was made on, when the recorded content is not what was reviewed, and
    when this attempt's own scope does not cover it.
    """

    from app.models import TaskExecution, TaskStatus

    found = sent_back_change(ctx)
    if found is None:
        return ""
    witness, change = found
    lists = {
        name: [str(path) for path in change.get(f"{name}_files") or []]
        for name in ("added", "modified", "deleted")
    }
    files = Path(str(change.get("artifact_path") or ""))

    def refuse(reason: str, message: str) -> IterativeStop:
        return IterativeStop(f"iterative_{reason}", message, "validation_failure")

    review = change.get("review_decision") or {}
    reviewed = (review.get("candidate_validation") or {}).get("candidate_identity")
    if not files.is_dir() or (
        reviewed and candidate_delta_identity(change, project_dir=files) != reviewed
    ):
        raise refuse(
            "continuation_content_mismatch",
            "The recorded change is missing or is not the content that was reviewed",
        )
    original = recorded_original_hashes(
        ctx.db,
        task_id=ctx.task_id,
        session_id=witness.source_session_id,
        workspace_identity=str(change.get("target_path") or ""),
    )
    present = {grant.path.value: grant for grant in workspace.scope.grants}
    present.update(dict.fromkeys(workspace.scope.withheld or ()))
    stale = [path for path in lists["added"] if path in present]
    stale += [
        path
        for path in (*lists["modified"], *lists["deleted"])
        if path not in original
        or path not in present
        or (
            present[path] is not None
            and present[path].baseline_content_hash != original[path]
        )
    ]
    if stale:
        raise refuse(
            "continuation_stale",
            "The project changed since the recorded change was made: "
            + ", ".join(stale[:8]),
        )
    outside = publication_scope_violations(
        workspace.scope, **{f"{name}_paths": paths for name, paths in lists.items()}
    )
    if outside:
        raise refuse(
            "continuation_outside_scope",
            "The recorded change is outside what this attempt may change: "
            + ", ".join(sorted({item["path"] for item in outside})[:8]),
        )
    before, after = {}, {}
    try:
        for path in (*lists["added"], *lists["modified"], *lists["deleted"]):
            before[path] = after[path] = ""
            if path not in lists["added"]:
                before[path] = (workspace.root / path).read_bytes().decode("utf-8")
            if path not in lists["deleted"]:
                if observe(files, declare(path)).entry_type is not (
                    EntryType.REGULAR_FILE
                ):
                    raise OSError(path)
                after[path] = (files / path).read_bytes().decode("utf-8")
        workspace._apply(
            *(
                (
                    {"op": "delete_file", "path": path}
                    if path in lists["deleted"]
                    else {"op": "write_file", "path": path, "content": after[path]}
                )
                for path in after
            )
        )
    except (OSError, UnicodeError, _Refused) as exc:
        raise refuse(
            "continuation_unsupported",
            f"The recorded change cannot be written again: {exc}",
        ) from exc
    workspace.continued = workspace.content(list(after))
    source = ctx.db.get(TaskExecution, witness.source_task_execution_id)
    workspace.continues_finished = bool(source and source.status is TaskStatus.DONE)
    ctx.emit_live(
        "INFO",
        "[ITERATIVE] Continuing the recorded change of attempt "
        f"{witness.source_task_execution_id}",
        metadata={
            "phase": STAGE,
            "reason": "recorded_change_continued",
            "source_task_execution_id": witness.source_task_execution_id,
            "change_set_id": witness.change_set_id,
            "files": len(after),
        },
    )
    difference = "".join(
        line if line.endswith("\n") else f"{line}\n"
        for path in after
        for line in unified_diff(
            before[path].splitlines(keepends=True),
            after[path].splitlines(keepends=True),
            path,
            path,
        )
    )
    behavior = review.get("task_behavior_verification") or {}
    failing = behavior.get("own_failing_tests") or []
    known = [
        "" if workspace.continues_finished else "The earlier attempt was not finished.",
        str(behavior.get("limitation") or ""),
        f"Its own tests that fail: {', '.join(failing[:10])}." if failing else "",
        str(behavior.get("own_failure_report") or "")[:MAX_CONTEXT_CHARS],
        errors_to_correct(behavior)[:MAX_CONTEXT_CHARS],
    ]
    return "\n".join(
        (
            "An earlier attempt made the change below. It is already in the project "
            "files. The reviewer sent it back with this request:",
            str(ctx.task.promotion_note or "").strip(),
            "",
            "Do what the request says and keep the rest of the change as it is.",
            *(text for text in known if text),
            "",
            "Change so far:",
            _clip(difference),
            "",
        )
    )


def _background(ctx: Any) -> str:
    """The project's brief and rules, the operator's guidance, and a stored Plan
    as what it is here: advice."""

    runtime = ctx.runtime_service
    metadata = (
        runtime.get_backend_metadata()
        if hasattr(runtime, "get_backend_metadata")
        else {}
    )
    rules = render_active_human_guidance_section(
        ctx.db,
        getattr(ctx.project, "id", None),
        ctx.session_id,
        ctx.task_id,
        getattr(ctx.project, "user_id", None),
        metadata.get("backend"),
        metadata.get("model_family"),
        "execution",
        MAX_CONTEXT_CHARS,
    )
    remarks = _recent_operator_guidance(
        ctx.db, session_id=ctx.session_id, task_id=ctx.task_id
    )
    try:
        stored = json.loads(ctx.task.steps or "[]")
    except (TypeError, ValueError):
        stored = []
    steps = [
        f"- {str(step.get('description') or '').strip()}"
        for step in (stored if isinstance(stored, list) else [])
        if isinstance(step, dict) and step.get("description")
    ]
    project = [
        f"{name}:\n{text.strip()[:MAX_CONTEXT_CHARS]}"
        for name, text in (
            ("About the project", getattr(ctx.project, "description", None)),
            ("Rules of the project", getattr(ctx.project, "project_rules", None)),
        )
        if text and text.strip()
    ]
    parts = (
        *project,
        rules,
        remarks and f"Remarks of the operator:\n{remarks}",
        steps
        and "A Plan stored for this Task. It is advice; the Task decides:\n"
        + "\n".join(steps)[:MAX_CONTEXT_CHARS],
    )
    return "".join(f"{part}\n\n" for part in parts if part)


def _prepare(ctx: Any, project_root: Path) -> _Workspace:
    """Refuse what this route does not support, then fix the attempt's scope."""

    from app.models import TaskExecution

    attempt = ctx.db.get(TaskExecution, ctx.task_execution_id)
    budget = resolve_task_execution_workflow(ctx.db, ctx.task_execution_id)
    backend = getattr(ctx.runtime_service, "backend_descriptor", None)
    for supported, reason, message in (
        (
            budget and budget.policy_id == ITERATIVE_POLICY_ID,
            "budget_missing",
            "it has no request budget of its own",
        ),
        (
            getattr(
                getattr(backend, "capabilities", None),
                "supports_tool_conversation",
                False,
            ),
            "backend_unsupported",
            f"the backend {getattr(backend, 'name', None)!r} has no conversation with "
            "tool calls",
        ),
        (
            ctx.runtime_workspace_used,
            "workspace_not_isolated",
            "it has no workspace of its own",
        ),
        (
            ctx.execution_profile == "full_lifecycle",
            "profile_unsupported",
            f"the execution profile {ctx.execution_profile!r} is not supported",
        ),
        (
            not ctx.orchestration_state.plan,
            "plan_in_progress",
            "it resumes a Plan that was already being carried out",
        ),
    ):
        if not supported:
            raise IterativeStop(
                f"iterative_{reason}",
                f"The iterative executor cannot work on this attempt: {message}",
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
        deadline_at=budget.deadline_at,
    )
    workspace = _Workspace(
        ctx,
        context,
        root,
        None,
        budget.deadline_at,
        Path(project_root),
        min(FINISH_SECONDS, budget.max_duration_seconds / 10),
    )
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


def _kept_change(workspace: _Workspace, reason: str) -> dict[str, Any] | None:
    """What an attempt that ran out left behind, as its review record."""

    try:
        changed = workspace.changed_files()
    except (IterativeStop, PathAuthorityError):
        return None
    if not changed or workspace.content(changed) == workspace.continued:
        # Nothing new: the recorded change stays with the attempt that made it.
        return None
    workspace.require_attempt()
    checks, comparison = workspace.final_checks(changed)
    shown = comparison_evidence(comparison.to_dict()) if comparison else {}
    earlier = earlier_failures(workspace.ctx)
    # A stop during that run ends the attempt as a stop.
    workspace.require_attempt()
    return {
        "outcome": EXECUTION_NOT_COMPLETED_OUTCOME,
        "held_for_review": False,
        "publication_eligible": False,
        "verification_insufficient": True,
        "reason": reason,
        "changed_count": len(changed),
        "warning_flags": [],
        "task_behavior_verification": {
            "status": "attempt_incomplete",
            "task_specific": False,
            "limitation": f"The attempt ended early ({reason}). {checks}",
            **shown,
            **(
                {
                    "earlier_failures": earlier_failures_record(
                        earlier,
                        failing=[
                            *shown.get("new_failures", ()),
                            *shown.get("own_failing_tests", ()),
                            *shown.get("failures_before_task", {}).get("tests", ()),
                        ],
                    )
                }
                if earlier
                else {}
            ),
            **reviewer_request(workspace.ctx),
        },
    }


def execute_iterative_attempt(*, ctx: Any, project_root: Path) -> dict[str, Any]:
    """Produce a candidate for Completion, or end the attempt with its reason."""

    workspace = kept = None
    try:
        workspace = _prepare(ctx, project_root)
        background = _background(ctx) + _continue(ctx, workspace)
        summary = _work(ctx, workspace, background)
        workspace.require_attempt()
        changed = workspace.changed_files()
        if not changed or (
            workspace.continues_finished
            and workspace.content(changed) == workspace.continued
        ):
            raise IterativeStop(
                "iterative_no_effective_change",
                "The model finished without changing the project",
            )
    except (IterativeStop, PathAuthorityError) as exc:
        reason = getattr(exc, "reason", None) or getattr(
            exc, "code", "iterative_failed"
        )
        category = getattr(exc, "category", "validation_failure")
        ctx.db.rollback()
        if workspace and category in _KEEPS_THE_CHANGE:
            kept = _kept_change(workspace, reason)
        message = f"{reason}: {exc}"
        if kept:
            message += (
                f". The change so far is kept ({kept['changed_count']} files). "
                f"{kept['task_behavior_verification']['limitation']} "
                "Use Request Changes to continue it."
            )
        _persist_terminal_execution_failure(
            db=ctx.db,
            session=ctx.session,
            task=ctx.task,
            session_task_link=ctx.session_task_link,
            task_execution_id=ctx.task_execution_id,
            error_message=message,
            failure_category=category,
        )
        return {
            "status": "failed",
            "reason": reason,
            "failure_category": category,
            "kept_change_review": kept,
        }
    workspace.settle()
    said, comparison = workspace.judged_checks() if workspace.checks else ("", None)
    # The comparison takes time in which the operator can stop the attempt.
    workspace.require_attempt()
    failed = [output for passed, output in workspace.checks.values() if not passed]
    stopped = any(passed is None for passed, _ in workspace.checks.values())
    # Older failures and the attempt's own tests are named to the reviewer, as
    # Completion does for its own run. Neither is a passed check.
    judged = comparison is not None and (
        comparison.may_continue or comparison.only_older_failures
    )
    broken = bool(failed) and (stopped or not judged)
    outputs = failed or [output for _, output in workspace.checks.values()]
    ctx.orchestration_state.execution_results = [
        StepResult(
            step_number=1,
            status="failed" if broken else "success",
            output=summary[:2000],
            error_message=said if broken else "",
            baseline_comparison=comparison.to_dict() if comparison else None,
            # Only runs on the final content; none means none.
            verification_output="\n".join(outputs)[-4000:],
            files_changed=changed,
            task_execution_id=ctx.task_execution_id,
            workspace_identity=str(workspace.root),
        )
    ]
    return {"status": "completed"}
