"""P44-CORE-03 D2: rejected-Plan compaction must keep the Plan's operations.

Historical defect (P43-PRODUCT-24B, U2): the repair-1 output was a parseable
3-step Plan over ``PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS``.  It was cut by
character offset to a head/tail excerpt, which hid the test step's
``write_file`` op although the same prompt listed that path as a required
materialization path.

The fixture ``u2_0011_repair1_output.txt`` is the retained U2 provider
response 0011 (message content, byte-exact, sha-pinned below).  No provider is
called; the repair prompts are built by the production builders.
"""

import hashlib
import json
from pathlib import Path

import pytest

from app.config import settings
from app.services.orchestration.planning.repair_prompts import (
    PLANNING_REPAIR_COMPACT_MALFORMED_OUTPUT_CHARS,
    PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS,
    PLANNING_REPAIR_MAX_MALFORMED_OUTPUT_CHARS,
    build_compact_planning_repair_prompt,
    build_planning_repair_prompt_with_metadata,
    compact_invalid_output_excerpt,
    sanitize_malformed_repair_output,
)

FIXTURES = Path(__file__).parent / "fixtures" / "p44_core03"
U2_0011_SHA256 = "19040c9f1f76c4bc5662d11160813943cfdab05ae23c8448da7f15223cd0985a"
# The rejection reason exactly as the retained 0012 request carried it.
U2_0012_REASON = (
    "python_source_syntax_invalid: repaired Python source is still invalid. "
    "Affected file: ledgerlite/parsing.py line 4, offset 5. Syntax error: "
    "invalid syntax. Candidate source excerpt"
)
U2_TASK = (
    "Fix a reporting defect in the ledgerlite library: `parse_amount` treats "
    "`(12.50)` as income instead of -12.50. Find and fix the root cause and add "
    "focused regression tests. Preserve existing behavior."
)
SUMMARY_MARKER = "[REJECTED PLAN SUMMARY:"


def _u2_output() -> str:
    raw = (FIXTURES / "u2_0011_repair1_output.txt").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == U2_0011_SHA256
    return raw.decode("utf-8")


def _bad_block(prompt: str) -> str:
    start = prompt.index("Bad:\n") + len("Bad:\n")
    return prompt[start : prompt.index("\n\nValidation error", start)]


