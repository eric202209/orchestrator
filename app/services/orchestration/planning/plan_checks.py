"""Keep only the checks of a Plan that can run here.

Checks are evidence, not part of the change: the Engine verifies every result
itself, with the project's own tests, before anything reaches review.  A check
the contained route cannot run, or a look at the workspace nobody will read, is
therefore left out and reported.  Correct edits are not sent back for it.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any

from app.services.agents.agent_backends import ExecutionTopology
from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.validation.integrity import is_python_test_path
from app.services.orchestration.validation.validator import ValidatorService

_PYTEST_COMMAND = re.compile(r"^(?:\S*python3?\s+-m\s+)?pytest(?:\s|$)")
_TEST_PATH = re.compile(r"[\w./-]+\.py")


def _runs_tests(command: Any, project_dir: Path) -> bool:
    from app.services.orchestration.execution.sandbox_gateway import (
        sandbox_pytest_arguments,
    )

    return sandbox_pytest_arguments(str(command or ""), project_dir) is not None


def _runnable_form(command: str, project_dir: Path) -> str | None:
    """The command, or for a refused pytest call its test files alone."""

    if ValidatorService._route_admits_verification(command, project_dir):
        return command
    if _PYTEST_COMMAND.match(command):
        paths = dict.fromkeys(_TEST_PATH.findall(command))
        plain = " ".join(["python -m pytest", *paths])
        if paths and _runs_tests(plain, project_dir):
            return plain
    return None


def _is_only_a_look(command: str, project_dir: Path) -> bool:
    """A command that neither changes files nor could be meant to."""

    from app.services.orchestration.phases.execution_local_steps import (
        _is_read_only_inspection_command,
        _is_simple_verification_command,
    )

    return not ValidatorService._command_requires_mutation(command) and (
        _is_read_only_inspection_command(command)
        or _is_simple_verification_command(command, project_dir=project_dir)
        or bool(_PYTEST_COMMAND.match(command))
    )


def required_tests(task_text: str, project_dir: Path) -> list[str]:
    """What the Task's required acceptance commands run, as far as it can run here.

    Completion runs these commands itself and decides; it also reports a file
    that is missing or was changed.
    """

    from app.services.orchestration.validation.candidate_checks import (
        independent_acceptance_pytest_commands,
    )

    targets = [
        argument
        for command in independent_acceptance_pytest_commands(task_text).admitted
        for argument in command.pytest_args
        if not argument.startswith("-")
    ]
    return [
        target
        for target in targets
        if (project_dir / target.partition("::")[0]).is_file()
        and _runs_tests(f"python -m pytest {target}", project_dir)
    ]


def _tests_left_out(
    steps: list[dict[str, Any]],
    commands: list[Any],
    project_dir: Path,
    required: list[str],
) -> list[str]:
    """The tests this Plan writes or the Task requires that no command runs.

    A failure seen only after the last step is not repaired any more, so a Plan
    may add checks but not leave these out. When it names no test run at all,
    the project's own tests of the changed source are run beside them. They
    never replace a check: a Plan that writes no test must name one, and one
    that does may avoid a test file that cannot run here.
    """

    from app.services.orchestration.execution.sandbox_gateway import (
        sandbox_pytest_arguments,
    )
    from app.services.orchestration.validation.candidate_checks import (
        existing_regression_tests,
    )

    changed: dict[str, None] = {}
    deleted: set[str] = set()
    for step in steps:
        for operation in step.get("ops") or []:
            if not isinstance(operation, dict):
                continue
            path = strip_current_directory_prefix(str(operation.get("path") or ""))
            if operation.get("op") == "delete_file":
                deleted.add(path)
            elif path:
                deleted.discard(path)
                changed[path] = None
    tests = [path for path in changed if is_python_test_path(path)]
    if tests and not any(_runs_tests(command, project_dir) for command in commands):
        tests += existing_regression_tests(project_dir, list(changed))
    tests += required
    named: list[str] = []
    for command in commands:
        arguments = sandbox_pytest_arguments(str(command or ""), project_dir)
        if arguments is None:
            continue
        targets = [item for item in arguments if not item.startswith("-")]
        named += [item.rstrip("/") for item in targets]
        if not targets:
            return []
    return [
        path
        for path in dict.fromkeys(tests)
        if path not in deleted
        and not any(
            item in {path, "."} or path.startswith((f"{item}/", f"{item}::"))
            for item in named
        )
    ]


def settle_plan_checks(
    plan: Any, *, project_dir: Path, execution_topology: Any, task_text: str = ""
) -> tuple[Any, dict[str, Any]]:
    """Return the Plan with runnable checks only, and what was left out.

    Planning is not asked to run the tests that belong to its change; what its
    own checks leave out of them, or of the tests that ``task_text`` requires,
    is added here. A Plan that changes nothing, or that nothing would check, is
    returned unchanged so that validation states what is missing.
    """

    from app.services.orchestration.execution.sandbox_gateway import (
        sandbox_c2_mode_enabled,
    )

    unchanged: dict[str, Any] = {"changed": False}
    if (
        not sandbox_c2_mode_enabled()
        or not isinstance(plan, list)
        or not all(isinstance(step, dict) for step in plan)
        or not any(step.get("ops") for step in plan)
    ):
        return plan, unchanged
    root = Path(project_dir)
    settled = copy.deepcopy(plan)
    dropped: list[str] = []
    rewritten: list[str] = []
    # An agent runtime judges its own commands; it is only given the test run.
    judged = execution_topology is ExecutionTopology.STRUCTURED_ORCHESTRATOR
    for step in settled if judged else ():
        commands: list[Any] = []
        for command in step.get("commands") or []:
            text = str(command or "").strip()
            runnable = _runnable_form(text, root) if text else None
            if runnable is None and text and _is_only_a_look(text, root):
                dropped.append(text)
                continue
            if runnable is not None and runnable != text:
                rewritten.append(text)
                command = runnable
            if text:
                commands.append(command)
        step["commands"] = commands
        verification = step.get("verification")
        if isinstance(verification, str) and verification.strip():
            text = verification.strip()
            runnable = _runnable_form(text, root)
            if runnable is None:
                dropped.append(text)
            elif runnable != text:
                rewritten.append(text)
            step["verification"] = runnable
            if runnable and not commands and not step.get("ops"):
                # A step that only verifies is executed through its command.
                step["commands"] = [runnable]
    lost = set(dropped)
    kept = [
        step
        for step, original in zip(settled, plan)
        if step.get("ops")
        or step.get("commands")
        or not lost.intersection(
            str(item or "").strip()
            for item in [
                *(original.get("commands") or []),
                original.get("verification"),
            ]
        )
    ]
    commands = [
        command
        for step in kept
        for command in [*(step.get("commands") or []), step.get("verification")]
    ]
    tests = _tests_left_out(kept, commands, root, required_tests(task_text, root))
    command = " ".join(["python -m pytest", *tests])
    if tests and _runs_tests(command, root):
        kept.append(
            {
                "description": "Run the tests of what this Plan changes",
                "commands": [command],
                # Completion and review read a step's evidence from here. The
                # command still runs once.
                "verification": command,
                "expected_files": [],
            }
        )
    elif not any(_runs_tests(command, root) for command in commands):
        return plan, unchanged
    added = [step for step in kept if not any(step is own for own in settled)]
    if not dropped and not rewritten and len(kept) == len(plan):
        return plan, unchanged
    for position, step in enumerate(kept, start=1):
        step["step_number"] = position
    return kept, {
        "changed": True,
        "not_runnable_here": dropped[:10],
        "rewritten": rewritten[:10],
        "test_run_added": [command for step in added for command in step["commands"]],
        "steps_before": len(plan),
        "steps_after": len(kept),
    }
