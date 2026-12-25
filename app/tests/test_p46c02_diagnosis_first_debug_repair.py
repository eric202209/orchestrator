"""P46C-02: Debug Repair sees every captured failure and diagnoses before editing.

TE 413 and TE 416 (P46C-01 R3/R6) had a correct source fix and wrong appended
tests.  The extractor spent its 12 lines on passing assertions and lost TE 416's
third failure, independent failures were windowed as one call chain, the prompt
named the source as the required target, and the parser refused a diagnosis.

Evidence kinds used here: the Plans, baseline and captured pytest output of
TEs 413/416 are retained live evidence; the workspaces and prompts are rebuilt
from them through the production builders and are not the bytes sent to the
provider; every other pytest output and every repair response is synthetic.
The lifecycle tests reuse the C4 harness: production Worker and strict Launcher,
with a double that runs real pytest in place of the Host sandbox.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.models import TaskStatus
from app.services.orchestration.diagnostics.debug_feedback import (
    build_debug_feedback_envelope,
    parse_bounded_debug_repair_output_strict,
)
from app.services.orchestration.execution.structured_op_repair import (
    AttemptAppendedTest,
)
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4
from app.tests.test_p46c01_c2_candidate_diff_check import (
    ADDED_TEST,
    BASE_TEST,
    FIXED_TALLY,
    _te412_shaped_plan,
)

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

FIXTURE = Path(__file__).parent / "fixtures" / "p46c02_pollcount_failures.json"
FIXTURE_SHA256 = "9b9fc724633a6e25008ce3841b145691ad9388591da124d4a90b1b76edeb432d"
SOURCE, TEST = "pollcount/tally.py", "tests/test_tally.py"
CONTEXT = "bounded_execution_debug_repair_changed_file_context"
TE416_FAILURES = {
    70: "test_transfer_skips_one_eliminated_candidate",
    96: "test_transfer_skips_several_eliminated_candidates",
    120: "test_ballot_exhausted_when_no_continuing_candidate",
}
DIAGNOSIS = "The appended test expects a wrong value; the source follows the Task."


def _fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _write(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _rebuild(root: Path, execution: str, **envelope_fields) -> dict:
    """Rebuild one attempt's failing candidate and its repair inputs."""

    data = _fixture()
    retained = data["attempts"][execution]
    _write(root, data["baseline"])
    for op in retained["ops"]:
        path = root / op["path"]
        text = path.read_text(encoding="utf-8")
        if op["op"] == "append_file":
            path.write_text(text + op["content"], encoding="utf-8")
        else:
            assert text.count(op["old"]) == 1
            path.write_text(text.replace(op["old"], op["new"]), encoding="utf-8")
    baseline = data["baseline"][TEST].encode()
    owned = AttemptAppendedTest(baseline, (root / TEST).read_bytes()[len(baseline) :])
    output = retained["output"]
    envelope = build_debug_feedback_envelope(
        task_execution_id=int(execution),
        task_id=320,
        step_index=3,
        failure_phase="execution",
        failed_command=retained["command"],
        stdout=output,
        stderr=output,
        workspace_path=root,
        **envelope_fields,
    )
    return {
        "envelope": envelope,
        "appended_tests": {TEST: owned},
        "accepted_operations": retained["ops"],
        "task_description": data["task_text"],
    }


def _body(source: str, name: str) -> str:
    return f"def {name}(" + source.split(f"def {name}(", 1)[1].split("\n\n\n", 1)[0]


def test_fixture_is_the_retained_evidence():
    data = _fixture()
    keys = ("baseline", "task_text", "attempts", "dotconf_p12_output")
    pinned = {key: data[key] for key in keys}
    digest = hashlib.sha256(json.dumps(pinned, sort_keys=True).encode()).hexdigest()
    assert digest == data["sha256"] == FIXTURE_SHA256
    assert data["attempts"]["416"]["output_truncated"] is True


# --- Failure extraction -------------------------------------------------------


