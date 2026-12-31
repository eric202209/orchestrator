"""P51-CORE-53: the repair request shows the failure and the code it is about."""

from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.services.orchestration.diagnostics.change_repair import (
    build_change_repair_prompt,
)
from app.services.orchestration.diagnostics.debug_feedback import (
    build_debug_feedback_envelope,
    classify_debug_failure,
)
from app.services.orchestration.execution.sandbox_gateway import contained_output

TASK = "Add a currency argument to report(). " + "Details that matter. " * 100 + "END."
SHOP = (
    "import json\n\n\n"
    "def load(path):\n    return json.loads(open(path).read())\n\n\n"
    "def unrelated():\n    return 'never shown'\n\n\n"
    + "FILLER = 1\n" * 2000
    + "\n\ndef render(rows):\n    return ', '.join(rows)\n\n\n"
    "def report(rows, currency='EUR'):\n    return render(rows, currency)\n"
)
TESTS = (
    "import pytest\nimport shop\n\n\n"
    "@pytest.fixture\ndef rows():\n    return ['a', 'b']\n\n\n"
    "def test_old():\n    assert shop.load\n\n\n"
    "def test_report(rows):\n    # the whole test is shown\n"
    "    assert shop.report(rows) == 'a, b EUR'\n"
)
OUTPUT = (
    "=================================== FAILURES ===================================\n"
    "_________________________________ test_report __________________________________\n"
    "tests/test_shop.py:16: in test_report\n"
    "    assert shop.report(rows) == 'a, b EUR'\n"
    "shop.py:{line}: in report\n"
    "    return render(rows, currency)\n"
    "E   TypeError: render() takes 1 positional argument but 2 were given\n"
    "=========================== short test summary info ============================\n"
    "FAILED tests/test_shop.py::test_report - TypeError\n"
    "1 failed, 1 passed in 0.01s\n"
)


@pytest.fixture
def repair(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "shop.py").write_text(SHOP, encoding="utf-8")
    (tmp_path / "tests" / "test_shop.py").write_text(TESTS, encoding="utf-8")

    def build(task: str = TASK, **facts):
        envelope = build_debug_feedback_envelope(
            task_execution_id=1,
            task_id=1,
            step_index=2,
            failure_phase="step_verification",
            failed_command="python -m pytest -q tests/test_shop.py",
            return_code=1,
            stdout=OUTPUT.format(line=SHOP.count("\n")),
            changed_files=["shop.py", "tests/test_shop.py"],
            workspace_path=tmp_path,
        )
        given = {
            "accepted_operations": [
                {
                    "op": "replace_in_file",
                    "path": "shop.py",
                    "old": "def report(rows):\n    return render(rows)\n",
                    "new": "def report(rows, currency='EUR'):\n"
                    "    return render(rows, currency)\n",
                }
            ],
            "editable_source_paths": ["shop.py"],
            "authorized_generated_test_paths": ["tests/test_shop.py"],
        }
        return build_change_repair_prompt(
            envelope, task_description=task, **{**given, **facts}
        )

    return build


def test_the_request_holds_the_whole_task_failure_test_and_code(repair):
    prompt = repair().prompt

    assert TASK in prompt
    assert "render() takes 1 positional argument but 2 were given" in prompt
    # The failing test and the fixture it uses.
    assert "# the whole test is shown" in prompt
    assert "return ['a', 'b']" in prompt
    # The changed function, and the one the error names although it is unchanged.
    assert "def report(rows, currency='EUR'):" in prompt
    assert "def render(rows):" in prompt
    assert "never shown" not in prompt
    assert prompt.count("FILLER = 1") < 40


def test_what_may_change_is_stated_once(repair):
    prompt = repair().prompt
    allowed = prompt.split("## WHAT YOU MAY CHANGE", 1)[1].split("##", 1)[0]
    assert "- shop.py" in allowed
    assert "- tests/test_shop.py: the tests you wrote" in allowed
    assert "the project's own tests" in allowed


def test_only_a_completely_shown_file_is_reported_complete(repair):
    metadata = repair().metadata
    key = "bounded_execution_debug_repair_changed_file_context_complete_paths"
    assert "shop.py" not in metadata[key]


def test_a_step_without_its_own_check_is_asked_for_one(repair):
    assert "verification_command" not in repair().prompt
    assert "verification_command" in repair(step_owns_verification=False).prompt