def _big(n: int, char: str = "x") -> str:
    return "\n".join(char * 70 for _ in range(n // 71 + 1))[:n]


def _step(description, ops=None, verification="", expected=None, **extra):
    step = {"description": description}
    if ops is not None:
        step["ops"] = ops
    step.update(
        {
            "commands": [],
            "verification": verification,
            "expected_files": expected or [],
        }
    )
    step.update(extra)
    return step


# ---------------------------------------------------------------------------
# U2 historical diagnostic (retained 0011 output)
# ---------------------------------------------------------------------------


def test_u2_retained_output_exceeds_intact_bound_and_is_a_parseable_plan():
    sanitized = sanitize_malformed_repair_output(_u2_output())
    assert len(sanitized) > PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS
    plan = json.loads(sanitized)
    assert [op["path"] for op in plan[1]["ops"]] == [
        "tests/test_parsing_parentheses.py"
    ]


def test_u2_repair_prompt_shows_every_step_and_the_test_write(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 32768)
    prompt = build_planning_repair_prompt_with_metadata(
        task_description=U2_TASK,
        malformed_output=_u2_output(),
        project_dir=tmp_path,
        rejection_reasons=[U2_0012_REASON],
    ).prompt
    bad = _bad_block(prompt)

    assert bad.startswith(SUMMARY_MARKER)
    assert "...<truncated malformed planning output>..." not in bad
    assert len(bad) <= PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS
    # The test step's op identity is model-visible (the U2 defect).
    assert 'op="write_file" path="tests/test_parsing_parentheses.py"' in bad
    assert (
        'op="replace_in_file" path="ledgerlite/parsing.py" '
        'target_id="tgt_c89894019cbd1989ff404c08"'
    ) in bad
    for verification in (
        "python3 -m py_compile ledgerlite/parsing.py",
        "python3 -m pytest tests/test_parsing_parentheses.py -q",
        "python3 -m pytest tests/test_ledgerlite_acceptance.py -q",
    ):
        assert verification in bad
    assert "step 1:" in bad and "step 2:" in bad and "step 3:" in bad
    # Bodies are elided with their original lengths, not shown or invented.
    plan = json.loads(sanitize_malformed_repair_output(_u2_output()))
    assert f"new=<{len(plan[0]['ops'][0]['new'])} chars>" in bad
    assert f"content=<{len(plan[1]['ops'][0]['content'])} chars>" in bad
    assert "def test_parentheses_are_negative" not in bad
    # Not presented as an executable Plan.
    with pytest.raises(json.JSONDecodeError):
        json.loads(bad)
    # The separate preservation list and the rejection reason are unchanged.
    assert (
        "Required materialization paths from the rejected plan: "
        "ledgerlite/parsing.py, tests/test_parsing_parentheses.py"
    ) in prompt
    assert "Affected file: ledgerlite/parsing.py line 4, offset 5" in prompt
    # CORE-02's required-test instruction is still present.
    assert "2e. " in prompt


def test_u2_compact_repair_prompt_keeps_the_test_write(monkeypatch):
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 32768)
    prompt = build_compact_planning_repair_prompt(
        _u2_output(),
        rejection_reasons=[U2_0012_REASON],
        task_description=U2_TASK,
    )
    start = prompt.index("Invalid output excerpt:\n") + len("Invalid output excerpt:\n")
    excerpt = prompt[start : prompt.index("\n\n", start)]
    assert excerpt.startswith(SUMMARY_MARKER)
    assert len(excerpt) <= PLANNING_REPAIR_COMPACT_MALFORMED_OUTPUT_CHARS
    assert "tests/test_parsing_parentheses.py" in excerpt
    assert "write_file" in excerpt


# ---------------------------------------------------------------------------
# Unchanged behaviour below the bounds and for non-Plan output
# ---------------------------------------------------------------------------


def test_small_rejected_plan_is_byte_identical():
    plan = json.dumps([_step("one", verification="python3 -m pytest -q")])
    assert len(plan) <= PLANNING_REPAIR_MAX_MALFORMED_OUTPUT_CHARS
    assert compact_invalid_output_excerpt(plan) == sanitize_malformed_repair_output(
        plan
    )


def test_intact_plan_within_bound_is_byte_identical():
    ops = [{"op": "write_file", "path": "pkg/a.py", "content": _big(1500)}]
    plan = json.dumps([_step("one", ops, "python3 -m pytest -q", ["pkg/a.py"])])
    sanitized = sanitize_malformed_repair_output(plan)
    assert PLANNING_REPAIR_MAX_MALFORMED_OUTPUT_CHARS < len(sanitized)
    assert len(sanitized) <= PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS
    assert compact_invalid_output_excerpt(plan) == sanitized


def test_malformed_json_keeps_head_tail_excerpt():
    text = '[{"description": "x", "ops": [{"op": "write_file", ' + "y" * 3000
    excerpt = compact_invalid_output_excerpt(text)
    assert "...<truncated malformed planning output>..." in excerpt
    assert SUMMARY_MARKER not in excerpt
    assert len(excerpt) <= PLANNING_REPAIR_MAX_MALFORMED_OUTPUT_CHARS + 80


def test_non_plan_json_object_keeps_head_tail_excerpt():
    text = json.dumps({"steps": [_step("s" * 3000)]})
    excerpt = compact_invalid_output_excerpt(text)
    assert "...<truncated malformed planning output>..." in excerpt
    assert SUMMARY_MARKER not in excerpt


# ---------------------------------------------------------------------------
# Structural preservation
# ---------------------------------------------------------------------------


def _large_plan():
    return [
        _step(
            "Implement the parser",
            [
                {"op": "write_file", "path": "pkg/parser.py", "content": _big(1800)},
                {
                    "op": "replace_in_file",
                    "path": "pkg/util.py",
                    "old": "return old_value",
                    "new": _big(900),
                },
            ],
            "python3 -m py_compile pkg/parser.py",
            ["pkg/parser.py", "pkg/util.py"],
        ),
        _step(
            "Add regression tests",
            [
                {
                    "op": "write_file",
                    "path": "tests/test_parser.py",
                    "content": _big(1200),
                }
            ],
            "python3 -m pytest tests/test_parser.py -q",
            ["tests/test_parser.py"],
        ),
        _step(
            "Semantic edit",
            [
                {
                    "op": "replace_in_file",
                    "path": "pkg/cli.py",
                    "selector": {
                        "schema_version": 1,
                        "canonical_path": "pkg/cli.py",
                        "start_byte": 10,
                        "end_byte": 42,
                        "derivation_kind": "python_definition",
                    },
                    "new": _big(600),
                },
                {"op": "append_file", "path": "pkg/cli.py", "content": _big(400)},
            ],
            "python3 -m pytest -q",
            ["pkg/cli.py"],
        ),
        _step("Run acceptance", verification="python3 -m pytest tests -q"),
    ]


def test_large_plan_keeps_every_operation_identity_in_order():
    plan = _large_plan()
    excerpt = compact_invalid_output_excerpt(json.dumps(plan))
    assert excerpt.startswith(SUMMARY_MARKER)
    assert len(excerpt) <= PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS
    expected = [
        ("1.1", 'op="write_file" path="pkg/parser.py" content=<1800 chars>'),
        ("1.2", 'op="replace_in_file" path="pkg/util.py"'),
        ("2.1", 'op="write_file" path="tests/test_parser.py" content=<1200 chars>'),
        ("3.1", 'op="replace_in_file" path="pkg/cli.py" selector={'),
        ("3.2", 'op="append_file" path="pkg/cli.py" content=<400 chars>'),
    ]
    positions = []
    for label, text in expected:
        line = next(
            line for line in excerpt.splitlines() if line.startswith(f"  op {label}:")
        )
        assert text in line
        positions.append(excerpt.index(line))
    assert positions == sorted(positions)
    # Short body text is kept verbatim; large bodies are length markers.
    assert 'old="return old_value"' in excerpt
    assert "new=<900 chars>" in excerpt
    # Semantic target identity and verification actions survive.
    assert '"canonical_path": "pkg/cli.py"' in excerpt
    assert '"derivation_kind": "python_definition"' in excerpt
    assert 'verification="python3 -m pytest tests -q"' in excerpt
    assert "[OMITTED" not in excerpt


def test_invalid_operation_shape_is_rendered_not_normalized():
    plan = [
        _step(
            "bad ops " + "d" * 2000,
            [
                {"op": "patch_file", "file": "pkg/a.py", "diff": _big(900)},
                "write pkg/b.py",
                {"op": "replace_in_file", "path": "pkg/c.py", "old": "", "new": "x"},
            ],
        ),
        _step("Add tests", [{"op": "write_file", "path": "tests/test_a.py"}]),
    ]
    excerpt = compact_invalid_output_excerpt(json.dumps(plan))
    assert excerpt.startswith(SUMMARY_MARKER)
    # Unsupported action and field names are shown as they were.
    assert 'op="patch_file" file="pkg/a.py" diff="' in excerpt
    # An unknown field is shortened as text, never treated as a known body.
    assert "<+" in excerpt.split('file="pkg/a.py"', 1)[1].splitlines()[0]
    assert '<non-object str: "write pkg/b.py">' in excerpt
    # An empty replace anchor is material rejection information.
    assert 'old="" new="x"' in excerpt
    # A missing field is not synthesized.
    line = next(line for line in excerpt.splitlines() if "tests/test_a.py" in line)
    assert "content" not in line


def test_overflow_drops_unrelated_steps_and_keeps_tests_and_rejected_paths():
    plan = [
        _step(
            f"Filler step {index} " + "d" * 300,
            [
                {"op": "write_file", "path": f"pkg/mod_{index}.py", "content": "c" * 90}
                for _ in range(1)
            ],
            "python3 -m py_compile " + " ".join(f"pkg/f{n}.py" for n in range(12)),
            [f"pkg/mod_{index}.py", *(f"pkg/extra_{index}_{n}.py" for n in range(8))],
        )
        for index in range(1, 13)
    ]
    plan.insert(
        6,
        _step(
            "Add tests",
            [{"op": "write_file", "path": "tests/test_mid.py", "content": _big(700)}],
            "python3 -m pytest tests/test_mid.py -q",
            ["tests/test_mid.py"],
        ),
    )
    excerpt = compact_invalid_output_excerpt(
        json.dumps(plan),
        rejection_reasons=["python_source_syntax_invalid: pkg/mod_11.py line 3"],
    )
    assert excerpt.startswith(SUMMARY_MARKER)
    assert len(excerpt) <= PLANNING_REPAIR_INTACT_PLAN_MAX_CHARS
    assert 'path="tests/test_mid.py"' in excerpt
    assert 'path="pkg/mod_11.py"' in excerpt
    omitted = next(line for line in excerpt.splitlines() if line.startswith("[OMITTED"))
    assert "steps" in omitted
    # Deterministic.
    assert excerpt == compact_invalid_output_excerpt(
        json.dumps(plan),
        rejection_reasons=["python_source_syntax_invalid: pkg/mod_11.py line 3"],
    )


@pytest.mark.parametrize("budget", [800, 360, 240, 120])
def test_bounded_summary_respects_caller_budget(budget):
    excerpt = compact_invalid_output_excerpt(
        json.dumps(_large_plan()), max_chars=budget
    )
    assert len(excerpt) <= budget
    if excerpt:
        assert excerpt.startswith(SUMMARY_MARKER)


def test_max_chars_leaves_plans_within_the_intact_bound_to_the_caller():
    ops = [{"op": "write_file", "path": "pkg/a.py", "content": _big(1500)}]
    plan = json.dumps([_step("one", ops, "python3 -m pytest -q", ["pkg/a.py"])])
    assert compact_invalid_output_excerpt(
        plan, max_chars=120
    ) == sanitize_malformed_repair_output(plan)


def test_max_chars_leaves_non_plan_output_to_the_caller():
    text = "prose " * 300
    assert compact_invalid_output_excerpt(
        text, max_chars=120
    ) == compact_invalid_output_excerpt(text)