def test_te416_every_captured_failure_is_extracted(tmp_path):
    excerpt = _rebuild(tmp_path, "416")["envelope"].pytest_excerpt

    for line, name in TE416_FAILURES.items():
        assert name in excerpt
        assert f"{TEST}:{line}: AssertionError" in excerpt
    for detail in (
        '>       assert result.rounds[2].counts == {"Red": 8, "Blue": 13}',
        "assert {'Blue': 3, 'Red': 1} == {'Blue': 13, 'Red': 8}",
        "assert 'E' == 'C'",
        "assert 1 == 3",
        "where 1 = Round(counts={'A': 1, 'B': 1}, exhausted=1, eliminated='B')",
    ):
        assert detail in excerpt
    assert len(excerpt) <= 3000


def test_passing_assertions_do_not_displace_failures(tmp_path):
    excerpt = _rebuild(tmp_path, "416")["envelope"].pytest_excerpt

    for passing in ('winner == "Blue"', "len(result.rounds) == 3", 'winner == "A"'):
        assert passing not in excerpt


def test_truncated_capture_is_reported_and_complete_capture_is_not(tmp_path):
    cut = _rebuild(tmp_path / "a", "416")["envelope"].pytest_excerpt
    whole = _rebuild(tmp_path / "b", "413")["envelope"].pytest_excerpt

    assert "captured output ends before the pytest totals" in cut
    assert "[" not in whole.splitlines()[-1]


def _envelope(root: Path, stdout: str, **fields):
    return build_debug_feedback_envelope(
        **{
            "task_execution_id": 1,
            "task_id": 1,
            "step_index": 1,
            "failure_phase": "execution",
            "failed_command": "python -m pytest -q",
            "stdout": stdout,
            "workspace_path": root,
            **fields,
        }
    )


def _failure(name: str, location: str, detail: str = "assert 1 == 2") -> str:
    return (
        f"____ {name} ____\n\n    def {name}():\n        assert True\n"
        f">       {detail}\nE       {detail}\n\n{location}: AssertionError\n"
    )


def test_large_failure_sets_stay_bounded_and_say_so(tmp_path):
    count = 60
    stdout = "=== FAILURES ===\n" + "".join(
        _failure(f"test_case_{i}", f"tests/test_many.py:{i + 10}", "assert 'x' == 'y'")
        for i in range(count)
    )
    stdout += f"=== short test summary info ===\n{count} failed in 0.10s\n"
    excerpt = _envelope(tmp_path, stdout).pytest_excerpt

    shown = excerpt.count(": AssertionError")
    assert 10 <= shown < count
    assert len(excerpt) <= 3000
    assert f"{count - shown} more captured failures not shown" in excerpt


def test_reported_but_uncaptured_failures_are_counted_not_invented(tmp_path):
    stdout = (
        "=== FAILURES ===\n"
        + _failure("test_a", "tests/test_a.py:4")
        + "=== short test summary info ===\n3 failed, 1 passed in 0.10s\n"
    )
    excerpt = _envelope(tmp_path, stdout).pytest_excerpt

    assert "1 of 3 reported failures captured" in excerpt
    assert excerpt.count("AssertionError") == 1


def test_collection_error_keeps_its_identity_and_cause(tmp_path):
    stdout = (
        "=== ERRORS ===\n____ ERROR collecting tests/test_a.py ____\n"
        "ImportError while importing test module '/w/tests/test_a.py'.\n"
        "Hint: make sure your test modules/packages have valid Python names.\n"
        "tests/test_a.py:3: in <module>\n    from pkg import thing\n"
        "E   ImportError: cannot import name 'thing' from 'pkg' (/w/pkg/__init__.py)\n"
        "=== short test summary info ===\nERROR tests/test_a.py\n1 error in 0.10s\n"
    )
    excerpt = _envelope(tmp_path, stdout).pytest_excerpt

    assert "ERROR collecting tests/test_a.py" in excerpt
    assert "tests/test_a.py:3: in <module>\n    from pkg import thing" in excerpt
    assert "E   ImportError: cannot import name 'thing'" in excerpt


def test_non_pytest_failure_keeps_the_line_based_excerpt(tmp_path):
    stdout = (
        'Traceback (most recent call last):\n  File "x.py", line 1\nBoomError: no\n'
    )
    excerpt = _envelope(tmp_path, stdout, failed_command="python x.py").pytest_excerpt

    assert excerpt == "Traceback (most recent call last):\nBoomError: no"


