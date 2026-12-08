"""10K-a — Planning repair faithfulness guard.

Ensures guidance-violation repairs preserve the original task objective.
The repair LLM must fix the style violation (e.g. mutable default) without
substituting unrelated function/class names or file paths.
"""

from __future__ import annotations

import json
import re
from typing import List, Optional, Tuple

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


def extract_required_file_paths(text: str) -> List[str]:
    """Extract file/module paths (e.g. ``looptools/__init__.py``) from text."""
    text = str(text or "")
    found: List[str] = []
    seen: set = set()
    for m in re.finditer(
        r"\b([a-zA-Z_][a-zA-Z0-9_]*/[a-zA-Z_][a-zA-Z0-9_./]*\.[a-zA-Z0-9_]+)\b",
        text,
    ):
        path = m.group(1)
        if path not in seen:
            found.append(path)
            seen.add(path)
    return found


def _plan_to_text(plan: object) -> str:
    if isinstance(plan, list):
        try:
            return json.dumps(plan)
        except Exception:
            return str(plan)
    return str(plan or "")


def check_plan_faithfulness(
    task_description: str,
    repaired_plan: object,
    original_plan: Optional[object] = None,
) -> Tuple[bool, List[str]]:
    """Check whether the repaired plan preserves required symbols from the task.

    Returns ``(is_faithful, missing_symbols)``.  When no specific symbols are
    found in the task description the check trivially passes.

    If ``original_plan`` is provided, only symbols that also appeared in the
    original plan are required (avoids false positives from type annotation
    names in the task description that were never part of the plan).
    """
    task_description = str(task_description or "")
    if not task_description:
        return True, []

    required_symbols = extract_required_symbols(task_description)
    required_paths = extract_required_file_paths(task_description)

    if not required_symbols and not required_paths:
        return True, []

    if original_plan is not None:
        original_text = _plan_to_text(original_plan).lower()
        required_symbols = [s for s in required_symbols if s.lower() in original_text]
        required_paths = [p for p in required_paths if p.lower() in original_text]

    if not required_symbols and not required_paths:
        return True, []

    repaired_text = _plan_to_text(repaired_plan).lower()
    missing: List[str] = []

    for symbol in required_symbols:
        if not re.search(r"\b" + re.escape(symbol.lower()) + r"\b", repaired_text):
            missing.append(symbol)

    for path in required_paths:
        if path.lower() not in repaired_text:
            missing.append(path)

    if missing:
        return False, missing
    return True, []


def build_faithfulness_prompt_block(
    task_description: str,
    required_symbols: Optional[List[str]] = None,
) -> str:
    """Build faithfulness instruction block for inclusion in repair prompts.

    Returns an empty string when no specific named artifacts are found,
    so no-op for tasks without typed function signatures in the description.
    """
    task_description = str(task_description or "").strip()
    if not task_description:
        return ""

    if required_symbols is None:
        required_symbols = extract_required_symbols(task_description)

    if not required_symbols:
        return ""

    names = ", ".join(f"`{s}`" for s in required_symbols[:8])
    lines = [
        "Task objective (preserve exactly):",
        "- Preserve the original task objective."
        " Do not substitute the requested function, class, or module names with different ones.",
        "- Only change the minimal parts needed to satisfy the rejection reason"
        " (e.g. fix a mutable default without renaming the function).",
        "- If the rejection is a mutable default (= [] or = {}),"
        " fix only the default value (e.g. = None, initialize inside the function)."
        " Keep the function name.",
        "- Keep verification targeted to the originally requested artifact.",
        f"- Required named artifacts (do not rename or remove): {names}",
    ]
    return "\n".join(lines)
