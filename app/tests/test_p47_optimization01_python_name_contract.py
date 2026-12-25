"""P47-OPTIMIZATION-01 — one compiler-resolved undefined-name contract.

The undefined test-name and decorator-root findings come from the compiler's
own scopes, computed once per written text.  Candidate code is compiled, never
executed.  Provider-free.
"""

from __future__ import annotations


from app.services.orchestration.validation.integrity import scan_test_file_changes

TEST = "tests/test_core.py"


def test_step_integrity_scan_uses_the_same_scopes(tmp_path):
    (tmp_path / "tests").mkdir()
    target = tmp_path / TEST
    target.write_text("def test_a():\n    assert list(map(lambda x: x, [1]))\n")
    assert scan_test_file_changes([TEST], tmp_path) == []
    target.write_text("def test_a():\n    assert missing and missing\n")
    findings = scan_test_file_changes([TEST], tmp_path)
    assert [(f.code, f.line) for f in findings] == [("undefined_test_name", 2)]
