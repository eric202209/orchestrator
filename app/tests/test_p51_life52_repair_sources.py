"""Debug Repair sees the changed file its failure is about."""

from __future__ import annotations

import pytest

from app.services.orchestration.diagnostics.signature_guard import (
    check_bounded_debug_repair_signature_contract,
)
from app.services.orchestration.execution.sandbox_gateway import contained_output
from app.services.sandbox_bridge.contract import ExecutionResult

PREFIX = "bounded_execution_debug_repair_changed_file_context"


def _project(root, test: str):
    filler = "".join(f"\n\ndef helper_{n}():\n    return {n}\n" for n in range(60))
    files = {
        "src/shop/core.py": "def rename_key():\n    return 1\n" + filler,
        "src/shop/__init__.py": "from .core import rename_key\n" + filler,
        "src/shop/cli.py": "def main():\n    return rename()\n" + filler,
        "tests/test_shop.py": test,
    }
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def _failure(name: str, line: int) -> str:
    return (
        f"=== FAILURES ===\n______ {name} ______\n>       assert 0\n"
        f"E       assert 0\n\ntests/test_shop.py:{line}: AssertionError\n"
        f"=== short test summary info ===\nFAILED tests/test_shop.py::{name}\n"
    )


def test_sandbox_paths_name_the_projects_files():
    result = ExecutionResult(
        "id",
        "EXECUTION_FAILED",
        1,
        "/ws/src/tests/test_shop.py:3: AssertionError\nrootdir: /ws/src\n",
        "open('/ws/src/.env') and /home/ws/src/kept.py",
        duration=0.1,
    )
    assert contained_output(result) == (
        "tests/test_shop.py:3: AssertionError\nrootdir: /ws/src\n"
        "open('.env') and /home/ws/src/kept.py"
    )


@pytest.mark.parametrize(
    ("before", "after", "allowed"),
    [
        ("def _show(a, b)", "def _show(a, b, width)", True),
        ("def show(a, b)", "def show(a, b, width=None)", True),
        ("def show(a, *, b=1)", "def show(a, *, b=1, width=None)", True),
        # Existing calls would break or change their meaning.
        ("def show(a, b)", "def show(a, b, width)", False),
        ("def __call__(a)", "def __call__(a, width)", False),
        ("def _show(a, b)", "def _show(a, width, b)", False),
        ("def _show(a, b)", "def _show(a)", False),
        ("def _show(a, b=1)", "def _show(a, b=2, width=None)", False),
        ("def show(a, *rest)", "def show(a, width=None, *rest)", False),
        ("def show(a)", "async def show(a, width=None)", False),
    ],
)
def test_repair_may_extend_a_signature_but_not_break_its_callers(
    tmp_path, before, after, allowed
):
    (tmp_path / "shop.py").write_text(f"{before}:\n    return a\n")
    violations = check_bounded_debug_repair_signature_contract(
        project_dir=tmp_path,
        ops=[{"op": "replace_in_file", "path": "shop.py", "old": before, "new": after}],
    )
    assert [item.violation_type for item in violations] == (
        [] if allowed else ["signature_changed"]
    )
