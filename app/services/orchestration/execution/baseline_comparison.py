"""Failing contained tests compared with the attempt's original project.

A project may have tests that already fail in the Sandbox. When a contained
pytest check fails, the same files are tested on the pre-run snapshot, which is
the original project for every attempt, first or later. The evidence is taken
anew per attempt, so it never describes another source, configuration or
dependency state.

Only tests that fail the same way before and after are set aside, and only when
they do not reach anything the attempt changed and the Task does not require
them. A module that the Sandbox does not have is no reason to change the code
either, whatever such a test would reach. An older failure can also break the
tests that run after it; an added test it breaks is judged on its own.
Everything that cannot be established counts as a failure of the candidate.
"""

from __future__ import annotations

import ast
import base64
import json
import re
import shutil
import tempfile
import zlib
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Optional

from app.services.workspace.control_state_paths import CONTROL_STATE_DIR_NAME
from app.services.workspace.workspace_paths import RUNTIME_METADATA_FILENAME

# The line ``sandbox_outcome_report`` adds to a run that was asked for outcomes.
_OUTCOMES_LINE = re.compile(r"(?m)^test-outcomes:(\S+)$")
_MAX_OUTCOMES_BYTES = 32 * 1024 * 1024
_MISSING_FIXTURE = re.compile(r"fixture '(.+)' not found")
_LISTED_TESTS = 20
_OWN_REPORT_CHARS = 2000


@dataclass(frozen=True)
class PytestReport:
    passed: frozenset[str]
    # Test ID -> its (outcome, exception type) pairs.
    failures: Mapping[str, frozenset[tuple[str, str]]]
    # Skipped, or expected to fail.
    other: frozenset[str]
    # Failing test -> the modules it did not find, when that is all it reports.
    missing_modules: Mapping[str, frozenset[str]] = field(default_factory=dict)


def parse_report(output: str) -> Optional[PytestReport]:
    """The outcomes one run reported; None unless they are complete.

    A run that was stopped, cut off or whose pytest crashed has no such report.
    """

    from app.services.orchestration.diagnostics.debug_feedback import pytest_stopped

    lines = _OUTCOMES_LINE.findall(str(output or ""))
    if len(lines) != 1 or pytest_stopped(output):
        return None
    try:
        unpacker = zlib.decompressobj()
        raw = unpacker.decompress(
            base64.b64decode(lines[0], validate=True), _MAX_OUTCOMES_BYTES
        )
        if not unpacker.eof:
            return None
        reported = json.loads(raw)
        passed = {test for (test,) in reported["passed"]}
        other = {
            test
            for name in ("skipped", "xfailed", "xpassed")
            for (test,) in reported[name]
        }
        failures: dict[str, set[tuple[str, str]]] = {}
        missing: dict[str, set[str]] = {}
        for name in ("failed", "error"):
            for test, kind, module in reported[name]:
                # pytest shows the same failed assertion either way.
                kind = "AssertionError" if kind == "assert" else kind
                failures.setdefault(test, set()).add((name.upper(), kind))
                missing.setdefault(test, set()).add(module)
    except (ValueError, zlib.error, LookupError, TypeError, AttributeError):
        return None
    return PytestReport(
        frozenset(passed - other - set(failures)),
        {test: frozenset(found) for test, found in failures.items()},
        frozenset(other - set(failures)),
        {test: frozenset(names) for test, names in missing.items() if all(names)},
    )


@dataclass(frozen=True)
class BaselineComparison:
    # ``baseline_passed``, ``same_failures``, ``changed_failures``,
    # ``indeterminate`` or ``no_comparable_baseline``.
    relation: str
    # Fail exactly as before and do not reach anything the attempt changed.
    established: tuple[str, ...] = ()
    # Fail as before, but the changed code or the Task is involved.
    relevant: tuple[str, ...] = ()
    # New or different failures, and tests that no longer run or pass.
    new: tuple[str, ...] = ()
    not_run: tuple[str, ...] = ()
    resolved: tuple[str, ...] = ()
    # Tests the original project does not have, which pass.
    added_passed: tuple[str, ...] = ()
    # Those of them that only pass without the older failures before them.
    passed_alone: tuple[str, ...] = ()
    errors: Mapping[str, str] = field(default_factory=dict)
    # In files the attempt did not change: failed, and passed when the same check
    # was repeated on the same candidate. The changed code may still be the cause.
    unsteady: tuple[str, ...] = ()
    # Added by this attempt and still failing when nothing repairs it any more,
    # while every test the original project has gives its earlier result.
    own_failures: tuple[str, ...] = ()
    # What those tests report on this very candidate.
    own_report: str = ""
    # Why a repair for those tests was not applied, for the reviewer.
    repair_not_applied: str = ""
    # Modules and fixtures that older failures miss here, before and after.
    missing: tuple[str, ...] = ()
    # Original tests that are gone under their name because the attempt edited
    # them. What they checked is asked of their original version, not of this run.
    rewritten: tuple[str, ...] = ()
    # Those of ``new`` that only report a module neither the Sandbox nor the
    # project has: whether the changed code works with it is not known here.
    lacking: tuple[str, ...] = ()
    lacking_modules: tuple[str, ...] = ()
    # The run on the change gave no complete result although one on the original
    # did: ``time_limit``, ``ended`` or ``passed_when_repeated``.
    no_result: str = ""
    # The test that was running at the time limit, if the Gateway could tell.
    no_result_at: str = ""
    # What that run was asked for.
    selected: tuple[str, ...] = ()

    @property
    def no_regression(self) -> bool:
        return (
            bool(self.established)
            and self.relation != "indeterminate"
            and not (self.relevant or self.new or self.not_run)
        )

    @property
    def may_continue(self) -> bool:
        """The attempt goes on, to a review: no case is a passed check."""

        return self.no_regression or bool(self.unsteady or self.own_failures)

    @property
    def only_older_failures(self) -> bool:
        """No failure is new, whether or not the change may reach the old ones."""

        return bool(self.established or self.relevant) and not (
            self.new or self.not_run or self.own_failures or self.unsteady
        )

    def to_dict(self) -> dict[str, Any]:
        def rows(tests: Iterable[str]) -> list[list[str]]:
            return [
                [*test.partition("::")[::2], self.errors.get(test, "")]
                for test in list(tests)[:_LISTED_TESTS]
            ]

        failing = [test for test in self.new if test not in self.lacking]
        older = [*self.relevant, *self.established]
        # How many of each a list of this length leaves out.
        not_named = {
            name: len(tests) - _LISTED_TESTS
            for name, tests in (
                ("new", failing),
                ("own_failures", self.own_failures),
                ("not_run", self.not_run),
                ("lacking", self.lacking),
                ("older", older),
            )
            if len(tests) > _LISTED_TESTS
        }
        # Enough to run them all again when the names alone are not.
        files = {
            test.partition("::")[0]
            for name, tests in (
                ("new", failing),
                ("own_failures", self.own_failures),
                ("older", older),
            )
            if name in not_named
            for test in tests
        }
        return {
            "not_named": not_named,
            "failing_files": sorted({*files, *self.selected}),
            "no_result": self.no_result,
            "no_result_at": self.no_result_at,
            "relation": self.relation,
            "no_regression": self.no_regression,
            "failures": rows([*self.relevant, *self.established]),
            "failure_count": len(self.relevant) + len(self.established),
            "relevant": rows(self.relevant),
            # Listed first: what is known to fail, before what cannot run here.
            "new": rows(sorted(self.new, key=lambda test: test in self.lacking)),
            "not_run": rows(self.not_run),
            "resolved": rows(self.resolved),
            "added_passed": rows(self.added_passed),
            "passed_alone": rows(self.passed_alone),
            "unsteady": rows(self.unsteady),
            "own_failures": rows(self.own_failures),
            "own_failure_report": self.own_report,
            "repair_not_applied": self.repair_not_applied,
            "missing": list(self.missing[:_LISTED_TESTS]),
            "rewritten": rows(self.rewritten),
            "lacking": rows(self.lacking),
            "lacking_modules": list(self.lacking_modules[:_LISTED_TESTS]),
            "only_older_failures": self.only_older_failures,
        }


