"""Shared prompt contract snippets for planning prompts."""

from __future__ import annotations


# The Task as the user wrote it.  Cutting it drops requirements nobody else
# states, so the bound only protects the request size.
MAX_TASK_CHARS = 6000


def task_as_written(task: str) -> str:
    """The Task with its line breaks; a cut one says that it is cut."""

    text = str(task or "").strip()
    if len(text) <= MAX_TASK_CHARS:
        return text
    return (
        f"{text[:MAX_TASK_CHARS]}\n[The Task is longer; its last "
        f"{len(text) - MAX_TASK_CHARS} characters are not shown.]"
    )


OPERATOR_GUIDANCE_PRECEDENCE_LINE = (
    "Operator Guidance is project-level instruction. If it conflicts with the "
    "task description, follow Operator Guidance unless a validator/safety rule "
    "forbids it."
)


def extract_operator_guidance_block(project_context: str | None) -> str:
    """Return the rendered Operator Guidance block from project context, if any."""

    lines = str(project_context or "").splitlines()
    for idx, line in enumerate(lines):
        if line.strip().lower() != "operator guidance":
            continue
        block = ["Operator Guidance"]
        for candidate in lines[idx + 1 :]:
            stripped = candidate.strip()
            if not stripped:
                break
            if stripped.startswith(("  - ", "- ")):
                block.append(candidate)
                continue
            break
        return "\n".join(block) if len(block) > 1 else ""
    return ""


def render_operator_guidance(project_context: str | None) -> str:
    block = extract_operator_guidance_block(project_context)
    return f"{OPERATOR_GUIDANCE_PRECEDENCE_LINE}\n\n{block}" if block else ""


def render_required_test_work(task_text: str | None) -> str:
    """The Task's explicit new-test requirement, for the Plan contract.

    P44-CORE-02: read from the same requirement the Bootstrap and Validator
    gates enforce, so first-pass Planning is told before it plans. Empty when
    the Task states no such requirement.
    """

    from app.services.orchestration.planning.task_bootstrap_contract import (
        explicit_test_writing_requirement,
    )

    requirement = explicit_test_writing_requirement(task_text or "")
    sentences = requirement.sentences
    if not sentences:
        return ""
    quoted = "; ".join(f'"{sentence[:160]}"' for sentence in sentences[:2])
    if requirement.new_file_required:
        instruction = (
            "create a new test file at a path absent from the current workspace "
            "with a supported file operation, list that path in the step's "
            "expected_files, and verify by running it"
        )
    else:
        instruction = (
            "add or extend a test file with a supported file operation "
            "(an existing editable test or a new test path in that step's "
            "expected_files) and verify by running it"
        )
    return (
        f"Required test work ({quoted}): {instruction}; running existing tests "
        "alone does not satisfy it."
    )


VERIFICATION_SHAPE_RULE = "`verification` must be a single shell string or null"
