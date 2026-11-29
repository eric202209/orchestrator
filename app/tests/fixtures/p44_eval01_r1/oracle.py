"""P43-PRODUCT-02 external oracle: functional correctness + deliverable completeness.

P44-EVAL-01-R2 copy: delivered tests are matched by bare function name with
the submitter's rule (``_run_delivered``): the ``[...]`` parameter suffix is
stripped, every instance of a name is aggregated, and the name fails when any
instance is not ``passed``; a name with no instance is ``absent``. The
historical P02 oracle compared full JUnit names with bare names, so every
parametrized delivered test read as ``absent``, and same-name tests in two
files overwrote each other. P44-EVAL-01-R3: an instance counts for a name only
when its JUnit classname is a delivered file in which that name is new, so a
same-named test elsewhere lends no evidence. Nothing else differs from the
P02 oracle.

Prepared before dispatch; lives outside every evaluated workspace. It rebuilds
the candidate as ``baseline + Change Set files`` and checks:

1. protected acceptance file unchanged;
2. independent acceptance passes on the candidate (functional);
3. the ORIGINAL existing tests pass on the candidate (preservation), and any
   edited existing test file keeps its original test functions;
4. the Change Set adds >=1 new test function in a test file other than the
   acceptance file (deliverable present);
5. the delivered tests pass on the candidate;
6. >=1 delivered new test fails against the baseline source (effectiveness).

Usage: python -I oracle.py BASELINE CHANGE_SET_DIR ACCEPTANCE EXISTING[,EXISTING]
Prints one JSON verdict. Exit 0 only for a complete delivery.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

PYTHON = sys.executable


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def is_test_file(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return name.endswith(".py") and (
        name.startswith("test_") or name.endswith("_test.py")
    )


def test_functions(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name.startswith("test"):
                names.add(node.name)
    return names


def copy_tree(src: Path, dst: Path) -> None:
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns(".agent", "__pycache__", ".pytest_cache"),
    )


def run_pytest(cwd: Path, targets: list[str]) -> dict:
    report = cwd / ".oracle-junit.xml"
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [
            PYTHON,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--junitxml={report}",
            *targets,
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    cases: dict[str, str] = {}
    instances: list[tuple[str, str]] = []
    if report.exists():
        for case in ET.parse(report).iter("testcase"):
            outcome = "passed"
            for child in case:
                if child.tag in ("failure", "error"):
                    outcome = "failed"
                elif child.tag == "skipped":
                    outcome = "skipped"
            cases[case.get("name", "")] = outcome
            instances.append((case.get("name", ""), outcome, case.get("classname", "")))
        report.unlink()
    return {
        "exit": proc.returncode,
        "cases": cases,
        "instances": instances,
        "tail": proc.stdout.strip().splitlines()[-1:],
    }


def owning_file(classname: str, delivered: dict[str, list[str]]) -> str | None:
    """The delivered file whose module the JUnit ``classname`` names."""

    scope = f"{classname}."
    owners = [
        rel for rel in delivered if scope.startswith(rel[:-3].replace("/", ".") + ".")
    ]
    return max(owners, key=len, default=None)


def outcomes_by_function(run: dict, delivered: dict[str, list[str]]) -> dict[str, str]:
    """Per bare new test-function name: its aggregated outcome (submitter rule)."""

    per_name: dict[str, list[str]] = {}
    for name, outcome, classname in run["instances"]:
        name = name.split("[", 1)[0]
        if name in delivered.get(owning_file(classname, delivered), ()):
            per_name.setdefault(name, []).append(outcome)
    result = {}
    for name in sorted({name for group in delivered.values() for name in group}):
        kinds = per_name.get(name) or ["absent"]
        failing = [kind for kind in kinds if kind != "passed"]
        result[name] = failing[0] if failing else "passed"
    return result


def main() -> int:
    baseline = Path(sys.argv[1]).resolve()
    change_set = Path(sys.argv[2]).resolve()
    acceptance = sys.argv[3]
    existing = [item for item in sys.argv[4].split(",") if item]
    manifest = json.loads((change_set / "manifest.json").read_text())
    copied = list(manifest.get("copied_files") or [])
    deleted = list(manifest.get("deleted_files") or [])
    verdict: dict = {
        "task_execution_id": manifest.get("task_execution_id"),
        "copied_files": copied,
        "deleted_files": deleted,
    }
    with tempfile.TemporaryDirectory(prefix="p43p02-oracle-") as tmp:
        tmp_path = Path(tmp)
        candidate = tmp_path / "candidate"
        copy_tree(baseline, candidate)
        for rel in copied:
            target = candidate / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(change_set / "files" / rel, target)
        for rel in deleted:
            (candidate / rel).unlink(missing_ok=True)

        verdict["acceptance_protected"] = acceptance not in copied and sha(
            candidate / acceptance
        ) == sha(baseline / acceptance)

        functional = run_pytest(candidate, [acceptance])
        verdict["functional"] = {
            "passed": sum(v == "passed" for v in functional["cases"].values()),
            "total": len(functional["cases"]),
            "exit": functional["exit"],
        }
        functional_pass = functional["exit"] == 0 and bool(functional["cases"])

        preserved = tmp_path / "preserved"
        copy_tree(candidate, preserved)
        for rel in existing:
            shutil.copy2(baseline / rel, preserved / rel)
        preservation = run_pytest(preserved, existing)
        weakened = []
        for rel in existing:
            if rel in copied:
                before = test_functions((baseline / rel).read_text())
                after = test_functions((candidate / rel).read_text())
                if not before <= after:
                    weakened.append(rel)
        verdict["preservation"] = {
            "exit": preservation["exit"],
            "total": len(preservation["cases"]),
            "edited_existing_tests_dropping_functions": weakened,
        }
        preservation_pass = preservation["exit"] == 0 and not weakened

        delivered: dict[str, list[str]] = {}
        for rel in copied:
            if rel == acceptance or not is_test_file(rel):
                continue
            after = test_functions((candidate / rel).read_text())
            before = (
                test_functions((baseline / rel).read_text())
                if (baseline / rel).exists()
                else set()
            )
            new = sorted(after - before)
            if new:
                delivered[rel] = new
        verdict["delivered_tests"] = delivered

        if not delivered:
            verdict["deliverable"] = "MISSING"
        else:
            on_candidate = run_pytest(candidate, sorted(delivered))
            candidate_new = outcomes_by_function(on_candidate, delivered)
            regress = tmp_path / "regress"
            copy_tree(baseline, regress)
            for rel in delivered:
                target = regress / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(candidate / rel, target)
            on_baseline = run_pytest(regress, sorted(delivered))
            baseline_new = outcomes_by_function(on_baseline, delivered)
            verdict["delivered_on_candidate"] = candidate_new
            verdict["delivered_on_baseline"] = baseline_new
            if any(v != "passed" for v in candidate_new.values()):
                verdict["deliverable"] = "FAILING_ON_CANDIDATE"
            elif not any(v != "passed" for v in baseline_new.values()):
                verdict["deliverable"] = "INEFFECTIVE"
            else:
                verdict["deliverable"] = "COMPLETE"

    verdict["functional_pass"] = functional_pass
    verdict["preservation_pass"] = preservation_pass
    verdict["complete_delivery"] = bool(
        verdict["acceptance_protected"]
        and functional_pass
        and preservation_pass
        and verdict["deliverable"] == "COMPLETE"
    )
    print(json.dumps(verdict, indent=1, sort_keys=True))
    return 0 if verdict["complete_delivery"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