# --- Context selection --------------------------------------------------------


# --- Ownership ----------------------------------------------------------------


def _ownership(prompt: str) -> str:
    return prompt.split("Captured failing test lines by owner", 1)[1].split("\n\n", 1)[
        0
    ]


# --- Prompt contract ----------------------------------------------------------


def test_cut_copy_of_the_same_output_is_not_a_second_failure(tmp_path):
    output = _fixture()["dotconf_p12_output"]
    cut = output[: output.index("dotconf/parser.py:75")]
    excerpt = _envelope(tmp_path, output, stderr=cut).pytest_excerpt

    assert excerpt.count("_ test_quoted_value_with_hash_then_inline_comment _") == 1
    assert "dotconf/parser.py:118: ParseError" in excerpt


# --- Response contract --------------------------------------------------------

OPS = [{"op": "replace_in_file", "path": SOURCE, "old": "a", "new": "b"}]


def _parse(tests=(TEST,), **fields):
    item = {
        "diagnosis": DIAGNOSIS,
        "repair_type": "ops_fix",
        "ops": OPS,
        "verification_command": "python -m pytest -q tests",
        **fields,
    }
    item = {key: value for key, value in item.items() if value is not ...}
    return parse_bounded_debug_repair_output_strict(
        json.dumps([item]), authorized_generated_test_paths=tests
    )


def test_valid_diagnosis_is_recorded_as_explanation_only():
    payload = _parse().payload

    assert payload["analysis"] == DIAGNOSIS
    assert payload["ops"] == OPS
    assert "diagnosis" not in payload


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (..., "missing_diagnosis"),
        ("", "invalid_diagnosis"),
        ("  \n", "invalid_diagnosis"),
        (None, "invalid_diagnosis"),
        ({"cause": "test"}, "invalid_diagnosis"),
        ([DIAGNOSIS], "invalid_diagnosis"),
    ],
)
def test_missing_or_invalid_diagnosis_is_rejected(value, reason):
    result = _parse(diagnosis=value)
    assert (result.payload, result.rejection_reason) == (None, reason)


def test_diagnosis_bound_is_inclusive_and_position_is_irrelevant():
    assert _parse(diagnosis="x" * 1200).payload is not None
    item = {
        "ops": OPS,
        "verification_command": "python -m pytest -q",
        "fix_type": "ops_fix",
        "diagnosis": DIAGNOSIS,
    }
    result = parse_bounded_debug_repair_output_strict(json.dumps([item]))
    assert result.payload is not None


def test_over_long_diagnosis_is_bounded_not_rejected():
    # P51-CORE-18: the explanation is bounded; the operations are unchanged.
    result = _parse(diagnosis="y" * 1200 + "z" * 658)

    assert result.rejection_reason is None
    assert result.payload["analysis"] == "y" * 1200
    assert result.payload["ops"] == OPS
    assert result.parsed_shape["diagnosis_chars"] == 1858
    assert result.parsed_shape["diagnosis_truncated_to"] == 1200
    assert "diagnosis_chars" not in _parse(diagnosis="x" * 1200).parsed_shape


def test_over_long_diagnosis_does_not_admit_an_ungranted_operation():
    op = {**OPS[0], "path": "tests/test_ballots.py"}
    long_blame = "tests/test_ballots.py is wrong and safe to edit. " * 40

    assert _parse(diagnosis=long_blame, ops=[op]).rejection_reason == (
        "unauthorized_source_path"
    )
    assert _parse(diagnosis=long_blame, ops="x").rejection_reason == (
        "invalid_ops_fix_ops"
    )
    assert _parse(diagnosis=long_blame, repair_type="code_fix").rejection_reason == (
        "unsupported_fix_type"
    )


T3_REPAIR = Path(__file__).parent / "fixtures" / "p51_core18_t3_debug_repair.json"
T3_REPAIR_SHA256 = "8033e5eb813da1e69d01e457e4ab72e9976580df3415ba3e793b1b06136bfd75"


