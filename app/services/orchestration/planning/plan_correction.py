"""The one way a rejected Plan is corrected.

The model sees the Task, the current source, its own Plan and why the Plan
cannot run, and returns only the steps it changes.  The rest of the Plan is
kept by the merge, not by asking the model to repeat it, so a correct part can
neither be lost nor cost output again.  The merged Plan passes the same
grounding and validation as a first one; nothing is accepted here.
"""

from __future__ import annotations

import copy
import difflib
import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping

from app.services.orchestration.planning.orientation_import_facts import is_test_path
from app.services.orchestration.operations.file_ops_contract import (
    normalize_file_op_shape,
    strip_current_directory_prefix,
)

# A whole Plan is only asked for when there is no readable Plan to correct.
CORRECTION_OUTPUT_TOKENS = 2048
_MAX_REASONS = 8
_MAX_REASON_CHARS = 2500
_MAX_PLACE_LINES = 50
_MAX_MISCOPIED_LINES = 4
_PLACE_MARGIN = 6
_DEFINED_NAME = re.compile(r"\b(?:def|class)\s+(\w+)")
_BODY_KEYS = ("content", "old", "new")

_STEP_ANSWER = """Return ONLY a JSON array with the steps you change. Every step you leave out is kept exactly as it is.
- Identify a step by its `step_number` and give only the keys that change; other keys keep their value.
- When you give `ops`, list every operation of that step in order. Write {"keep": n} for its operation number n that stays the same.
- To change a few lines that an operation of the Plan writes, keep it and give a replace_in_file after it with those lines as `old`.
- To remove a step: {"step_number": n, "remove": true}. To add one at the end, use the next number and give description and ops.
- Any other `old` must be copied exactly from the current source above and occur once in the file."""

_PLAN_ANSWER = """Return ONLY one complete JSON array of steps, without prose or markdown fences.
Each step has description and ops, or a verification command. Put file changes in `ops`."""


class PlanCorrectionError(ValueError):
    """The answer names no usable change of the Plan."""


def leading_steps(answer: str) -> tuple[list[dict[str, Any]], str]:
    """The complete steps an unreadable answer begins with, and what follows them.

    An answer that breaks off or turns into nonsense in its third step still
    has two good ones; only the rest has to be written again.
    """

    text = str(answer or "")
    decoder = json.JSONDecoder()
    position = text.find("[") + 1
    steps: list[dict[str, Any]] = []
    while position:
        while position < len(text) and text[position] in " \t\r\n,":
            position += 1
        try:
            step, end = decoder.raw_decode(text, position)
        except ValueError:
            break
        if not isinstance(step, dict) or not ({"ops", "commands"} & set(step)):
            break
        steps.append(step)
        position = end
    return steps, text[position:]


def numbered_plan(plan: Iterable[Any]) -> list[dict[str, Any]]:
    """The Plan with the positional step numbers the correction refers to."""

    return [
        {**copy.deepcopy(step), "step_number": position}
        for position, step in enumerate(plan or [], start=1)
        if isinstance(step, dict)
    ]


def _shown_plan(
    plan: list[dict[str, Any]], *, without_bodies: bool, except_paths: Iterable[str]
) -> list[dict[str, Any]]:
    shown, complete = [], set(except_paths)
    for step in numbered_plan(plan):
        step["ops"] = [
            {
                "n": position,
                **{
                    key: (
                        f"[{len(value)} characters, unchanged unless you replace it]"
                        if without_bodies
                        and operation.get("path") not in complete
                        and key in _BODY_KEYS
                        and isinstance(value, str)
                        and len(value) > 200
                        else value
                    )
                    for key, value in operation.items()
                },
            }
            for position, operation in enumerate(step.get("ops") or [], start=1)
            if isinstance(operation, dict)
        ]
        shown.append(step)
    return shown


def named_paths(plan: Iterable[Any] | None, reasons: Iterable[str]) -> list[str]:
    """The files of the Plan that a problem names by path or file name."""

    text = "\n".join(str(reason) for reason in reasons)
    words = set(re.findall(r"[\w./-]+", text))
    words |= {word.rstrip(".") for word in words}
    return [
        path
        for path in dict.fromkeys(
            str(operation.get("path") or "")
            for step in plan or []
            for operation in step.get("ops") or []
            if isinstance(operation, dict)
        )
        if path and (path in words or path.rpartition("/")[2] in words)
    ]


