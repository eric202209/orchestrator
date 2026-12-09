"""P47-CORE-13: one baseline-aware completeness contract for both stages.

Step Validation, Completion Validation and the Debug Repair write gate compare
the candidate with the pre-run snapshot of the TaskExecution.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models import TaskStatus
from app.services.orchestration.execution import execution_flow
from app.services.orchestration.execution.runtime import (
    pre_run_baseline,
    snapshot_workspace_before_run,
)
from app.services.orchestration.phases.execution_local_steps import (
    _debug_ops_have_placeholder_content,
)
from app.services.orchestration.recovery.recovery_patch import (
    post_recovery_step_validation,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.services.workspace.workspace_snapshot_service import WorkspaceSnapshotService
from app.tests import test_p46c01_c2_candidate_diff_check as c2
from app.tests import test_p46c01_c4_attempt_owned_test_repair as c4

attempt, host = c4.attempt, c4.host
c2_env, no_network = c4.c2_env, c4.no_network
no_local_step_execution = c4.no_local_step_execution

TASK_ID, EXECUTION_ID = 7, 11
MODULE = "pkg/mod.py"
PASS = "`pass` placeholders"
TODO = "TODO or placeholder markers"
UNIMPLEMENTED = "not-implemented markers"

# The marker shapes of the three rejected upstream fixes: sqlparse (TODO),
# funcy (TODO, empty class) and click (empty body, abstract-by-convention method,
# ``return NotImplemented``).
BASELINE = """class Null:
    pass


class Base:
    def convert(self, value):
        raise NotImplementedError

    def __eq__(self, other):
        return NotImplemented


def size(items):
    # TODO: support generators
    return len(items)


def last(items):
    return items[0]
