"""P44-EVAL-01-R2: P02 oracle test identity for delivered regression tests.

The historical P02 oracle keyed JUnit results by their full ``name``
(``test_x[a-1]``) but looked delivered tests up by bare AST function name
(``test_x``), so every parametrized delivered test read as ``absent`` and the
deliverable became ``FAILING_ON_CANDIDATE``. The corrected oracle uses the
submitter's existing rule (``_run_delivered``): strip the parameter suffix,
aggregate every instance of a bare name, and fail the name when any instance
is not ``passed``; a name with no instance stays ``absent``.

Each case runs the real oracle script (vendored, sha-pinned) as a subprocess
on a tiny synthetic baseline and Change Set; no network, DB or provider.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from scripts.maintenance import p43_c2_trusted_submitter as submitter

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p44_eval01_r1"
ORACLE = FIXTURES / "oracle.py"
HISTORICAL = FIXTURES / "p02_oracle_historical.py"
HISTORICAL_SHA256 = "b28ea4b22e26942b3e8462db62c2f4d790a4dd293d00e5a228a1b3e09687ecdc"

BASELINE = {
    "pkg/__init__.py": "",
    "pkg/mod.py": "def inc(x):\n    return x\n",  # defect: should add one
    "tests/test_acceptance.py": "from pkg.mod import inc\n\n\ndef test_inc():\n    assert inc(1) == 2\n",
    "tests/test_existing.py": "from pkg.mod import inc\n\n\ndef test_callable():\n    assert callable(inc)\n",
}
FIX = {"pkg/mod.py": "def inc(x):\n    return x + 1\n"}
HEADER = "import pytest\n\nfrom pkg.mod import inc\n\n\n"


def _oracle(tmp_path: Path, files: dict[str, str], oracle: Path = ORACLE) -> dict:
    baseline = tmp_path / "baseline"
    for rel, text in BASELINE.items():
        (baseline / rel).parent.mkdir(parents=True, exist_ok=True)
        (baseline / rel).write_text(text)
    change_set = tmp_path / "cs"
    for rel, text in files.items():
        (change_set / "files" / rel).parent.mkdir(parents=True, exist_ok=True)
        (change_set / "files" / rel).write_text(text)
    (change_set / "manifest.json").write_text(
        json.dumps({"copied_files": sorted(files), "deleted_files": []})
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(oracle),
            str(baseline),
            str(change_set),
            "tests/test_acceptance.py",
            "tests/test_existing.py",
        ],
        capture_output=True,
        text=True,
        timeout=240,
    )
    return json.loads(proc.stdout)


def _candidate(*tests: tuple[str, str]) -> dict[str, str]:
    return {**FIX, **{rel: HEADER + body for rel, body in tests}}


PLAIN = "def test_inc_adds_one():\n    assert inc(1) == 2\n"
PARAM_ALL_FAIL_BASELINE = (
    "@pytest.mark.parametrize('x', [1, 5])\n"
    "def test_inc_param(x):\n    assert inc(x) == x + 1\n"
)
PARAM_ONE_FAILS_BASELINE = (
    "@pytest.mark.parametrize('x, y', [(0, 1), (1, 2)])\n"
    "def test_inc_param(x, y):\n    assert inc(x) >= y - 1 and inc(x) == y\n"
)
PARAM_ONE_FAILS_CANDIDATE = (
    "@pytest.mark.parametrize('x, y', [(1, 2), (2, 4)])\n"
    "def test_inc_param(x, y):\n    assert inc(x) == y\n"
)
PASSES_BOTH = (
    "@pytest.mark.parametrize('x', [1, 2])\n"
    "def test_inc_is_int(x):\n    assert isinstance(inc(x), int)\n"
)


def test_vendored_historical_oracle_is_the_p02_oracle():
    assert hashlib.sha256(HISTORICAL.read_bytes()).hexdigest() == HISTORICAL_SHA256


@pytest.mark.parametrize(
    "files, deliverable",
    [
        pytest.param(_candidate(("tests/test_new.py", PLAIN)), "COMPLETE", id="plain"),
        pytest.param(
            _candidate(("tests/test_new.py", PARAM_ALL_FAIL_BASELINE)),
            "COMPLETE",
            id="param-all-pass-candidate",
        ),
        pytest.param(
            _candidate(("tests/test_new.py", PARAM_ONE_FAILS_BASELINE)),
            "COMPLETE",
            id="param-one-instance-fails-baseline",
        ),
        pytest.param(
            _candidate(("tests/test_new.py", PARAM_ONE_FAILS_CANDIDATE)),
            "FAILING_ON_CANDIDATE",
            id="param-one-instance-fails-candidate",
        ),
        pytest.param(
            _candidate(("tests/test_new.py", PASSES_BOTH)),
            "INEFFECTIVE",
            id="param-passes-both",
        ),
        pytest.param(
            _candidate(
                (
                    "tests/test_new.py",
                    "if False:\n    def test_never_collected():\n        assert inc(1) == 2\n",
                )
            ),
            "FAILING_ON_CANDIDATE",
            id="defined-but-no-result",
        ),
        pytest.param(
            _candidate(
                (
                    "tests/test_new.py",
                    "class TestInc:\n"
                    "    @pytest.mark.parametrize('x', [1, 2])\n"
                    "    def test_method(self, x):\n        assert inc(x) == x + 1\n",
                )
            ),
            "COMPLETE",
            id="param-class-method",
        ),
        pytest.param(
            _candidate(
                ("tests/test_a.py", "def test_same():\n    assert inc(1) == 2\n"),
                ("tests/test_b.py", "def test_same():\n    assert inc(1) == 3\n"),
            ),
            "FAILING_ON_CANDIDATE",
            id="same-name-two-files-one-fails-candidate",
        ),
        pytest.param(
            _candidate(
                ("tests/test_a.py", "def test_same():\n    assert inc(1) == 2\n"),
                (
                    "tests/test_b.py",
                    "def test_same():\n    assert isinstance(inc(1), int)\n",
                ),
            ),
            "COMPLETE",
            id="same-name-two-files-one-fails-baseline",
        ),
        pytest.param(
            _candidate(
                (
                    "tests/test_new.py",
                    "@pytest.mark.parametrize('x', [1, pytest.param(2, marks=pytest.mark.skip)])\n"
                    "def test_inc_param(x):\n    assert inc(x) == x + 1\n",
                )
            ),
            "FAILING_ON_CANDIDATE",
            id="param-skipped-instance",
        ),
        pytest.param(
            _candidate(
                (
                    "tests/test_new.py",
                    "@pytest.mark.parametrize('x, y', [(1, 2), pytest.param(2, 0, marks=pytest.mark.xfail)])\n"
                    "def test_inc_param(x, y):\n    assert inc(x) == y\n",
                )
            ),
            "FAILING_ON_CANDIDATE",
            id="param-xfailed-instance",
        ),
        pytest.param(
            _candidate(
                (
                    "tests/test_new.py",
                    "@pytest.mark.parametrize('x', [1, pytest.param(2, marks=pytest.mark.xfail)])\n"
                    "def test_inc_param(x):\n    assert inc(x) == x + 1\n",
                )
            ),
            "COMPLETE",  # non-strict XPASS is reported as passed by pytest
            id="param-xpass-instance",
        ),
        pytest.param(
            _candidate(
                (
                    "tests/test_new.py",
                    "@pytest.fixture\ndef broken():\n    raise RuntimeError('setup')\n\n\n"
                    "@pytest.mark.parametrize('x', [1, 2])\n"
                    "def test_inc_param(x, broken):\n    assert inc(x) == x + 1\n",
                )
            ),
            "FAILING_ON_CANDIDATE",
            id="param-errored-instances",
        ),
    ],
)
def test_delivered_test_identity(tmp_path, files, deliverable):
    verdict = _oracle(tmp_path, files)
    assert verdict["deliverable"] == deliverable, verdict
    assert verdict["functional_pass"] and verdict["preservation_pass"]
    assert verdict["complete_delivery"] is (deliverable == "COMPLETE")


def test_historical_oracle_misclassifies_a_passing_parametrized_test(tmp_path):
    """The confirmed defect, reproduced on the unchanged P02 oracle."""

    verdict = _oracle(
        tmp_path, _candidate(("tests/test_new.py", PARAM_ALL_FAIL_BASELINE)), HISTORICAL
    )
    assert verdict["deliverable"] == "FAILING_ON_CANDIDATE"
    assert verdict["delivered_on_candidate"] == {"test_inc_param": "absent"}


def test_functional_and_preservation_counts_are_unchanged(tmp_path):
    files = _candidate(("tests/test_new.py", PARAM_ALL_FAIL_BASELINE))
    fixed = _oracle(tmp_path / "fixed", files)
    historical = _oracle(tmp_path / "historical", files, HISTORICAL)
    for key in (
        "acceptance_protected",
        "functional",
        "preservation",
        "delivered_tests",
    ):
        assert fixed[key] == historical[key], key


# P44-EVAL-01-R3: test identity is (delivered file, bare name). The new test
# ``test_callable`` passes on both; the same-named existing test, edited in
# another delivered file, fails on the baseline. That failure lends no
# evidence to the new test, so the delivery is INEFFECTIVE, exactly as when
# the new test has its own name.
BORROWING = {
    **FIX,
    "tests/test_existing.py": BASELINE["tests/test_existing.py"].replace(
        "assert callable(inc)", "assert inc(1) == 2"
    )
    + "\n\ndef test_extra():\n    assert callable(inc)\n",
    "tests/test_new.py": HEADER + "def test_callable():\n    assert inc(1) > 0\n",
}


def test_same_named_test_in_another_file_lends_no_effectiveness(tmp_path):
    verdict = _oracle(tmp_path / "oracle", BORROWING)
    assert verdict["delivered_tests"] == {
        "tests/test_existing.py": ["test_extra"],
        "tests/test_new.py": ["test_callable"],
    }
    assert verdict["delivered_on_baseline"]["test_callable"] == "passed"
    assert verdict["deliverable"] == "INEFFECTIVE"
    renamed = {
        **BORROWING,
        "tests/test_new.py": BORROWING["tests/test_new.py"].replace(
            "test_callable", "test_positive"
        ),
    }
    assert _oracle(tmp_path / "renamed", renamed)["deliverable"] == "INEFFECTIVE"

    probe = tmp_path / "probe"  # the baseline source with the delivered tests
    tests = {rel: text for rel, text in BORROWING.items() if rel not in FIX}
    for rel, text in {**BASELINE, **tests}.items():
        (probe / rel).parent.mkdir(parents=True, exist_ok=True)
        (probe / rel).write_text(text)
    run = submitter._run_delivered(probe, verdict["delivered_tests"])
    assert run["cases"]["test_callable"] == "passed"
    assert run["status"] == "COLLECTION_OR_IMPORT_FAILURE"
    assert submitter._baseline_result(run) != "ASSERTION_FAILURE"