def build_plan_correction_prompt(
    *,
    task: str,
    context: str,
    plan: list[dict[str, Any]] | None,
    unreadable_answer: str = "",
    reasons: Iterable[str],
    without_bodies: bool = False,
    reviewed: bool = False,
) -> str:
    """Render one correction request; ``context`` carries source and contracts."""

    reasons = list(reasons)
    problems = "\n".join(
        f"- {str(reason).strip()[:_MAX_REASON_CHARS]}"
        for reason in list(dict.fromkeys(reasons))[:_MAX_REASONS]
    )
    if plan:
        previous = json.dumps(
            _shown_plan(
                plan,
                without_bodies=without_bodies,
                except_paths=named_paths(plan, reasons) if reviewed else (),
            ),
            ensure_ascii=False,
        )
        title, answer = "## YOUR PLAN", _STEP_ANSWER
    else:
        previous = str(unreadable_answer or "")[:2000]
        title, answer = "## YOUR PREVIOUS ANSWER (not a usable Plan)", _PLAN_ANSWER
    parts = [
        (
            "This Plan of file operations was carried out for the Task below, and its "
            "result was reviewed. It is applied again with your correction. Correct only "
            "what is listed under PROBLEMS and leave the rest as it is."
            if reviewed
            else "You wrote a Plan of file operations for the Task below. It cannot run "
            "as written. Correct only what is listed under PROBLEMS."
        ),
        f"## TASK\n{task.strip()}",
        context.strip(),
        f"{title}\n{previous}",
        f"## PROBLEMS\n{problems}",
        f"## ANSWER\n{answer}",
    ]
    return "\n\n".join(part for part in parts if part)


def merge_plan_correction(
    plan: list[dict[str, Any]], correction: Any
) -> tuple[list[dict[str, Any]], list[int]]:
    """Apply the returned steps; return the Plan and the changed step numbers."""

    if isinstance(correction, dict):
        correction = correction.get("steps", [correction])
    entries = [item for item in correction or [] if isinstance(item, dict)]
    if not entries:
        raise PlanCorrectionError("the answer contains no step")
    if not plan or not any("step_number" in entry for entry in entries):
        if any(
            "keep" in operation
            for entry in entries
            for operation in entry.get("ops") or []
            if isinstance(operation, dict)
        ):
            raise PlanCorrectionError("a kept operation needs its step_number")
        # The whole Plan again: acceptable, and judged like any other Plan.
        return numbered_plan(entries), list(range(1, len(entries) + 1))

    merged: dict[int, dict[str, Any] | None] = {
        step["step_number"]: step for step in numbered_plan(plan)
    }
    changed: list[int] = []
    for entry in entries:
        number = entry.get("step_number")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise PlanCorrectionError("a step has no usable step_number")
        if number in changed:
            raise PlanCorrectionError(f"step {number} is given twice")
        changed.append(number)
        original = merged.get(number)
        if entry.get("remove") is True:
            if original is None:
                raise PlanCorrectionError(f"step {number} does not exist")
            merged[number] = None
            continue
        update = {key: value for key, value in entry.items() if key != "remove"}
        if "ops" in update:
            previous = (original or {}).get("ops") or []
            operations = []
            for operation in update["ops"] or []:
                if not isinstance(operation, dict):
                    raise PlanCorrectionError(f"step {number} has an unreadable op")
                if "keep" not in operation:
                    operations.append(
                        {key: value for key, value in operation.items() if key != "n"}
                    )
                    continue
                kept = operation["keep"]
                if (
                    isinstance(kept, bool)
                    or not isinstance(kept, int)
                    or not 1 <= kept <= len(previous)
                ):
                    raise PlanCorrectionError(
                        f"step {number} keeps an operation it does not have"
                    )
                operations.append(copy.deepcopy(previous[kept - 1]))
            update["ops"] = operations
        merged[number] = {**(original or {}), **update}
    steps = [merged[number] for number in sorted(merged)]
    return numbered_plan(step for step in steps if step is not None), sorted(changed)


