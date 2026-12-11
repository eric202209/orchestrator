"""P47-OPTIMIZATION-01 — one compiler-resolved undefined-name contract.

The undefined test-name and decorator-root findings come from the compiler's
own scopes, computed once per written text.  Candidate code is compiled, never
executed.  Provider-free.
"""

from __future__ import annotations

import ast

import pytest

from app.services.orchestration.validation.integrity import (
    scan_python_test_text,
    scan_test_file_changes,
)
from app.services.orchestration.validation.rules import contract_python
from app.services.orchestration.validation.rules.contract_python import (
    _plan_undefined_python_names,
    _undefined_python_names,
)

TEST = "tests/test_core.py"


def _names(text: str, path: str = TEST) -> tuple[list[str], list[str]]:
    found = _undefined_python_names(path, text)
    return [n for n, _ in found.test_names], [n for n, _ in found.decorators]


@pytest.mark.parametrize(
    "text",
    [
        # Retained more-itertools shapes (EVAL-16 A / CORE-25).
        "class TestX:\n    def test_falsey(self):\n"
        "        class FalseyKey:\n            def __init__(self, x):\n"
        "                self.x = x\n            def key(self, x):\n"
        "                return x\n        assert FalseyKey(1)\n",
        "def test_a():\n    assert list(map(lambda x: x, [1])) == [1]\n",
        "def test_a():\n    def inner(a, /, *b, c=1, **d):\n"
        "        return a, b, c, d\n    assert inner(1)\n",
        "def test_a():\n    def wrap(f):\n        return f\n"
        "    @wrap\n    def inner():\n        return 1\n    assert inner()\n",
        "class A:\n    @property\n    def v(self):\n        return 1\n"
        "    @v.setter\n    def v(self, value):\n        pass\n"
        "def test_a():\n    assert A().v == 1\n",
        "try:\n    import tomllib\nexcept ImportError:\n    tomllib = None\n"
        "def test_a():\n    assert tomllib\n",
        "def test_a(request):\n    try:\n        assert 1 / 0\n"
        "    except ZeroDivisionError as exc:\n        assert exc\n",
        "def test_a(v):\n    match v:\n        case {'k': k, **rest}:\n"
        "            assert k and rest\n",
        "def test_a():\n    if (n := 3) > 2:\n        assert n\n",
        "def setup():\n    global shared\n    shared = 1\n"
        "def test_a():\n    assert shared\n",
        "def test_a(*, k=None):\n    total = 0\n    def bump():\n"
        "        nonlocal total\n        total += 1\n    bump()\n"
        "    assert total and not k\n",
        "from pkg import *\ndef test_a():\n    assert anything\n",
        "globals().update(a=1)\ndef test_a():\n    assert a\n",
        "def test_a():\n    assert __file__ and __name__\n",
    ],
)
def test_valid_scopes_are_not_findings(text):
    assert _names(text) == ([], [])
    assert not [
        f for f in scan_python_test_text(text, TEST) if f.code == "undefined_test_name"
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("def test_a():\n    assert missing == 1\n", (["missing"], [])),
        ("def test_a():\n    assert [missing(i) for i in [1]]\n", (["missing"], [])),
        # A nested binding does not define the name in the enclosing test.
        (
            "def test_a():\n    assert list(map(lambda x: x, [1]))\n    assert x\n",
            (["x"], []),
        ),
        ("def test_a():\n    [i for i in [1]]\n    assert i\n", (["i"], [])),
        # A test function's own decorator counts for both contracts.
        (
            "@missing.mark\ndef test_a():\n    assert 1 == 1\n",
            (["missing"], ["missing"]),
        ),
        # A decorator of a nested function is inside the test as well.
        (
            "def test_a():\n    @missing\n    def f():\n        return 1\n    assert f()\n",
            (["missing"], ["missing"]),
        ),
        # A decorator bound only inside another function.
        (
            "def other():\n    def wrap(f):\n        return f\n"
            "@wrap\ndef test_a():\n    assert 1\n",
            (["wrap"], ["wrap"]),
        ),
        ("def helper():\n    return missing\n", ([], [])),
    ],
)
def test_genuine_undefined_names_remain_findings(text, expected):
    assert _names(text) == expected


def test_module_names_resolve_only_test_functions_in_test_files():
    text = "@missing\ndef test_a():\n    assert other\n"
    assert _names(text, "pkg/core.py") == ([], ["missing"])


def test_uncompilable_text_has_no_name_findings():
    # Syntax stays with the syntax contract and contained verification.
    assert _names("def test_a(:\n") == ([], [])
    assert _names("return missing\n") == ([], [])


def test_candidate_is_compiled_but_never_executed(tmp_path):
    marker = tmp_path / "executed"
    text = (
        f"open({str(marker)!r}, 'w').write('x')\n" "def test_a():\n    assert missing\n"
    )
    assert _names(text) == (["missing"], [])
    assert not marker.exists()


def test_step_integrity_scan_uses_the_same_scopes(tmp_path):
    (tmp_path / "tests").mkdir()
    target = tmp_path / TEST
    target.write_text("def test_a():\n    assert list(map(lambda x: x, [1]))\n")
    assert scan_test_file_changes([TEST], tmp_path) == []
    target.write_text("def test_a():\n    assert missing and missing\n")
    findings = scan_test_file_changes([TEST], tmp_path)
    assert [(f.code, f.line) for f in findings] == [("undefined_test_name", 2)]


def test_each_write_is_parsed_once_for_both_contracts(tmp_path, monkeypatch):
    parses: list[str] = []
    real = ast.parse
    monkeypatch.setattr(
        contract_python.ast,
        "parse",
        lambda text, *a, **k: (parses.append(text), real(text, *a, **k))[1],
    )
    plan = [
        {"ops": [{"op": "write_file", "path": path, "content": content}]}
        for path, content in (
            (TEST, "@missing\ndef test_a():\n    assert other\n"),
            ("pkg/core.py", "VALUE = 1\n"),
        )
    ]
    assert _plan_undefined_python_names(plan, tmp_path) == ([TEST], [TEST])
    assert len(parses) == 2
