"""Changed statements that none of the attempt's tests executes.

Passing tests say nothing about code they never run. The candidate's selected
tests are run once more on a copy, contained like every other run, while a
recorder notes the executed lines. An observation only: it is no check, and
that a statement ran does not show that its result was tested. The recorder runs
beside the candidate's code, which could influence what it reports.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
import secrets
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterable, Iterator

_RECORDER = "sandbox_line_recorder"
_LISTED_PLACES = 10
_MAX_STATEMENTS = 2000
# The extra run is for the reviewer only: slow tests are not run again for it.
_SLOW_TESTS_SECONDS = 5
_MAX_SECONDS = 15
# What another process executes is not seen, so nothing could be concluded.
_OTHER_PROCESS = re.compile(
    rb"^\s*(?:import|from)\s+(?:subprocess|multiprocessing)\b"
    rb"|\b(?:ProcessPoolExecutor|pytester|testdir|create_subprocess_\w+)\b"
    rb"|\bos\.(?:fork|system|popen|(?:posix_)?spawn\w*)\(",
    re.MULTILINE,
)


def _statements(body: Iterable[ast.stmt]) -> Iterator[tuple[int, int]]:
    """The lines of each statement that does something when it is reached."""

    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield from _statements(node.body)
            continue
        if isinstance(node, (ast.Pass, ast.Global, ast.Nonlocal)) or (
            isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
        ):
            continue
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.dump(node.test):
            yield from _statements(node.orelse)
            continue
        blocks = [
            getattr(node, name)
            for name in ("body", "orelse", "finalbody")
            if getattr(node, name, None)
        ]
        blocks += [part.body for part in getattr(node, "handlers", ())]
        blocks += [part.body for part in getattr(node, "cases", ())]
        if not blocks:
            yield node.lineno, node.end_lineno or node.lineno
            continue
        if not isinstance(node, (ast.Try, ast.TryStar)):
            first = min(block[0].lineno for block in blocks)
            yield node.lineno, max(node.lineno, first - 1)
        for block in blocks:
            yield from _statements(block)


def changed_statements(before: str, after: str) -> list[tuple[int, int]]:
    """The statements of ``after`` with a line that ``before`` does not have."""

    matcher = difflib.SequenceMatcher(
        None, before.splitlines(), after.splitlines(), autojunk=False
    )
    changed = {
        line + 1
        for tag, _, _, start, end in matcher.get_opcodes()
        if tag in {"insert", "replace"}
        for line in range(start, end)
    }
    return sorted(
        span
        for span in set(_statements(ast.parse(after).body))
        if not changed.isdisjoint(range(span[0], span[1] + 1))
    )


def _places(path: str, source: str, missed: list[tuple[int, int]]) -> list[dict]:
    """Neighbouring statements as one place, with the first line as its text."""

    lines = source.splitlines()
    places: list[dict[str, Any]] = []
    for first, last in missed:
        known = places[-1] if places else None
        if known and not any(
            line.strip() and not line.strip().startswith("#")
            for line in lines[known["last_line"] : first - 1]
        ):
            known["last_line"] = max(known["last_line"], last)
            continue
        places.append(
            {
                "path": path,
                "line": first,
                "last_line": last,
                "text": lines[first - 1].strip()[:120],
            }
        )
    return places


def untested_changes(
    context: Any,
    *,
    project_dir: Path,
    original: Path,
    sources: Iterable[str],
    tests: Iterable[str],
    pytest_args: Iterable[str],
    tests_seconds: float,
) -> dict[str, Any] | None:
    """The changed places no test ran, or why that is not established.

    None when no Python statement changed. ``tests_seconds`` is what the same
    tests just needed.
    """

    from app.services.orchestration.execution.baseline_comparison import (
        original_with_tests,
    )
    from app.services.orchestration.execution.sandbox_gateway import run_contained_tool

    texts: dict[str, str] = {}
    statements: dict[str, list[tuple[int, int]]] = {}
    try:
        for path in sources:
            if not path.endswith(".py") or not (project_dir / path).is_file():
                continue
            old = original / path
            texts[path] = (project_dir / path).read_text("utf-8")
            found = changed_statements(
                old.read_text("utf-8") if old.is_file() else "", texts[path]
            )
            if found:
                statements[path] = found
        total = sum(map(len, statements.values()))
        if not total:
            return None
        if tests_seconds > _SLOW_TESTS_SECONDS:
            return _not_established("tests_too_slow_to_repeat")
        seen = [*tests, *statements]
        seen += [str(p.relative_to(project_dir)) for p in _conftests(project_dir, seen)]
        if any(_OTHER_PROCESS.search((project_dir / p).read_bytes()) for p in seen):
            return _not_established("started_processes_are_not_seen")
        if total > _MAX_STATEMENTS or any(project_dir.glob(f"{_RECORDER}.*")):
            return _not_established("change_not_supported")
        marker = f"untested-changes-{secrets.token_hex(8)}:"
        with original_with_tests(project_dir, project_dir, ()) as root:
            recorder = Path(__file__).with_name(f"{_RECORDER}.py")
            (root / recorder.name).write_bytes(recorder.read_bytes())
            (root / f"{_RECORDER}.json").write_text(
                json.dumps({"marker": marker, "statements": statements})
            )
            exit_code, output = run_contained_tool(
                replace(context, verification_stage="untested_changes"),
                "pytest",
                ["-p", _RECORDER, *pytest_args],
                root,
                _MAX_SECONDS,
            )
        if exit_code is None:
            return _not_established("time_limit")
        if exit_code != 0:
            return _not_established("tests_fail_while_observed")
        if output.count(marker) != 1:
            return _not_established("tracing_not_available")
        missed = json.loads(output.partition(marker)[2].splitlines()[0])
        for path, spans in statements.items():
            if missed[path] != [n for n in range(len(spans)) if n in missed[path]]:
                raise ValueError("not a list of the statements asked for")
        places = [
            place
            for path, spans in statements.items()
            for place in _places(path, texts[path], [spans[n] for n in missed[path]])
        ]
    except (OSError, ValueError, SyntaxError, RecursionError, LookupError, TypeError):
        return _not_established("observation_failed")
    return {
        "changed_statements": total,
        "untested_statements": sum(len(missed[path]) for path in statements),
        "places": places[:_LISTED_PLACES],
        "place_count": len(places),
    }


def _not_established(cause: str) -> dict[str, Any]:
    return {"status": "not_established", "cause": cause}


def _conftests(project_dir: Path, paths: Iterable[str]) -> set[Path]:
    return {
        folder / "conftest.py"
        for path in paths
        for folder in (project_dir / path).parents
        if folder.is_relative_to(project_dir) and (folder / "conftest.py").is_file()
    }