def fold_edits_of_own_text(
    plan: list[dict[str, Any]], project_dir: Path
) -> list[dict[str, Any]]:
    """Apply an edit of text the Plan itself writes to the operation writing it.

    Such an edit names lines the project does not have yet, so it can only mean
    the earlier operation. Anything less certain is left as it is.
    """

    root = Path(project_dir).resolve()
    writers: dict[str, list[tuple[dict[str, Any], str]]] = {}
    folded = []
    for step in copy.deepcopy(plan):
        operations = []
        for operation in step.get("ops") or []:
            path = strip_current_directory_prefix(
                str(operation.get("path") or "") if isinstance(operation, dict) else ""
            )
            if not path:
                operations.append(operation)
                continue
            kind, old = operation.get("op"), operation.get("old")
            known = writers.setdefault(path, [])
            if (
                kind == "replace_in_file"
                and isinstance(old, str)
                and old.strip()
                and isinstance(operation.get("new"), str)
                and sum(str(op.get(key) or "").count(old) for op, key in known) == 1
                and (known[0][0].get("op") == "write_file" or not _has(root, path, old))
            ):
                writer, key = next(w for w in known if old in str(w[0].get(w[1]) or ""))
                writer[key] = writer[key].replace(old, operation["new"], 1)
                continue
            if kind in {"write_file", "delete_file"}:
                known.clear()
            if kind in {"write_file", "append_file", "replace_in_file"}:
                known.append(
                    (operation, "new" if kind == "replace_in_file" else "content")
                )
            operations.append(operation)
        emptied = bool(step.get("ops")) and not operations
        step["ops"] = operations
        if not emptied or step.get("commands") or step.get("verification"):
            folded.append(step)
    return numbered_plan(folded)


def _has(root: Path, path: str, text: str) -> bool:
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        return True
    try:
        return target.is_file() and text in target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return True


_CHANGES = ("write_file", "append_file", "replace_in_file", "delete_file")


def _changed_paths(plan: Any) -> set[str]:
    return {
        strip_current_directory_prefix(str(operation.get("path") or ""))
        for step in plan or []
        if isinstance(step, dict)
        for operation in step.get("ops") or []
        if isinstance(operation, dict)
        and operation.get("op") in _CHANGES
        and operation.get("path")
    }


def dropped_change_paths(
    before: Any, after: Any, *, project_dir: Path, reasons: Iterable[str]
) -> list[str]:
    """Existing files the Plan changed, the correction no longer does, and no reason named.

    A correction may move or rewrite an edit, also into another source file that
    turns out to hold the cause.  It may not get past a rejection by silently
    giving up part of the Task.
    """

    named = "\n".join(str(reason) for reason in reasons)
    if any(
        not is_test_path(path) and (Path(project_dir) / path).is_file()
        for path in _changed_paths(after) - _changed_paths(before)
    ):
        return []
    return sorted(
        path
        for path in _changed_paths(before) - _changed_paths(after)
        if path not in named and (Path(project_dir) / path).is_file()
    )


def _closest_place(source: str, old: str) -> tuple[int, int, float] | None:
    """1-based line range of ``source`` most like ``old``, and how alike it is."""

    wanted = [line.strip() for line in old.strip("\n").splitlines()]
    lines = [line.strip() for line in source.splitlines()]
    anchors = {line for line in wanted if len(line) >= 4}
    if not anchors or not lines:
        return None
    span = min(len(wanted), len(lines))
    # Only windows sharing a line, or a near line, with ``old`` can win.
    starts = {
        index - offset
        for index, line in enumerate(lines)
        if line in anchors
        for offset, other in enumerate(wanted)
        if other == line
    }
    if not starts:
        near = difflib.get_close_matches(max(anchors, key=len), set(lines), 1, 0.6)
        starts = {index for index, line in enumerate(lines) if line in near}
    best: tuple[float, int] | None = None
    text = "\n".join(wanted)
    for start in sorted(starts)[:200]:
        first = max(0, min(start, len(lines) - span))
        score = difflib.SequenceMatcher(
            None, "\n".join(lines[first : first + span]), text, autojunk=False
        ).ratio()
        if best is None or score > best[0]:
            best = (score, first)
    if best is None or best[0] < 0.5:
        return None
    return best[1] + 1, best[1] + span, best[0]


def _current_text(source: str, old: str) -> str:
    """The current definitions ``old`` names, else the lines most like it."""

    lines = source.splitlines()
    ranges: list[tuple[int, int]] = []
    for name in dict.fromkeys(_DEFINED_NAME.findall(old)):
        for index, line in enumerate(lines):
            if not re.match(rf"\s*(?:async\s+)?(?:def|class)\s+{name}\b", line):
                continue
            indent = len(line) - len(line.lstrip())
            last = index + 1
            while last < len(lines) and (
                not lines[last].strip()
                or len(lines[last]) - len(lines[last].lstrip()) > indent
                or lines[last].lstrip().startswith(")")
            ):
                last += 1
            while not lines[last - 1].strip():
                last -= 1
            ranges.append((index + 1, last))
    if not ranges:
        place = _closest_place(source, old)
        if place is None:
            return ""
        ranges = [
            (
                max(1, place[0] - _PLACE_MARGIN),
                min(len(lines), place[1] + _PLACE_MARGIN),
            )
        ]
    shown, room = [], _MAX_PLACE_LINES
    for first, last in ranges:
        last = min(last, first + room - 1)
        if last < first:
            break
        room -= last - first + 1
        shown.append(
            f" Lines {first}-{last} of the file are:\n"
            + "\n".join(lines[first - 1 : last])
        )
    return "".join(shown)