def test_a_long_task_leaves_less_room_for_source_and_still_fits(repair, monkeypatch):
    from app.config import settings
    from app.services.orchestration.planning.planner import fits_provider_request

    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_MAX_INPUT_BYTES", 14_000)
    long_task = "Requirement. " * 450 + "END."
    prompt = repair(task=long_task).prompt
    assert long_task in prompt
    assert fits_provider_request(prompt)


def test_a_missing_fixture_is_a_failing_test_not_a_missing_tool():
    output = "E       fixture 'signer' not found\n1 error in 0.1s\n=== FAILURES ===\n"
    command = "python -m pytest -q tests/test_a.py"
    assert (
        classify_debug_failure(failed_command=command, stdout=output)
        == "pytest_failure"
    )
    assert (
        classify_debug_failure(failed_command=command, stderr="sh: pytest: not found")
        == "missing_dependency"
    )


# --- A test that never ends -----------------------------------------------


@pytest.mark.parametrize(
    "output, shown",
    [
        # Nothing names a place: the file to be corrected is shown all the same.
        ("exit status 1", "return 'helper'"),
        # A program that failed outside pytest names it.
        (
            'Traceback:\n  File "/ws/app.py", line 2, in <module>\n'
            '  File "lib.py", line 2, in helper\nValueError: x',
            "raise ValueError",
        ),
        ("lib.py:2: error: Incompatible return value type", "raise ValueError"),
    ],
)
def test_a_failure_without_a_test_report_still_shows_source(tmp_path, output, shown):
    (tmp_path / "app.py").write_text("def main():\n    return 'helper'\n")
    (tmp_path / "lib.py").write_text("def helper():\n    raise ValueError\n")
    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=0,
        failure_phase="step_verification",
        failed_command="python app.py",
        return_code=1,
        stderr=output,
        workspace_path=tmp_path,
    )
    result = build_change_repair_prompt(
        envelope, task_description=TASK, editable_source_paths=["app.py"]
    )

    assert "### app.py (the complete file)" in result.prompt
    assert shown in result.prompt


def _stopped_run(tmp_path, *, status: str = "TIMEOUT") -> str:
    """pytest's own hang report from a real run, as the Sandbox returns it."""

    (tmp_path / "tests").mkdir()
    (tmp_path / "endless.py").write_text(
        "def search(items):\n    for item in items:\n        pass\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_endless.py").write_text(
        "from itertools import count\nfrom threading import Thread\n\n"
        "import endless\n\n\n"
        "def consumer():\n    endless.search(count())\n\n\n"
        "def test_search():\n"
        "    Thread(target=consumer, daemon=True).start()\n"
        "    assert endless.search(count()) is None\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    command += ["--override-ini=faulthandler_timeout=1", "tests"]
    with pytest.raises(subprocess.TimeoutExpired) as stopped:
        subprocess.run(
            command,
            cwd=tmp_path,
            env={"PYTHONPATH": str(tmp_path), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            timeout=6,
        )
    root = str(tmp_path)
    return contained_output(
        SimpleNamespace(
            stdout=(stopped.value.stdout or b"").decode().replace(root, "/ws/src"),
            stderr=(stopped.value.stderr or b"").decode().replace(root, "/ws/src"),
            execution_status=status,
        )
    )


def test_a_hanging_test_is_reported_like_any_failing_test(tmp_path):
    output = _stopped_run(tmp_path)

    assert "____ test_search ____" in output
    assert "tests/test_endless.py:13: in test_search" in output
    # Another thread that is still running is not what the test hangs in.
    assert "consumer" not in output
    assert "endless.py:" in output and "Timeout" in output
    assert "site-packages" not in output
    command = "python -m pytest -q tests"
    assert (
        classify_debug_failure(failed_command=command, stdout=output)
        == "pytest_failure"
    )


@pytest.mark.parametrize(
    "stderr",
    ["", 'Timeout (0:00:05)!\nThread 0x1 (most recent call first):\n  File "/x.py"'],
)
def test_a_stopped_run_without_a_known_test_keeps_its_output(stderr):
    result = SimpleNamespace(
        stdout="..", stderr=stderr, execution_status="TIMEOUT", truncated=False
    )
    assert contained_output(result) == "\n".join(filter(None, ["..", stderr]))
