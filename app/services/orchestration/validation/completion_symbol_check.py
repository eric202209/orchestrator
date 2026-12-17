"""Requested symbol observation at Completion (10K-c, P50-CORE-11).

Records whether names the Task declares appear in the Python files the attempt
reported as changed. It is evidence for review, not a verdict: a name may be
defined in an unchanged file, generated, re-exported or assigned, and a name
that is present says nothing about its behavior.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.services.orchestration.planning.repair_faithfulness import (
    extract_required_symbols,
)

_REVIEW_ONLY_PROFILES = frozenset({"review_only"})
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _definition_names(file_path: Path) -> Optional[Tuple[set[str], set[str]]]:
    """Top-level names and ``Class.member`` names, or None when unreadable."""

    try:
        tree = ast.parse(file_path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return None
    top_level = [node for node in tree.body if isinstance(node, _DEFINITIONS)]
    return (
        {node.name for node in top_level},
        {
            f"{owner.name}.{member.name}"
            for owner in top_level
            if isinstance(owner, ast.ClassDef)
            for member in owner.body
            if isinstance(member, _DEFINITIONS)
        },
    )


def observe_requested_symbols(
    task_description: str,
    reported_changed_files: List[str],
    project_dir: Path,
    execution_profile: str = "full_lifecycle",
) -> Dict[str, Any]:
    """Report where the Task's declared names appear in the changed files.

    - ``observed``: defined at the top level of a changed file.
    - ``observed_as_member``: defined only inside a class, with every owner. The
      Task text does not identify the owner, so this does not settle the request.
    - ``not_observed``: in neither, which is not proof that the name is missing.
    """

    result: Dict[str, Any] = {
        "applicable": False,
        "scope": "reported_changed_python_files",
        "required": [],
        "observed": [],
        "observed_as_member": {},
        "not_observed": [],
        "unreadable_files": [],
    }
    if execution_profile in _REVIEW_ONLY_PROFILES:
        return result
    required = extract_required_symbols(str(task_description or ""))
    python_files = [f for f in (reported_changed_files or []) if str(f).endswith(".py")]
    if not required or not python_files:
        return result

    top_level: set[str] = set()
    members: set[str] = set()
    for path in python_files:
        # ``project_dir / absolute`` is the absolute path itself.
        names = _definition_names(Path(project_dir) / path)
        if names is None:
            result["unreadable_files"].append(str(path))
            continue
        top_level |= names[0]
        members |= names[1]

    result.update(applicable=True, required=list(required))
    for name in required:
        owners = sorted(item for item in members if item.endswith(f".{name}"))
        if name in top_level:
            result["observed"].append(name)
        elif owners:
            result["observed_as_member"][name] = owners
        else:
            result["not_observed"].append(name)
    return result


def unsettled_symbol_limitation(observation: Dict[str, Any]) -> Optional[str]:
    """What an operator should check, or None when every name was observed."""

    parts = []
    if observation["not_observed"]:
        names = ", ".join(observation["not_observed"][:8])
        parts.append(f"not found in the changed Python files: {names}")
    if observation["observed_as_member"]:
        owners = [
            o for found in observation["observed_as_member"].values() for o in found
        ]
        parts.append(f"found only as a class member: {', '.join(owners[:8])}")
    if not parts:
        return None
    return "requested names need review (" + "; ".join(parts) + ")"