def _absent_module(places: Iterable[Path]) -> Callable[[str], bool]:
    """Whether an import finds a module in none of these project folders."""

    roots = [root / folder for root in places for folder in ("", "src")]

    def absent(module: str) -> bool:
        name = module.partition(".")[0]
        return not any(
            (root / name).exists() or (root / f"{name}.py").exists() for root in roots
        )

    return absent


def compare_reports(
    before: PytestReport,
    after: PytestReport,
    *,
    relevant_tests: Iterable[str] = (),
    absent: Callable[[str], bool] = lambda _module: False,
) -> BaselineComparison:
    unchanged = {
        test
        for test, found in after.failures.items()
        if before.failures.get(test) == found
    }
    relevant = unchanged & set(relevant_tests)
    new = set(after.failures) - unchanged
    known = before.passed | set(before.failures)
    ran = after.passed | set(after.failures)
    # A file that could not be imported before, and whose tests now run.
    imported = {
        test
        for test in set(before.failures) - ran
        if "::" not in test and any(item.startswith(f"{test}::") for item in ran)
    }
    not_run = known - ran - imported
    resolved = set(before.failures) & after.passed | imported
    lacking = {
        test
        for test in new
        if (modules := after.missing_modules.get(test)) and all(map(absent, modules))
    }
    return BaselineComparison(
        relation="changed_failures" if new or not_run or resolved else "same_failures",
        established=tuple(sorted(unchanged - relevant)),
        relevant=tuple(sorted(relevant)),
        new=tuple(sorted(new)),
        not_run=tuple(sorted(not_run)),
        resolved=tuple(sorted(resolved)),
        added_passed=tuple(sorted(after.passed - known)),
        lacking=tuple(sorted(lacking)),
        lacking_modules=tuple(
            sorted({name for test in lacking for name in after.missing_modules[test]})
        ),
        missing=tuple(
            sorted(
                {
                    *(
                        f"module {module}"
                        for test in unchanged
                        for module in after.missing_modules.get(test, ())
                    ),
                    *(
                        f"fixture {found[1]}"
                        for test in unchanged
                        for _outcome, error in after.failures[test]
                        if (found := _MISSING_FIXTURE.fullmatch(error))
                    ),
                }
            )
        ),
        errors={
            test: ", ".join(sorted({error for _outcome, error in found if error}))
            for report in (before, after)
            for test, found in report.failures.items()
        },
    )


def _broken_by_older_failures(
    comparison: BaselineComparison, before: PytestReport, after: PytestReport
) -> list[str]:
    """The new failures, when an older one may have caused every one of them.

    Only tests the original project does not have, and only with the exception
    types that its failing tests raise in the same run.
    """

    known = before.passed | before.other | set(before.failures)
    kinds = {
        error
        for test in comparison.established
        for _outcome, error in after.failures[test]
        if error
    }
    explained = all(
        test not in known
        and all(error in kinds for _outcome, error in after.failures[test])
        for test in comparison.new
    )
    if comparison.relevant or comparison.not_run or not explained:
        return []
    return _one_by_one(comparison.new)


def _one_by_one(tests: Iterable[str]) -> list[str]:
    """Tests as pytest arguments; empty when the Sandbox cannot take them."""

    tests = list(tests)
    fits = len(tests) <= _LISTED_TESTS and all(len(test) <= 500 for test in tests)
    return tests if fits else []


