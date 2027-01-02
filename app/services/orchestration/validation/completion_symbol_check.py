"""Requested symbol observation at Completion (10K-c, P50-CORE-11).

Records whether names the Task declares appear in the Python files the attempt
reported as changed. It is evidence for review, not a verdict: a name may be
defined in an unchanged file, generated, re-exported or assigned, and a name
that is present says nothing about its behavior.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_REVIEW_ONLY_PROFILES = frozenset({"review_only"})
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

_PYTHON_KEYWORDS = frozenset(
    {
        "if",
        "else",
        "elif",
        "for",
        "while",
        "return",
        "def",
        "class",
        "import",
        "from",
        "in",
        "is",
        "not",
        "and",
        "or",
        "with",
        "as",
        "try",
        "except",
        "finally",
        "raise",
        "pass",
        "break",
        "continue",
        "lambda",
        "yield",
        "del",
        "global",
        "nonlocal",
        "assert",
        "True",
        "False",
        "None",
    }
)

_COMMON_WORDS = frozenset(
    {
        "get",
        "set",
        "list",
        "dict",
        "str",
        "int",
        "float",
        "bool",
        "type",
        "any",
        "all",
        "len",
        "range",
        "print",
        "input",
        "open",
        "true",
        "false",
        "null",
        "none",
        "self",
        "cls",
        "args",
        "kwargs",
    }
)


# A declaration in code form.  ``class`` is also an English word, so it counts
# only as a whole source line or inside a code span.
_DECLARATION_RE = re.compile(
    r"\bdef\s+(?P<function>[A-Za-z_]\w*)\s*\("
    r"|^[ \t]*class\s+(?P<line>[A-Za-z_]\w*)\s*(?:\([^()\n]*\))?:[ \t]*$"
    r"|`(?:def|class)\s+(?P<span>[A-Za-z_]\w*)[^`\n]*`",
    re.MULTILINE,
)
# ``NAME(param: Type, ...)`` with a real parameter list, not parenthesized prose.
_TYPED_SIGNATURE_RE = re.compile(
    r"\b([a-z_]\w*)\((?:[^()]*,)?\s*\*{0,2}[A-Za-z_]\w*\s*:\s*[A-Za-z]"
)
# At most one free word: "an abstract class X", but not "a test for class X".
_DETERMINERS = (
    r"(?:(?:an?|the)\s+(?:(?:new|existing)\s+)?(?:[\w-]+\s+)?|(?:new|existing)\s+)?"
)
# An unquoted class name must be shaped like one: "add class documentation" and
# "add class API notes" name no class.  ``def`` is never prose after a directive.
_NAMED_SYMBOL = (
    rf"{_DETERMINERS}(?:class\s+(?:(?:named|called)\s+)?"
    r"(?:`[A-Za-z_]\w*`|(?=\w*[a-z])(?=\w*[A-Z_0-9])[A-Za-z_]\w*)|def\s+[A-Za-z_]\w*)"
)
_SYMBOL_DIRECTIVE_RE = re.compile(
    r"\b(?i:add|create|define|implement|introduce|write|keep|preserve|retain)\s+"
    rf"(?P<symbols>{_NAMED_SYMBOL}(?:(?:,\s*(?:and\s+)?|\s+and\s+){_NAMED_SYMBOL})*)"
)
_SYMBOL_NAME_RE = re.compile(
    r"\b(?:def|class)\s+(?:(?:named|called)\s+)?`?([A-Za-z_]\w*)"
)
_NEGATED_DIRECTIVE_RE = re.compile(
    r"\b(?:not|never|without|don['’]t)\s+(?:\w+\s+){0,2}$", re.IGNORECASE
)


def extract_required_symbols(text: str) -> List[str]:
    """Extract Python function/class names a task explicitly requires.

    Only explicit evidence makes a name mandatory:
    - a declaration in code form: ``def NAME(``, a ``class NAME...:`` line, or
      either keyword with a name in a code span;
    - a signature with typed parameters: ``NAME(param: Type, ...)``;
    - a directive to introduce or keep it: "Add class NAME", "Keep the class
      named NAME".

    Prose that merely mentions a class or function requires nothing.
    Returns an empty list when no specific named artifacts are found.
    """
    text = str(text or "")
    found = [
        (m.start(), m.group("function") or m.group("line") or m.group("span"))
        for m in _DECLARATION_RE.finditer(text)
    ]
    for directive in _SYMBOL_DIRECTIVE_RE.finditer(text):
        if _NEGATED_DIRECTIVE_RE.search(text[: directive.start()]):
            continue
        found.extend(
            (directive.start("symbols") + m.start(), m.group(1))
            for m in _SYMBOL_NAME_RE.finditer(directive.group("symbols"))
        )
    found.extend(
        (m.start(), m.group(1))
        for m in _TYPED_SIGNATURE_RE.finditer(text)
        if m.group(1) not in _COMMON_WORDS and len(m.group(1)) > 3
    )
    return list(
        dict.fromkeys(name for _, name in sorted(found) if name not in _PYTHON_KEYWORDS)
    )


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
    - ``observed_as_member``: defined inside a class, with every owner. A class
      member is a definition; this records where it is and is not a finding.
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
    """What an operator should check, or None when no name is unaccounted for.

    P50-CORE-13: a name defined as a class member is accounted for.
    """

    if not observation["not_observed"]:
        return None
    names = ", ".join(observation["not_observed"][:8])
    return (
        f"requested names need review (not found in the changed Python files: {names})"
    )
