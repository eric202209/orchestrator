"""10K-a — Planning repair faithfulness guard.

Ensures guidance-violation repairs preserve the original task objective.
The repair LLM must fix the style violation (e.g. mutable default) without
substituting unrelated function/class names or file paths.
"""

from __future__ import annotations

import re
from typing import List, Optional

from app.services.orchestration.validation.completion_symbol_check import (
    extract_required_symbols,
)


def extract_required_file_paths(text: str) -> List[str]:
    """Extract file/module paths (e.g. ``looptools/__init__.py``) from text."""
    text = str(text or "")
    found: List[str] = []
    seen: set = set()
    # A leading dot that starts the token belongs to the path (``.github/``);
    # P48-ARCH-04: ``\b`` alone dropped it and named a different file.
    for m in re.finditer(
        r"((?:(?<![\w./])\.)?\b[a-zA-Z_][a-zA-Z0-9_]*/[a-zA-Z_][a-zA-Z0-9_./]*"
        r"\.[a-zA-Z0-9_]+)\b",
        text,
    ):
        path = m.group(1)
        if path not in seen:
            found.append(path)
            seen.add(path)
    return found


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