def _definitions(
    path: str, source: bytes
) -> dict[tuple[str, str], tuple[set, set, str]]:
    """``(file, name) -> (names it is reached by, names it uses, content)``."""

    found: dict[tuple[str, str], tuple[set, set, str]] = {}

    def used(nodes: Iterable[ast.AST]) -> set[str]:
        names: set[str] = set()
        for node in (child for root in nodes for child in ast.walk(root)):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.arg):
                names.add(node.arg)  # a test requests its fixtures this way
            elif isinstance(node, ast.alias):
                names.add(node.name.rpartition(".")[2])
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                # Command names and patched attributes are given as text.
                names.add(node.value.rpartition(".")[2])
        return names

    def add(name: str, reached_by: set[str], nodes: list[ast.AST]) -> None:
        content = "\n".join(ast.dump(node) for node in nodes)
        known = found.get((path, name))
        if known:  # overloads and conditional definitions share one entry
            reached_by |= known[0]
            nodes_used, content = known[1] | used(nodes), known[2] + content
        else:
            nodes_used = used(nodes)
        found[(path, name)] = (reached_by, nodes_used, content)

    def visit(body: Iterable[ast.stmt], prefix: str, owner: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = node.name
                special = owner and name.startswith("__") and name.endswith("__")
                add(prefix + name, {owner if special else name}, [node])
            elif isinstance(node, ast.ClassDef):
                add(
                    prefix + node.name,
                    {node.name},
                    [*node.bases, *node.keywords, *node.decorator_list],
                )
                visit(node.body, f"{prefix}{node.name}::", node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if alias.asname:
                        add(f"{prefix}import {alias.asname}", {alias.asname}, [alias])
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                visit(ast.iter_child_nodes(node), prefix, owner)
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                names = {
                    item.id
                    for target in targets
                    for item in ast.walk(target)
                    if isinstance(item, ast.Name)
                }
                for name in names:
                    add(prefix + name, {name}, [node])

    visit(ast.parse(source).body, "", "")
    return found


def tests_reaching_changes(
    before: Mapping[str, bytes],
    after: Mapping[str, bytes],
    tests: Iterable[str],
    *,
    task_text: str = "",
) -> set[str]:
    """Those of ``tests`` that may exercise something the attempt changed.

    By name, over the whole project, so it finds too much rather than too
    little. A test the Task names counts, and a file that cannot be read makes
    every test count.
    """

    tests = set(tests)
    try:
        old, new = (
            {
                key: value
                for path, source in files.items()
                if path.endswith(".py")
                for key, value in _definitions(path, source).items()
            }
            for files in (before, after)
        )
    except (SyntaxError, ValueError, RecursionError):
        return tests
    reached: set[tuple[str, str]] = set()
    names: set[str] = set()
    for key in {*old, *new}:
        if (key in old) != (key in new) or old[key][2] != new[key][2]:
            reached.add(key)
            names |= (new.get(key) or old[key])[0]
    pending = set(new) - reached
    grew = True
    while grew:
        found = {key for key in pending if new[key][1] & names}
        pending -= found
        reached |= found
        added = {name for key in found for name in new[key][0]} - names
        names |= added
        grew = bool(added)
    words = set(re.findall(r"\w+", task_text))

    def reaches(test: str) -> bool:
        path, _, name = test.partition("[")[0].partition("::")
        if not name:
            return True  # a file that could not be imported: any reason may do
        return (path, name) in reached or name.rpartition("::")[2] in words

    return {test for test in tests if reaches(test)}


def _need_an_absent_module(
    before: PytestReport,
    after: PytestReport,
    places: Iterable[Path],
    *,
    task_text: str,
) -> set[str]:
    """Tests that only miss a module or fixture neither state of the project has.

    The Sandbox does not install the project, so a plugin it registers by name
    is missing there too. No edit of the change corrects that. A module, fixture
    or test the Task names, or a module where an import finds it, is not such a
    case.
    """

    words = set(re.findall(r"\w+", task_text))
    not_in_project = _absent_module(places)

    def absent(module: str) -> bool:
        return module.partition(".")[0] not in words and not_in_project(module)

    def fixtures(report: PytestReport, test: str) -> set[str]:
        """The fixtures pytest did not find, when that is all the test reports."""

        found = [
            _MISSING_FIXTURE.fullmatch(error)
            for _outcome, error in report.failures.get(test, ())
        ]
        return {match[1] for match in found if match} if all(found) else set()

    return {
        test
        for test in after.failures
        if test.partition("[")[0].rpartition("::")[2] not in words
        and (
            (
                (modules := after.missing_modules.get(test))
                and before.missing_modules.get(test) == modules
                and all(map(absent, modules))
            )
            or (
                (names := fixtures(after, test))
                and fixtures(before, test) == names
                and not names & words
            )
        )
    }


_CACHE: "OrderedDict[tuple, Any]" = OrderedDict()


def _known_unfinished(context: Any, digest: str) -> dict[str, str]:
    """Own tests that never finished on this very candidate, with their record.

    Waiting for them again could only cost the whole time limit once more.
    """

    return _remembered((context.task_execution_id, digest, "unfinished"), dict)


def known_endless_run(
    context: Any, *, project_dir: Path, pytest_args: Iterable[str]
) -> str:
    """The record of an own test in this run that is known never to finish."""

    from app.services.orchestration.execution.sandbox_gateway import (
        SandboxSnapshotRejected,
        build_workspace_snapshot,
    )

    try:
        digest = build_workspace_snapshot(Path(project_dir))[1]
    except (SandboxSnapshotRejected, OSError):
        return ""
    arguments = list(pytest_args)
    if any(re.match(r"-[km]|--(?:deselect|ignore)", value) for value in arguments):
        # Whether the run includes that test is for pytest to decide.
        return ""
    for test, record in _known_unfinished(context, digest).items():
        if any(
            test == value or test.startswith((f"{value}::", f"{value}["))
            for value in arguments
        ):
            return record
    return ""


def _remembered(key: tuple, produce: Any) -> Any:
    """Completion repeats the last Step's check on an unchanged candidate."""

    if key not in _CACHE:
        value = produce()
        if value is None:
            return None
        _CACHE[key] = value
        while len(_CACHE) > 32:
            _CACHE.popitem(last=False)
    return _CACHE[key]


def _failed_in_unchanged_files(original: Path, root: Path, output: str) -> list[str]:
    """Every failed test, if no file that holds one was changed; else nothing."""

    from app.services.orchestration.diagnostics.debug_feedback import repair_progress

    progress = repair_progress(output)
    failing = sorted(progress.failing) if progress else []
    try:
        unchanged = all(
            (original / path).read_bytes() == (root / path).read_bytes()
            for path in {test.partition("::")[0] for test in failing}
        )
    except OSError:
        return []
    return failing if unchanged else []


def _failures_now_pass(before: str, exit_code: int | None, after: str) -> bool:
    """Whether every failure became a pass: not skipped, and none missing."""

    from app.services.orchestration.diagnostics.debug_feedback import pytest_totals

    expected, observed = pytest_totals(before), pytest_totals(after)
    if exit_code != 0 or not expected or not observed:
        return False
    failed = expected.pop("failed", 0) + expected.pop("error", 0)
    expected["passed"] = expected.get("passed", 0) + failed
    # Warnings and subtests are not test cases.
    cases = ("passed", "skipped", "deselected", "xfailed", "xpassed")
    return all(expected.get(name, 0) == observed.get(name, 0) for name in cases)


# The failure record the Gateway writes for the test a stopped run was in.
_HANGING_TEST = re.compile(
    r"^=== FAILURES ===\n____ (\w+) ____\n(\S+?):\d+: in \w+$", re.MULTILINE
)


def _running_at_the_limit(output: str) -> str:
    """The test a stopped run was in, by the Gateway's own record of it."""

    found = _HANGING_TEST.search(output)
    return f"{found[2]}::{found[1]}" if found else ""


def hanging_own_test(output: str, original: Path, project_dir: Path) -> str:
    """The test this attempt added that never finished, or an empty string."""

    from app.services.orchestration.validation.integrity import generated_tests

    found = _HANGING_TEST.search(output)
    if found is None:
        return ""
    name, path = found.groups()
    own = [
        test
        for _path, test in generated_tests(project_dir, original, [path])
        if test.rpartition(".")[2] == name
    ]
    return f"{path}::{own[0].replace('.', '::')}" if len(own) == 1 else ""


def failures_beside_hanging_test(
    context: Any, *, project_dir: Path, pytest_args: Iterable[str], output: str
) -> Optional[tuple[str, Any]]:
    """What the run reports beside the attempt's own test that never finished.

    The run ended at that test, so Repair would learn of the other failures only
    after using a round on it. None when it is no such test or a second one hangs.
    """

    from app.services.orchestration.diagnostics.debug_feedback import (
        RepairProgress,
        repair_progress,
    )
    from app.services.orchestration.execution.runtime import pre_run_baseline
    from app.services.orchestration.execution.sandbox_gateway import (
        C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        SandboxSnapshotRejected,
        build_workspace_snapshot,
        run_contained_tool,
    )

    recorded = pre_run_baseline(project_dir, context.task_id, context.task_execution_id)
    if not recorded or not Path(recorded["snapshot_path"]).is_dir():
        return None
    original = Path(recorded["snapshot_path"]).resolve()
    hanging = hanging_own_test(output, original, Path(project_dir))
    if not hanging:
        return None
    try:
        digest = build_workspace_snapshot(Path(project_dir))[1]
        _known_unfinished(context, digest)[hanging] = output
        exit_code, others = run_contained_tool(
            replace(context, verification_stage="baseline_comparison"),
            "pytest",
            [*pytest_args, f"--deselect={hanging}"],
            Path(project_dir),
            C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        )
    except (SandboxSnapshotRejected, OSError):
        return None
    if exit_code == 0:
        note = f"[Every other test of this run passes; only {hanging} never ends]"
        return f"{output}\n{note}", RepairProgress(
            True, frozenset({hanging}), frozenset({hanging})
        )
    progress = repair_progress(others) if exit_code == 1 else None
    if progress is None or not progress.collected:
        return None
    unreached = progress.unreached
    return f"{output}\n{others}", RepairProgress(
        True,
        progress.failing | {hanging},
        None if unreached is None else unreached | {hanging},
    )


def _without_rewritten(
    comparison: BaselineComparison,
    after: PytestReport,
    *,
    original: Path,
    project_dir: Path,
) -> BaselineComparison:
    """Tell a test the attempt renamed, moved or merged from one that broke.

    Such a test has no result under its old name. That is not a pass: Completion
    runs its original version on the changed code. A test that is still there and
    is skipped now did not move.
    """

    from app.services.orchestration.validation.integrity import generated_tests

    paths = {test.partition("::")[0] for test in comparison.not_run}
    edited = generated_tests(original, project_dir, paths)

    def rewritten(test: str) -> bool:
        path, _, name = test.partition("[")[0].partition("::")
        return (path, name.replace("::", ".")) in edited and not any(
            item.partition("[")[0] == f"{path}::{name}" for item in after.other
        )

    found = tuple(filter(rewritten, comparison.not_run))
    if not found:
        return comparison
    return replace(
        comparison,
        not_run=tuple(test for test in comparison.not_run if test not in found),
        rewritten=found,
    )


def _only_own_tests_fail(
    comparison: BaselineComparison,
    before: PytestReport,
    after: PytestReport,
    *,
    original: Path,
    project_dir: Path,
) -> bool:
    """Whether every new failure is a test this attempt added.

    An added test is evidence of the candidate, not an authority on the Task:
    it or the change may be wrong. That is left to a review only when each
    original test has its earlier result. Whether another added test passes says
    nothing about this one, and publication waits for all of them.
    """

    from app.services.orchestration.validation.integrity import generated_tests

    known = before.passed | before.other | set(before.failures)
    if (
        not comparison.new
        or comparison.relevant
        or comparison.not_run
        or not before.other <= after.passed | after.other | set(comparison.rewritten)
        or not before.passed <= after.passed | set(comparison.rewritten)
        or known & set(comparison.new)
    ):
        return False
    failed = {
        (path, name.partition("[")[0].replace("::", "."))
        for path, _, name in (test.partition("::") for test in comparison.new)
    }
    return failed <= generated_tests(
        project_dir, original, {path for path, _name in failed}
    )


def compare_with_original_project(
    context: Any,
    *,
    project_dir: Path,
    pytest_args: Iterable[str],
    output: str = "",
    repair_is_over: bool = False,
) -> Optional[BaselineComparison]:
    """Compare a failed contained check with the attempt's original project.

    ``output`` is what the failed check reported. If the original passes and only
    tests in unchanged files failed, the check is repeated once. Passing then
    shows an inconsistent result, not that the change is unrelated to it.

    With ``repair_is_over`` failures of only the attempt's own tests are left to
    the review too. Before that they are what Debug Repair corrects.

    None when the attempt has no original snapshot or a contained run was
    refused. At most two runs. When repair is over, one more for the report of
    those tests and one past each of at most two that never finish.
    """

    from app.models import Task
    from app.services.orchestration.execution.runtime import pre_run_baseline
    from app.services.orchestration.execution.sandbox_gateway import (
        C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        SandboxSnapshotRejected,
        build_workspace_snapshot,
        run_contained_tool,
    )
    from app.services.orchestration.validation.candidate_checks import (
        required_tests,
    )

    root = Path(project_dir)
    pytest_args = list(pytest_args)
    recorded = pre_run_baseline(root, context.task_id, context.task_execution_id)
    original = Path(recorded["snapshot_path"]) if recorded else None
    if original is None or not original.is_dir():
        return None
    original = original.resolve()
    targets = list(
        dict.fromkeys(
            argument.partition("::")[0]
            for argument in pytest_args
            if not argument.startswith("-")
        )
    )
    known_targets = [target for target in targets if (original / target).exists()]
    only_new_files = bool(targets) and not known_targets
    if only_new_files and not repair_is_over:
        return BaselineComparison("no_comparable_baseline")
    try:
        entries = {place: build_workspace_snapshot(place) for place in (original, root)}
    except (SandboxSnapshotRejected, OSError):
        return None

    def contained(
        place: Path, args: list[str], *, report_outcomes: bool = False
    ) -> Optional[tuple[int | None, str]]:
        try:
            return run_contained_tool(
                replace(context, verification_stage="baseline_comparison"),
                "pytest",
                args,
                place,
                C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
                report_outcomes=report_outcomes,
            )
        except OSError:
            return None

    def run(place: Path, selected: list[str]) -> Optional[tuple[int | None, Any]]:
        ran = run_and_name(place, selected)
        return None if ran is None else ran[:2]

    def run_and_name(place: Path, selected: list[str]) -> Optional[tuple]:
        # One file that cannot be imported must not hide what the others show.
        arguments = [
            *selected,
            *(["--continue-on-collection-errors"] if repair_is_over else []),
        ]

        def produce() -> Optional[tuple]:
            ran = contained(place, arguments, report_outcomes=True)
            if ran is None:
                return None
            stopped = ran[0] is None
            hanging = hanging_own_test(ran[1], original, root) if stopped else ""
            return (
                ran[0],
                parse_report(ran[1]),
                hanging,
                ran[1] if hanging else "",
                _running_at_the_limit(ran[1]) if stopped else "",
            )

        key = (context.task_execution_id, entries[place][1], tuple(arguments))
        return _remembered(key, produce)

    unfinished = _known_unfinished(context, entries[root][1]) if repair_is_over else {}

    def without_result(
        compared: BaselineComparison, ran: tuple[int | None, Any, str]
    ) -> BaselineComparison:
        """The original gave a result and this candidate none that compares.

        A limit of the Sandbox ends a run as well as a fault of the change does,
        so this names no failure and no cause.
        """

        how = {None: "time_limit", 0: "passed_when_repeated"}.get(ran[0], "ended")
        return replace(
            compared, no_result=how, no_result_at=ran[2], selected=tuple(targets)
        )

    def run_candidate() -> Optional[tuple[int | None, Any, str]]:
        """The candidate's run; when repair is over, past own tests that hang."""

        while True:
            ran = run_and_name(
                root, [*targets, *(f"--deselect={t}" for t in unfinished)]
            )
            if ran is None:
                return None
            exit_code, report, hanging, reported, at = ran
            if not (repair_is_over and hanging) or len(unfinished) >= 2:
                break
            unfinished[hanging] = reported
        # What is left may pass; the tests that never finished did not.
        return (1 if unfinished and exit_code == 0 else exit_code), report, at

    def left_to_review(compared: BaselineComparison) -> Optional[BaselineComparison]:
        from app.services.orchestration.diagnostics.debug_feedback import (
            pytest_failure_excerpt,
        )

        compared = replace(compared, new=tuple(sorted({*compared.new, *unfinished})))
        if not repair_is_over or not _only_own_tests_fail(
            compared, before, after, original=original, project_dir=root
        ):
            return None
        reports = list(unfinished.values())
        others = _one_by_one(test for test in compared.new if test not in unfinished)
        shown = contained(root, ["-q", "--tb=short", *others]) if others else None
        if shown is not None:
            reports.append(shown[1])
        return replace(
            compared,
            new=(),
            own_failures=compared.new,
            own_report=pytest_failure_excerpt(*reports)[:_OWN_REPORT_CHARS],
        )

    if only_new_files:
        # The original project has none of these tests: nothing can regress.
        baseline = (0, PytestReport(frozenset(), {}, frozenset()))
    else:
        baseline = run(original, known_targets)
    if baseline is None:
        return None
    exit_code, before = baseline
    relation = "no_comparable_baseline" if only_new_files else "baseline_passed"
    if exit_code == 0:
        failed = _failed_in_unchanged_files(original, root, output)
        repeated = contained(root, pytest_args) if failed else None
        passed_now = repeated is not None and _failures_now_pass(output, *repeated)
        result = BaselineComparison(
            relation, unsteady=tuple(failed) if passed_now else ()
        )
        if passed_now or not repair_is_over or before is None:
            return result
        candidate = run_candidate()
        if candidate is None:
            return result
        exit_code, after, _at = candidate
        if exit_code != 1 or after is None:
            return without_result(result, candidate)
        compared = _without_rewritten(
            compare_reports(before, after, absent=_absent_module((original, root))),
            after,
            original=original,
            project_dir=root,
        )
        return replace(left_to_review(compared) or compared, relation=relation)
    if exit_code != 1:
        # Not collected, not started or out of time: it says nothing.
        return BaselineComparison("no_comparable_baseline")
    # Nothing passed there: the place itself may be broken. For the review the
    # equal failures are still named, but they allow nothing to continue.
    conclusive = before is not None and bool(before.passed)
    if before is None or not (conclusive or (repair_is_over and before.failures)):
        return BaselineComparison("indeterminate")
    candidate = run_candidate()
    if candidate is None:
        return None
    exit_code, after, _at = candidate
    if exit_code != 1 or after is None:
        return without_result(BaselineComparison("indeterminate"), candidate)

    before_files, after_files = (
        {
            str(entry["path"]): base64.b64decode(str(entry["content"]))
            for entry in entries[place][0]
        }
        for place in (original, root)
    )
    task = (
        context.db.query(Task.title, Task.description)
        .filter(Task.id == context.task_id)
        .first()
    )
    # A required test that still fails is what the Task asks for, not an older
    # failure to set aside, also when the change is in the wrong place.
    required = required_tests(str(task[1] or "") if task else "", original)
    task_text = " ".join(str(part or "") for part in task or ())
    comparison = compare_reports(
        before,
        after,
        absent=_absent_module((original, root)),
        relevant_tests={
            *(
                tests_reaching_changes(
                    before_files, after_files, before.failures, task_text=task_text
                )
                - _need_an_absent_module(
                    before, after, (original, root), task_text=task_text
                )
            ),
            *(
                test
                for test in before.failures
                if any(
                    test == item or test.startswith((f"{item}::", f"{item}["))
                    for item in required
                )
            ),
        },
    )
    comparison = _without_rewritten(
        comparison, after, original=original, project_dir=root
    )
    if not conclusive:
        return replace(
            comparison,
            relation="indeterminate",
            new=tuple(sorted({*comparison.new, *unfinished})),
        )
    alone = _broken_by_older_failures(comparison, before, after)
    result = run(root, alone) if alone else None
    if (
        result is None
        or result[0] != 0
        or result[1] is None
        or result[1].passed != set(alone)
    ):
        return left_to_review(comparison) or replace(
            comparison, new=tuple(sorted({*comparison.new, *unfinished}))
        )
    return replace(
        comparison,
        new=tuple(sorted(unfinished)),
        added_passed=tuple(sorted({*comparison.added_passed, *alone})),
        passed_alone=tuple(alone),
    )


# At a project's root: packages, history and the Orchestrator's own records.
_NOT_COPIED = frozenset(
    {".git", ".venv", "venv", "node_modules"}
    | {CONTROL_STATE_DIR_NAME, RUNTIME_METADATA_FILENAME}
)


@contextmanager
def original_with_tests(
    original: Path, project_dir: Path, paths: Iterable[str]
) -> Iterator[Path]:
    """A copy of ``original`` with only these files as they are in ``project_dir``.

    A file that ``project_dir`` does not have is absent from the copy too.
    """

    with tempfile.TemporaryDirectory(
        prefix="generated-test-baseline-", ignore_cleanup_errors=True
    ) as directory:
        root = Path(directory).resolve() / "baseline"
        # Links stay links, and no test file is read or written through one.
        shutil.copytree(
            original,
            root,
            symlinks=True,
            ignore=lambda folder, names: (
                _NOT_COPIED & set(names) if Path(folder) == original else set()
            ),
        )
        for path in paths:
            source, target = project_dir / path, root / path
            if (
                source.resolve() != project_dir.resolve() / path
                or target.resolve() != target
            ):
                raise OSError(f"test path uses a symbolic link: {path}")
            if not source.is_file():
                target.unlink(missing_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        yield root


def added_tests_failing_alike(
    context: Any, *, project_dir: Path, pytest_args: Iterable[str], output: str
) -> list[str]:
    """Added tests that fail with the same report on the original source.

    What such a test reports does not depend on the Task's changes: they do not
    reach it, or it expects something else of what the project already did.
    Which of the two is left open. Empty when nothing could be established.
    """

    from app.services.orchestration.diagnostics.debug_feedback import failure_reports
    from app.services.orchestration.execution.runtime import pre_run_baseline
    from app.services.orchestration.execution.sandbox_gateway import (
        C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        run_contained_tool,
    )
    from app.services.orchestration.validation.integrity import (
        generated_tests,
        is_python_test_path,
        python_test_files,
    )

    failed = failure_reports(output)
    recorded = pre_run_baseline(project_dir, context.task_id, context.task_execution_id)
    if not failed or not recorded or not Path(recorded["snapshot_path"]).is_dir():
        return []
    original = Path(recorded["snapshot_path"]).resolve()
    changed = [
        path
        for path in python_test_files(project_dir)
        if not (
            (original / path).is_file()
            and (original / path).read_bytes() == (project_dir / path).read_bytes()
        )
    ]
    added = {name for _path, name in generated_tests(project_dir, original, changed)}
    failed = {
        name: report
        for name, report in failed.items()
        if name.partition("[")[0] in added
    }
    if not failed:
        return []
    try:
        with original_with_tests(original, project_dir, changed) as root:
            exit_code, before = run_contained_tool(
                replace(context, verification_stage="baseline_comparison"),
                "pytest",
                list(pytest_args),
                root,
                C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
            )
    except OSError:
        return []
    known = failure_reports(before) if exit_code == 1 else {}
    return sorted(name for name, report in failed.items() if known.get(name) == report)


def changed_test_support(
    original: Path, project_dir: Path, changed: Iterable[str]
) -> dict[str, str]:
    """Changed files that may decide how original tests run, and where those are.

    The tests an attempt adds or edits are its own. What surrounds them reaches
    the project's tests too: fixtures, plugins, helpers and pytest settings.
    """

    from app.services.orchestration.execution.sandbox_dependencies import (
        pytest_configuration,
    )
    from app.services.orchestration.execution.sandbox_gateway import (
        PYTEST_CONFIG_FILES,
    )
    from app.services.orchestration.execution.structured_op_repair import (
        changes_test_support,
        fixture_names,
    )
    from app.services.orchestration.planning.orientation_import_facts import (
        is_test_path,
    )
    from app.services.orchestration.validation.integrity import (
        is_python_test_path,
        python_files,
    )

    def read(root: Path, path: str) -> bytes | None:
        return (root / path).read_bytes() if (root / path).is_file() else None

    found: dict[str, str] = {}
    fixtures: frozenset[str] | None = None
    for path in changed:
        folder, _, name = path.rpartition("/")
        before, after = read(original, path), read(project_dir, path)
        if before == after:
            continue
        if name in PYTEST_CONFIG_FILES:
            if pytest_configuration(path, before) != pytest_configuration(path, after):
                found[path] = folder
        elif name == "conftest.py":
            found[path] = folder
        elif is_python_test_path(path, original, project_dir):
            if before is None:
                # Its own tests, but a plugin it names is loaded for all.
                if b"pytest_plugins" in (after or b""):
                    found[path] = ""
            elif after is not None:
                if fixtures is None:
                    fixtures = fixture_names(
                        (project_dir / item).read_bytes()
                        for item in python_files(project_dir)
                        if (project_dir / item).is_file()
                    )
                if changes_test_support(before, after, fixtures):
                    found[path] = path
        elif path.endswith(".py") and before is not None and is_test_path(path):
            found[path] = ""
    return found


def original_tests_with_original_support(
    original: Path,
    project_dir: Path,
    changed: Iterable[str],
    run: Callable[[tuple[str, ...], Path], tuple[int | None, str]],
) -> Optional[dict[str, Any]]:
    """Whether original tests pass only because of how the attempt set them up.

    The changed code is tested once more with the project's own test support. A
    test the attempt left alone that then fails, or that no longer runs with the
    attempt's support, was not passed by the code. None when no such support was
    changed or it makes no difference.
    """

    from app.services.orchestration.validation.integrity import (
        generated_tests,
        is_python_test_path,
    )

    changed = list(changed)
    support = changed_test_support(original, project_dir, changed)
    if not support:
        return None
    record: dict[str, Any] = {"paths": sorted(support), "tests": []}
    places = sorted(set(support.values()))
    targets = () if "" in places else tuple(places)
    tests = [
        path for path in changed if is_python_test_path(path, original, project_dir)
    ]
    own = generated_tests(project_dir, original, tests)
    # Removed ones; removing a check is judged by ``check_test_preservation``.
    own |= {
        item
        for item in generated_tests(original, project_dir, tests)
        if (project_dir / item[0]).is_file()
    }
    try:
        with original_with_tests(project_dir, original, support) as root:
            if not all((root / target).exists() for target in targets):
                return {**record, "status": "not_established"}
            restored = run(targets, root)
        # The usual run may have covered less than the changed support does.
        current = run(targets, project_dir)
    except OSError:
        return {**record, "status": "not_established"}
    before, after = (
        # Exit code 5: pytest ran and no test was left to run.
        (
            PytestReport(frozenset(), {}, frozenset())
            if exit_code == 5
            else parse_report(output) if exit_code in {0, 1} else None
        )
        for exit_code, output in (restored, current)
    )
    if before is None or after is None:
        return {**record, "status": "not_established"}

    def untouched(test: str) -> bool:
        path, _, name = test.partition("[")[0].partition("::")
        return (original / path).is_file() and (
            (path, name.replace("::", ".")) not in own
        )

    ran = {test.partition("[")[0] for test in {*after.passed, *after.failures}}
    hidden = {
        test: {outcome for outcome, _error in found}
        for test, found in before.failures.items()
        if untouched(test) and test not in after.failures
    }
    disabled = {
        test
        for test in before.passed
        if untouched(test) and test.partition("[")[0] not in ran
    }
    if not hidden and not disabled:
        return None
    # A test that cannot be set up may only need the changed support, for
    # example after a rename. One that ran and failed was hidden by it.
    failed = any("FAILED" in outcomes for outcomes in hidden.values())
    return {
        **record,
        "status": "hidden" if failed or disabled else "not_established",
        "tests": sorted({*hidden, *disabled})[:_LISTED_TESTS],
    }


def describe_established(comparison: BaselineComparison) -> str:
    """One line on the tests that were set aside."""

    if comparison.unsteady:
        return (
            f"{len(comparison.unsteady)} test(s) failed and then passed when the "
            "same check was repeated. The test files are unchanged, but the changed "
            f"code may be the cause: {', '.join(comparison.unsteady[:5])}"
        )
    if comparison.own_failures:
        count = len(comparison.own_failures)
        more = f" and {count - 5} more" if count > 5 else ""
        others = (
            "and this run includes no test of the original project"
            if comparison.relation == "no_comparable_baseline"
            else "while the project's own tests in this run give their earlier results"
        )
        line = (
            f"{count} test(s) this attempt added still fail, {others}. The test or "
            f"the change may be wrong: {', '.join(comparison.own_failures[:5])}{more}"
        )
        if comparison.established:
            line += (
                f". {len(comparison.established)} other test(s) failed the same "
                "way before this Task"
            )
        return line
    count = len(comparison.established)
    shown = ", ".join(comparison.established[:5])
    more = f" and {count - 5} more" if count > 5 else ""
    line = (
        f"{count} test(s) fail exactly as they did before this Task and were not "
        f"judged: {shown}{more}"
    )
    if comparison.passed_alone:
        line += (
            f". {len(comparison.passed_alone)} added test(s) pass on their own but "
            "fail after those, with the same kind of error"
        )
    return line


def original_versions_of_changed_tests(
    original: Path,
    project_dir: Path,
    changed: Iterable[str],
    run: Callable[[tuple[str, ...], Path], tuple[int | None, str]],
) -> Optional[dict[str, Any]]:
    """What the project's tests, as they were, say about the changed code.

    An attempt may rename, move, merge or rewrite tests that its scope covers.
    Their new version is its own evidence, so the original one is asked as well,
    in a copy with the original test files and what they build on. A test that
    passed before and does not now is a conflict: the Task may ask for the new
    behavior, or the change is wrong. Only the reviewer can tell. None when no
    original test was edited or removed.
    """

    from app.services.orchestration.planning.orientation_import_facts import (
        is_test_path,
    )
    from app.services.orchestration.validation.integrity import (
        generated_tests,
        is_python_test_path,
    )

    existing = [path for path in changed if (original / path).is_file()]
    tests = tuple(
        path
        for path in existing
        if is_python_test_path(path, original)
        and generated_tests(original, project_dir, [path])
    )
    if not tests:
        return None
    support = changed_test_support(original, project_dir, existing)
    restored = {*tests, *support, *filter(is_test_path, existing)}
    record: dict[str, Any] = {"status": "not_established", "files": list(tests)}
    try:
        with original_with_tests(project_dir, original, restored) as root:
            now = run(tests, root)
        then = run(tests, original)
    except OSError:
        return record
    before, after = (
        parse_report(output) if exit_code in {0, 1} else None
        for exit_code, output in (then, now)
    )
    if before is None or after is None or not before.passed:
        return record
    conflicts = sorted(before.passed - after.passed)
    return {
        **record,
        "status": "conflict" if conflicts else "pass",
        "count": len(conflicts) or len(before.passed),
        "tests": conflicts[:_LISTED_TESTS],
    }


def _named(count: int, what: str, tests: Iterable[str]) -> str:
    # One name per function: a parameter can be a whole document.
    shown = list(dict.fromkeys(test.partition("[")[0] for test in tests))
    more = ", ..." if len(shown) > 5 else ""
    return f"{count} {what}: {', '.join(shown[:5])}{more}"


def describe_comparison(comparison: Optional[BaselineComparison]) -> str:
    """What failed tests mean for the change, for the operator who reviews it."""

    if comparison is None:
        return (
            "They could not be compared with the original project, so whether the "
            "change caused them is not known"
        )
    parts = []
    lacking = [test for test in comparison.new if test in comparison.lacking]
    failing = [test for test in comparison.new if test not in lacking]
    if failing:
        parts.append(
            _named(
                len(failing),
                "new failure(s) that the original project does not have",
                failing,
            )
        )
    if lacking:
        parts.append(
            _named(
                len(lacking),
                "test(s) cannot run with this change, because the Sandbox does not "
                f"have {', '.join(comparison.lacking_modules[:5])}",
                lacking,
            )
        )
    if comparison.not_run:
        parts.append(
            _named(
                len(comparison.not_run),
                "test(s) of the original project no longer ran or passed",
                comparison.not_run,
            )
        )
    if comparison.relevant:
        parts.append(
            _named(
                len(comparison.relevant),
                "test(s) the change may affect fail exactly as they did before this "
                "Task",
                comparison.relevant,
            )
        )
    if comparison.established or comparison.unsteady or comparison.own_failures:
        parts.append(describe_established(comparison))
    if comparison.missing:
        parts.append(
            f"The Sandbox does not have {', '.join(comparison.missing[:5])}, which "
            "older failures need"
        )
    if parts:
        return ". ".join(parts)
    if comparison.no_result:
        at = f" while {comparison.no_result_at} ran" if comparison.no_result_at else ""
        original = (
            "The original project passes the same tests"
            if comparison.relation == "baseline_passed"
            else "The original project gives a result for the same tests"
        )
        return {
            "time_limit": f"The run on the change reached its time limit{at}",
            "passed_when_repeated": "The same tests passed when they were "
            "repeated on this change",
        }.get(
            comparison.no_result,
            "The run on the change ended without a complete result",
        ) + f". {original}. Whether the change is the cause is not known"
    if comparison.relation == "baseline_passed":
        return "The original project passes the same tests, so the change causes this"
    return (
        "The original project gave no result to compare with, so whether the change "
        "caused them is not known"
    )


def comparison_evidence(record: Mapping[str, Any]) -> dict[str, Any]:
    """The parts of a recorded comparison that a review shows by name."""

    def tests(name: str) -> list[str]:
        return [
            f"{path}::{test}" if test else path
            for path, test, _error in record.get(name) or ()
        ]

    found: dict[str, Any] = {}
    # A record from before ``only_older_failures`` has ``no_regression`` alone.
    if record.get("no_regression") or tests("failures"):
        found["failures_before_task"] = {
            "count": record["failure_count"],
            "tests": tests("failures"),
            **({"missing": record["missing"]} if record.get("missing") else {}),
            **({"may_be_affected": tests("relevant")} if tests("relevant") else {}),
        }
    lacking = [test for test in tests("lacking") if test in tests("new")]
    failing = [test for test in tests("new") if test not in lacking]
    if failing:
        found["new_failures"] = failing
    if lacking:
        found["tests_without_module"] = {
            "tests": lacking,
            "missing": list(record.get("lacking_modules") or ()),
        }
    if tests("not_run"):
        found["tests_no_longer_run"] = tests("not_run")
    if tests("own_failures"):
        found["own_failing_tests"] = tests("own_failures")
        found["own_failure_report"] = record.get("own_failure_report") or ""
    # A record from before this field may have left names out without a word.
    left_out = record.get("not_named") or {}
    named = {
        shown: left_out[name]
        for name, shown in (
            ("new", "new_failures"),
            ("own_failures", "own_failing_tests"),
            ("not_run", "tests_no_longer_run"),
            ("lacking", "tests_without_module"),
        )
        if name in left_out
    }
    if named:
        found["not_named"] = named
    if record.get("no_result"):
        found["incomplete_run"] = {
            "how": record["no_result"],
            "running": record.get("no_result_at") or "",
            "original_passes": record.get("relation") == "baseline_passed",
        }
    if record.get("failing_files"):
        found["failing_files"] = list(record["failing_files"])
    return found


def failures_to_repair(
    context: Any, comparison: BaselineComparison, *, project_dir: Path
) -> Optional[str]:
    """The usual pytest report of only the failures the attempt can repair.

    None when nothing was set aside or the tests cannot be named one by one;
    the caller then keeps the complete output.
    """

    from app.services.orchestration.execution.sandbox_gateway import (
        C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        run_contained_tool,
    )

    tests = _one_by_one([*comparison.new, *comparison.relevant])
    if not comparison.established or not tests or comparison.not_run:
        return None
    try:
        exit_code, output = run_contained_tool(
            replace(context, verification_stage="baseline_comparison"),
            "pytest",
            ["-q", *tests],
            Path(project_dir),
            C2_SANDBOX_UNLOCKED_TIMEOUT_CAP_SECONDS,
        )
    except OSError:
        return None
    if exit_code != 1:
        # They do not fail on their own; only the complete run shows it.
        return None
    return f"{output}\n[{describe_established(comparison)}]"