"""
FIXED = BASELINE.replace("items[0]", "items[-1]")


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root

    def write(self, content: str, path: str = MODULE) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def snapshot(self) -> None:
        """The production pre-run snapshot, without a database."""

        service = object.__new__(WorkspaceSnapshotService)
        service.get_project_root = lambda _project: self.root
        result = snapshot_workspace_before_run(
            service,
            SimpleNamespace(id=1),
            TASK_ID,
            self.root,
            task_execution_id=EXECUTION_ID,
            preserve_project_root_rules=False,
        )
        evidence = pre_run_baseline(self.root, TASK_ID, EXECUTION_ID)
        assert Path(evidence["snapshot_path"]).resolve() == Path(
            result["snapshot_path"]
        )

    @property
    def evidence(self):
        return pre_run_baseline(self.root, TASK_ID, EXECUTION_ID)

    def step(self, path: str = MODULE, *, execution_id: int | None = EXECUTION_ID):
        return execution_flow.assess_step_execution(
            db=None,
            session_id=1,
            task_id=TASK_ID,
            project_dir=self.root,
            step=_step(path),
            step_result={"status": "completed", "output": "", "files_changed": [path]},
            step_started_at=datetime.now(UTC),
            validation_profile="implementation",
            task_execution_id=execution_id,
        )

    def completion(self, *paths: str, evidence=None):
        paths = paths or (MODULE,)
        return ValidatorService.validate_task_completion(
            project_dir=self.root,
            plan=[_step(path) for path in paths],
            task_prompt="Update the helper in the package",
            execution_profile="full_lifecycle",
            workspace_consistency={},
            completion_evidence={
                "summary_generated": True,
                "execution_results_count": 1,
                "reported_changed_files": list(paths),
                "change_set": {
                    "target_path": str(self.root),
                    "added_files": [],
                    "modified_files": list(paths),
                    "deleted_files": [],
                    **(self.evidence if evidence is None else evidence),
                },
            },
        )

    def both(self):
        """Reasons of the two stages, which must agree."""

        step = self.step().validation_verdict.details.get("placeholder_reasons", [])
        completion = self.completion().details.get("placeholder_reasons", [])
        assert step == completion
        return step


def _step(path: str) -> dict:
    return {
        "step_number": 1,
        "description": f"Fix {path}",
        "commands": [],
        "verification": "python -m pytest -q tests",
        "expected_files": [path],
        "ops": [{"op": "replace_in_file", "path": path, "old": "a", "new": "b"}],
    }


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    # Nothing is executed: the declared verification is reported as passed.
    monkeypatch.setattr(
        execution_flow,
        "execute_verification_command",
        lambda **_kwargs: {"success": True, "returncode": 0, "output": ""},
    )
    ws = Workspace(tmp_path / "project")
    ws.write(BASELINE)
    ws.snapshot()
    return ws


# --- Retained baseline markers -------------------------------------------------


def test_correct_fix_beside_baseline_markers_passes_both_stages(workspace):
    workspace.write(FIXED)

    assessment = workspace.step()

    assert assessment.step_status == "success", assessment.error_message
    assert assessment.validation_verdict.status == "accepted"
    completion = workspace.completion()
    assert completion.status == "accepted", completion.reasons


@pytest.mark.parametrize(
    "debt",
    [
        "def a():\n    # FIXME later\n    return 1\n",
        "def a():\n    pass\n",
        "def a():\n    raise NotImplementedError('a')\n",
        "import sys\nMAIN = sys.modules['__main__']\n",
    ],
)
def test_each_retained_marker_is_accepted_only_with_its_baseline(workspace, debt):
    workspace.write(debt)
    workspace.snapshot()
    workspace.write("import os\n\n\n" + debt + "\n\ndef b():\n    return os.sep\n")

    assert workspace.both() == []
    assert workspace.step(execution_id=None).step_status == "failed"


def test_sequential_steps_keep_the_task_baseline(workspace):
    workspace.write(FIXED)
    assert workspace.step().step_status == "success"
    workspace.write(FIXED + "\n\ndef first(items):\n    return items[0]\n")
    assert workspace.step().step_status == "success"


def test_renamed_function_keeps_its_old_todo(workspace):
    workspace.write(FIXED.replace("def size(", "def length("))
    assert workspace.both() == []


def test_repaired_syntax_error_does_not_inherit_old_stubs(workspace):
    source = "class Null:\n    pass\n\n\ndef last(items:\n    return items[-1]\n"
    workspace.write(source)
    workspace.snapshot()
    fixed = source.replace("(items:", "(items):")
    workspace.write(fixed)
    assert workspace.both() == []
    workspace.write(fixed + "\n\ndef new():\n    pass\n")
    assert len(workspace.both()) == 1


def test_statement_after_a_trailing_comment_does_not_claim_it(workspace):
    source = "def a():\n    x = 1\n    # TODO: tune\n"
    workspace.write(source)
    workspace.snapshot()
    workspace.write(source + "    return x\n")
    assert workspace.both() == []


# --- Introduced incompleteness -------------------------------------------------


@pytest.mark.parametrize(
    ("change", "finding", "scope"),
    [
        (lambda s: s + "\n\ndef new():\n    pass\n", PASS, "new"),
        (lambda s: s + "\n\nclass New(Base):\n    pass\n", PASS, "New"),
        (
            lambda s: s + "\n\ndef new():\n    raise NotImplementedError\n",
            UNIMPLEMENTED,
            "new",
        ),
        (
            lambda s: s + "\n\ndef new():\n    return NotImplemented\n",
            UNIMPLEMENTED,
            "new",
        ),
        (lambda s: s + "\n\ndef new():\n    return 1  # TODO\n", TODO, "new"),
        # One stub is completed and a different one appears; counts stay equal.
        (
            lambda s: s.replace("class Null:\n    pass", "class Null:\n    x = 1")
            + "\n\nclass Other:\n    pass\n",
            PASS,
            "Other",
        ),
        (
            lambda s: s.replace(
                "        raise NotImplementedError\n", "        return value\n"
            )
            + "\n\ndef other():\n        raise NotImplementedError\n",
            UNIMPLEMENTED,
            "other",
        ),
        (
            lambda s: s.replace("    # TODO: support generators\n", "")
            + "\n\ndef other(items):\n    # TODO: support generators\n    return None\n",
            TODO,
            "other",
        ),
        # A different marker text in the same place.
        (lambda s: s.replace("support generators", "everything"), TODO, "size"),
        (
            lambda s: s.replace("    return items[-1]\n", "    pass\n"),
            PASS,
            "last",
        ),
    ],
)
def test_introduced_incompleteness_is_reported_with_its_region(
    workspace, change, finding, scope
):
    workspace.write(change(FIXED))

    (reason,) = workspace.both()

    assert finding in reason
    assert reason.endswith(f"(introduced by this Task in `{scope}`)")
    assessment = workspace.step()
    assert assessment.step_status == "failed"
    assert reason in assessment.error_message
    assert workspace.completion().status in {"repair_required", "rejected"}


@pytest.mark.parametrize(
    ("before", "after", "finding"),
    [
        (
            "def a(x):\n    use(x)\n    pass\n",
            "def a(x):\n    pass\n",
            PASS,
        ),
        (
            "def a(x):\n    if x:\n        return 1\n    raise NotImplementedError\n",
            "def a(x):\n    raise NotImplementedError\n",
            UNIMPLEMENTED,
        ),
    ],
)
def test_implementation_reduced_to_an_old_marker_is_introduced(
    workspace, before, after, finding
):
    """No line is added here, so a line comparison alone finds nothing."""

    workspace.write(before)
    workspace.snapshot()
    workspace.write(after)
    (reason,) = workspace.both()
    assert finding in reason


def test_placeholder_in_a_created_file_is_introduced(workspace):
    workspace.write("def new():\n    pass\n", "pkg/new.py")
    assert workspace.step("pkg/new.py").step_status == "failed"
    assert workspace.completion("pkg/new.py").status == "rejected"


def test_stub_from_an_earlier_step_is_not_laundered_by_a_later_one(workspace):
    stub = FIXED + "\n\ndef new():\n    pass\n"
    workspace.write(stub)
    assert workspace.step().step_status == "failed"

    # A later step changes another region and retains the stub.
    workspace.write(stub.replace("return len(items)", "return len(list(items))"))
    assert workspace.step().step_status == "failed"
    assert workspace.completion().status == "rejected"


def test_syntax_error_is_rejected_even_when_inherited(workspace):
    workspace.write("def broken(:\n")
    workspace.snapshot()
    workspace.write("def broken(:\n# edited\n")
    assert any("syntax errors" in reason for reason in workspace.both())


def test_static_acceptance_does_not_replace_verification(workspace, monkeypatch):
    """A wrong candidate without markers still fails its declared check."""

    workspace.write(BASELINE.replace("items[0]", "items[1]"))
    monkeypatch.setattr(
        execution_flow,
        "execute_verification_command",
        lambda **_kwargs: {"success": False, "returncode": 1, "output": "1 failed"},
    )
    assessment = workspace.step()
    assert assessment.step_status == "failed"
    assert "verification command failed" in assessment.error_message


# --- Legitimate constructs -----------------------------------------------------


@pytest.mark.parametrize(
    "construct",
    [
        "class ParseError(ValueError):\n    pass\n",
        "class Port:\n    @abc.abstractmethod\n    def send(self):\n"
        "        raise NotImplementedError\n",
        "class Port:\n    @abstractmethod\n    def send(self):\n        pass\n",
        "class P:\n    def __lt__(self, other):\n        return NotImplemented\n",
        'def ignore():\n    """Deliberately does nothing."""\n    pass\n',
        "try:\n    import fast\nexcept ImportError:\n    pass\n",
    ],
)
def test_new_complete_language_constructs_are_accepted(workspace, construct):
    workspace.write(FIXED + "\n\n" + construct)
    assert workspace.both() == []


# --- Missing baseline ----------------------------------------------------------


def test_missing_baseline_fails_closed_without_attribution(workspace):
    workspace.write(FIXED)
    missing = {"snapshot_path": str(workspace.root / "absent")}

    step = workspace.step(execution_id=EXECUTION_ID + 1).validation_verdict
    completion = workspace.completion(evidence=missing)

    for verdict in (step, completion):
        assert verdict.status == "rejected"
        reasons = verdict.details["unattributable_placeholder_reasons"]
        assert len(reasons) == 3
        assert not any("introduced by this Task" in reason for reason in reasons)
    attributions = {
        finding.attribution
        for finding in completion.findings
        if "still contains" in finding.message
    }
    assert attributions == {"unknown"}


# --- Debug Repair and recovery -------------------------------------------------


def _write_op(content: str, path: str = MODULE) -> list[dict]:
    return [{"op": "write_file", "path": path, "content": content}]


def test_repair_rewrite_may_repeat_baseline_markers_only(workspace):
    def gate(ops):
        return _debug_ops_have_placeholder_content(
            ops, project_dir=workspace.root, change_set=workspace.evidence
        )

    assert not gate(_write_op(FIXED))
    assert gate(_write_op(FIXED + "\n\ndef new():\n    pass\n"))
    assert gate(_write_op(FIXED + "\n\ndef new():\n    return 'stub'\n"))
    assert gate(_write_op("def new():\n    pass\n", "pkg/new.py"))
    assert gate(_write_op(FIXED, "../outside.py"))
    assert gate(_write_op(FIXED, "/outside.py"))
    assert gate([{"op": "append_file", "path": MODULE, "content": "# TODO\n"}])
    # Without a baseline the whole content is judged, as before.
    assert _debug_ops_have_placeholder_content(_write_op(FIXED))


def test_recovery_patch_uses_the_same_baseline(workspace):
    workspace.write(FIXED)
    assert post_recovery_step_validation(
        MODULE, workspace.root, workspace.evidence
    ) == (
        True,
        "",
    )
    assert not post_recovery_step_validation(MODULE, workspace.root)[0]
    workspace.write(FIXED + "\n\ndef new():\n    pass\n")
    accepted, reason = post_recovery_step_validation(
        MODULE, workspace.root, workspace.evidence
    )
    assert not accepted and "`new`" in reason


def test_baseline_markers_do_not_admit_debug_repair_in_the_worker(attempt, monkeypatch):
    """Production Worker lifecycle with a scripted provider that must stay unused."""

    plan = c2._te412_shaped_plan()
    debt = BASELINE.split("def last(")[0]
    monkeypatch.setattr(c2, "BASE_TALLY", c2.BASE_TALLY + "\n\n" + debt)

    facts = attempt(plan=plan, added=c2.ADDED_TEST)

    assert facts.status is TaskStatus.DONE, (facts.rejections, facts.error)
    assert facts.prompts == []
    assert facts.executions == 1
    assert debt in facts.pytest_runs[0].files[c4.SOURCE]
    assert facts.review["outcome"] == "hold_for_review"