def _same_but_for_whitespace(source: str, old: str) -> str:
    """The one place of ``source`` that has the lines of ``old``, exactly."""

    wanted = [line.strip() for line in old.strip("\n").splitlines()]
    lines = source.splitlines(keepends=True)
    stripped = [line.strip() for line in lines]
    span = len(wanted)
    places = [
        index
        for index in range(len(lines) - span + 1)
        if stripped[index : index + span] == wanted
    ]
    if not any(wanted) or len(places) != 1:
        return ""
    return "".join(lines[places[0] : places[0] + span]).rstrip("\r\n")


def _miscopied_lines(source: str, old: str) -> str:
    """The few lines in which ``old`` differs from the place it was copied from."""

    place = _closest_place(source, old)
    if place is None or place[2] < 0.9:
        return ""
    wrote = old.strip("\n").splitlines()
    there = source.splitlines()[place[0] - 1 : place[1]]
    different = [
        (mine, line) for mine, line in zip(wrote, there) if mine.rstrip() != line
    ]
    if len(wrote) != len(there) or not 0 < len(different) <= _MAX_MISCOPIED_LINES:
        return ""
    listed = "".join(
        f"\n  you wrote: {mine}\n  the file has: {line}" for mine, line in different
    )
    return (
        f" It was copied from lines {place[0]}-{place[1]} with mistakes:{listed}\n"
        "Use a shorter `old`: only the lines around the change, copied exactly."
    )


def replace_mismatch_reasons(
    plan: Any, project_dir: Path, *, ambiguous_only: bool = False
) -> list[str]:
    """For each ``old`` that is not in the file once: which one, and what is there.

    Earlier operations on the same file are applied first, as execution does.
    ``ambiguous_only`` leaves out what is not in the file at all.
    """

    root = Path(project_dir).resolve()
    contents: dict[str, str | None] = {}
    reasons: list[str] = []
    for step in numbered_plan(plan or []):
        for position, raw in enumerate(step.get("ops") or [], start=1):
            if not isinstance(raw, Mapping):
                continue
            operation = normalize_file_op_shape(dict(raw))
            path = strip_current_directory_prefix(str(operation.get("path") or ""))
            if not path:
                continue
            if path not in contents:
                target = (root / path).resolve()
                try:
                    contents[path] = (
                        target.read_text(encoding="utf-8")
                        if target.is_relative_to(root) and target.is_file()
                        else None
                    )
                except (OSError, UnicodeDecodeError):
                    contents[path] = None
            source, kind = contents[path], operation.get("op")
            if kind in {"write_file", "create_file"}:
                contents[path] = str(operation.get("content") or "")
                continue
            if kind == "append_file" and source is not None:
                contents[path] = source + str(operation.get("content") or "")
                continue
            old, new = operation.get("old"), operation.get("new")
            if kind != "replace_in_file" or source is None or not old:
                continue
            if not isinstance(old, str) or not isinstance(new, str):
                continue
            count = source.count(old)
            if count == 1:
                contents[path] = source.replace(old, new, 1)
                continue
            where = f"Step {step['step_number']}, operation {position}: "
            if count > 1:
                reasons.append(
                    f"{where}`old` occurs {count} times in {path}; include more of "
                    "the surrounding lines so that it occurs once."
                )
                continue
            if ambiguous_only:
                # Its result is not known, so later counts would not be either.
                contents[path] = None
                continue
            exact = _same_but_for_whitespace(source, old)
            if exact:
                reasons.append(
                    f"{where}`old` differs from {path} only in its indentation or "
                    "other whitespace. Use exactly this JSON string as `old`, and "
                    f"indent `new` the same way: {json.dumps(exact, ensure_ascii=False)}"
                )
                continue
            reasons.append(
                f"{where}`old` is not in {path}."
                + (_miscopied_lines(source, old) or _current_text(source, old))
            )
    return reasons