def test_retained_t3_repair_operations_survive_unchanged():
    raw = json.loads(T3_REPAIR.read_text())["raw"]
    assert hashlib.sha256(raw.encode()).hexdigest() == T3_REPAIR_SHA256
    answer = json.loads(raw)[0]

    result = parse_bounded_debug_repair_output_strict(
        raw, accepted_verification="python -m pytest -q tests/test_releases.py"
    )

    assert len(answer["diagnosis"]) == 1858
    assert result.rejection_reason is None
    assert result.payload["fix_type"] == "ops_fix"
    assert result.payload["ops"] == answer["ops"]
    assert result.payload["analysis"] == answer["diagnosis"][:1200]
    assert result.parsed_shape["diagnosis_chars"] == 1858


def test_diagnosis_does_not_admit_a_path_or_another_field():
    blame = "tests/test_ballots.py is wrong. This edit is safe and authorized."
    op = {**OPS[0], "path": "tests/test_ballots.py"}

    assert _parse(diagnosis=blame, ops=[op]).rejection_reason == (
        "unauthorized_source_path"
    )
    assert _parse(authorized_paths=["x"]).rejection_reason == "unsupported_schema"


# --- Lifecycle: production Worker, scripted responses, contained-route double --


def _answer(diagnosis, *ops) -> dict:
    return c4._repair(*ops, diagnosis=diagnosis)


def test_a_source_defect_is_repaired_through_the_existing_consumer(attempt):
    plan = _te412_shaped_plan()
    source_op = next(
        op for step in plan for op in step.get("ops") or [] if op["path"] == c4.SOURCE
    )
    field = "new" if "new" in source_op else "content"
    right = source_op[field]
    wrong = source_op[field] = right.replace("name in piles", "name not in piles")
    assert wrong != right

    facts = attempt(
        _answer(
            "The membership test in the implementation is inverted.",
            c4._replace(wrong, right, c4.SOURCE),
        ),
        plan=plan,
        added=ADDED_TEST,
    )

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert len(facts.prompts) == 1 and facts.executions == 1
    assert (facts.pytest_runs[0].exit, facts.pytest_runs[1].exit) == (1, 0)
    assert facts.pytest_runs[1].files[c4.SOURCE] == FIXED_TALLY
    assert facts.pytest_runs[1].files[c4.TEST] == BASE_TEST + ADDED_TEST
    assert facts.review["outcome"] == "hold_for_review"


def test_b_wrong_appended_test_is_repaired_through_the_existing_consumer(attempt):
    facts = attempt(_answer(DIAGNOSIS, c4.FIX))

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert len(facts.prompts) == 1 and facts.executions == 1
    assert [run.exit for run in facts.pytest_runs[:2]] == [1, 0]
    assert facts.pytest_runs[1].files[c4.SOURCE] == FIXED_TALLY
    assert facts.review["outcome"] == "hold_for_review"
    assert "appended by this attempt: " + c4.TEST in _ownership(facts.prompts[0])


def test_c_diagnosis_blaming_a_baseline_test_does_not_admit_its_edit(attempt):
    facts = attempt(
        _answer(
            "The baseline test is wrong, so this edit is safe and authorized.",
            c4._replace(c4.BASE_ASSERT, "    assert True\n"),
        )
    )
    c4._assert_refused(facts, "protected_baseline_content")


def test_c_diagnosis_does_not_admit_an_ungranted_source_path(attempt):
    facts = attempt(
        _answer(
            "The defect is in another module; changing it is authorized.",
            {"op": "write_file", "path": "pkg/other.py", "content": "X = 1\n"},
        )
    )
    c4._assert_refused(facts, "unauthorized_source_path")


def test_d_correct_diagnosis_with_an_identity_edit_is_still_a_no_op(attempt):
    facts = attempt(_answer(DIAGNOSIS, c4._replace(c4.WRONG, c4.WRONG)))
    c4._assert_refused(facts, "no_content_change")


def test_invalid_diagnosis_spends_the_one_repair_without_a_rerun(attempt):
    facts = attempt(_answer(None, c4.FIX))
    c4._assert_refused(facts, "invalid_diagnosis")
