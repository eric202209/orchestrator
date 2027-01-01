"""P47-PORTABILITY-02: verification environment, attribution and copy boundary.

Production functions with the real Launcher admission on a Unix socket. Where a
test says "runs", the Launcher side is the local double of PRODUCT-23A: real
staging and the production pytest bootstrap, over fixtures written here. Docker
and the protected image are not involved.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
import base64
import re

import pytest

from app.models import Session as SessionModel, TaskExecution, TaskStatus
from app.services.orchestration.diagnostics.debug_feedback import (
    build_debug_feedback_envelope,
)
from app.services.orchestration.execution import execution_flow, sandbox_gateway
from app.services.orchestration.state.persistence import latest_contained_execution
from app.services.orchestration.execution.runtime import workspace_snapshot_key
from app.services.orchestration.execution.sandbox_gateway import (
    SandboxSnapshotRejected,
    build_workspace_snapshot,
    sandbox_pytest_arguments,
    src_layout_pytest_arguments,
)
from app.services.orchestration.phases import planning_verification as pv
from app.services.sandbox_bridge import docker_executor
from app.services.sandbox_bridge.contract import (
    MAX_PYTEST_ARGS,
    PYTEST_PROFILE,
    ExecutionResult,
    decode_tool_invocation,
)
from app.services.tasks.service import TaskService
from app.services.workspace.overwrite_protection_service import (
    OverwriteProtectionService,
)
from app.services.workspace.workspace_paths import AUTO_SNAPSHOT_ROOT
from app.tests import test_p43_product23a_contained_coding as c23
from app.tests import test_p47_portability01_r1_copy_boundary as copies

host, lifecycle, claimed = c23.host, c23.lifecycle, c23.claimed
c2_env, no_network = c23.c2_env, c23.no_network
no_local_step_execution = c23.no_local_step_execution
outside, project_root = copies.outside, copies.project_root

REPO = Path(__file__).resolve().parents[2]
OPTION = "--override-ini=pythonpath=src"
SRC = {
    "src/acme/__init__.py": "VALUE = 1\n",
    "tests/test_acme.py": "from acme import VALUE\n\n\ndef test_v():\n"
    "    assert VALUE == 1\n",
}


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _entries(files: dict[str, str]) -> list[dict]:
    return [
        {"path": name, "content": base64.b64encode(text.encode()).decode()}
        for name, text in sorted(files.items())
    ]


@pytest.fixture
def workspace(tmp_path):
    root = (tmp_path / "src-project").resolve()
    root.mkdir()
    return _write(root, SRC)


# --- C, E, H: src layout ----------------------------------------------------


@pytest.mark.parametrize(
    "extra, args",
    [
        ({}, ["-q"]),
        ({}, ["tests/test_acme.py::test_v", "-q"]),
        ({"pyproject.toml": "[project]\nname = 'acme'\n"}, ["tests"]),
        ({"examples/demo/pyproject.toml": ""}, ["tests"]),
        ({"src/acme/nested.py": "", "src/other.py": ""}, ["tests"]),
    ],
)
def test_src_layout_adds_one_constant_option(extra, args):
    assert src_layout_pytest_arguments(_entries({**SRC, **extra}), args) == [OPTION]


@pytest.mark.parametrize(
    "files, args",
    [
        ({"pkg/__init__.py": "", "tests/test_a.py": ""}, ["tests"]),
        ({**SRC, "src/__init__.py": ""}, ["tests"]),
        ({"src/data.txt": "", "tests/test_a.py": ""}, ["tests"]),
        # Existing behavior wins: the root package is what is imported today.
        ({**SRC, "acme/__init__.py": ""}, ["tests"]),
        ({**SRC, "acme.py": ""}, ["tests"]),
        ({**SRC, "src/json/__init__.py": ""}, ["tests"]),
        ({**SRC, "pytest.ini": "[pytest]\npythonpath = src\n"}, ["tests"]),
        ({**SRC, "pytest.ini": "[pytest]\npythonpath = ./src lib\n"}, ["tests"]),
        ({**SRC, "pyproject.toml": "not toml"}, ["tests"]),
        # ``src`` would be relative to the nested configuration.
        ({**SRC, "tests/pytest.ini": "[pytest]\n"}, ["tests/test_acme.py"]),
        ({**SRC, "tests/pytest.ini": "[pytest]\n"}, ["tests"]),
        (SRC, ["tests"] * MAX_PYTEST_ARGS),
    ],
)
def test_src_layout_option_is_left_out(files, args):
    assert src_layout_pytest_arguments(_entries(files), args) == []


def test_the_projects_own_import_path_is_kept_before_src():
    """Its tests find the package because an installation provides ``src``."""

    files = {
        **SRC,
        "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['lib', 'a b']\n",
    }
    assert src_layout_pytest_arguments(_entries(files), ["tests"]) == [
        "--override-ini=pythonpath=lib 'a b' src"
    ]


@pytest.mark.parametrize("name", ["packaging", "pluggy", "pytest", "pygments"])
def test_src_package_named_like_an_image_package_is_refused(name):
    files = {f"src/{name}/__init__.py": "", "tests/test_a.py": ""}
    with pytest.raises(SandboxSnapshotRejected, match="shadowed_by_sandbox_image"):
        src_layout_pytest_arguments(_entries(files), ["tests"])
    # A flat package precedes the image's on the path, as before.
    flat = {f"{name}/__init__.py": "", "tests/test_a.py": ""}
    assert src_layout_pytest_arguments(_entries(flat), ["tests"]) == []


def test_image_module_list_matches_the_image_definition():
    pins = (REPO / "scripts/sandbox/pytest-image/requirements.txt").read_text()
    names = set(re.findall(r"(?m)^([a-z0-9_-]+)==", pins))
    assert names
    assert names <= sandbox_gateway._SANDBOX_IMAGE_MODULES


def _own_arguments(executor) -> list[list[str]]:
    """Per pytest run its arguments, without the hang limit of that run."""

    runs = [decode_tool_invocation(call.code) for call in executor.calls]
    assert {tool for tool, _ in runs} == {"pytest"}
    return [
        [arg for arg in arguments if "faulthandler_timeout" not in arg]
        for _, arguments in runs
    ]


def test_src_layout_runs_the_same_way_for_step_baseline_and_candidate(
    claimed, host, no_local_step_execution, workspace, tmp_path
):
    """Cases B, C and H, plus the passing control of case A."""

    db, context, flat = claimed
    executor = c23.LocalPytestExecutor(tmp_path / "staging")
    host(executor)
    command = "python -m pytest tests -q"

    step = c23._pytest_step(workspace, context, command)
    assert step["status"] == "completed", step
    with sandbox_gateway.bound_sandbox_execution_context(context):
        code, _out = sandbox_gateway.execute_candidate_command_in_sandbox(
            project_dir=workspace, command=command, timeout_seconds=10
        )
    assert code == 0
    # A Completion-only run reaches the same journal that health reads.
    observed = latest_contained_execution(db)
    assert observed["task_execution_id"] == context.task_execution_id
    assert observed["process_exit_code"] == 0
    assert _own_arguments(executor) == [[OPTION, "tests", "-q"]] * 2

    # F: a candidate defect in the src package is still rejected.
    (workspace / "src/acme/__init__.py").write_text("VALUE = 2\n")
    broken = c23._pytest_step(workspace, context, command)
    assert broken["status"] == "failed"
    assert broken["_verification_evidence"][0]["process_exit_code"] == 1

    # A: a flat project's request is unchanged.
    (flat / "tests" / "test_flat.py").write_text("import pkg\n\n\ndef test(): pass\n")
    assert c23._pytest_step(flat, context, command)["status"] == "completed"
    assert _own_arguments(executor)[-1] == ["tests", "-q"]


def test_src_layout_conftest_import_runs(
    claimed, host, no_local_step_execution, workspace, tmp_path
):
    _db, context, _flat = claimed
    (workspace / "tests/conftest.py").write_text("import acme\n")
    host(c23.LocalPytestExecutor(tmp_path / "staging"))
    step = c23._pytest_step(workspace, context, "python -m pytest -q")
    assert step["status"] == "completed", step


def test_shadowed_src_package_is_refused_before_anything_is_sent(
    claimed, host, no_local_step_execution, workspace
):
    _db, context, _flat = claimed
    seen = []
    host(lambda request, _c: seen.append(request))
    _write(workspace, {"src/packaging/__init__.py": ""})
    result = c23._pytest_step(workspace, context, "python -m pytest tests -q")
    assert result["status"] == "failed"
    assert result["verification_refusal"]["reason"] == (
        "snapshot_shadowed_by_sandbox_image"
    )
    assert result["verification_refusal"]["refusal_class"] == "runtime_admission"
    assert seen == []


# --- I, J: no environment or option from the model ---------------------------


@pytest.mark.parametrize(
    "command",
    [
        "PYTHONPATH=src python -m pytest tests",
        "env PYTHONPATH=src python -m pytest tests",
        "python -m pytest -o pythonpath=/etc tests",
        "python -m pytest --override-ini=pythonpath=src tests",
        "python -m pytest -p evil tests",
        "python -m pytest --rootdir=/ tests",
        "python -m pytest -c /tmp/x.ini tests",
        "python -m pytest ../outside",
        "pip install hypothesis && python -m pytest",
    ],
)
def test_environment_overrides_stay_refused(workspace, command):
    assert sandbox_pytest_arguments(command, workspace) is None


def test_container_environment_and_limits_are_unchanged(tmp_path):
    argv = docker_executor.DockerExecutor(tmp_path)._argv(
        "n", tmp_path / "w", PYTEST_PROFILE
    )
    for flag in (
        "--network=none",
        "--read-only",
        "--user=65534:65534",
        "--memory=512m",
        "--cpus=1",
        "--pids-limit=64",
        "-E",
        "-s",
    ):
        assert flag in argv
    # The Docker environment is the fixed ``env -i`` list; the only
    # PYTHONPATH is the one the fixed bootstrap derives (ARCH-05-R1).
    bootstrap = argv.index(docker_executor.PYTEST_BOOTSTRAP)
    assert not any("PYTHONPATH" in item for item in argv[:bootstrap])
    assert argv[bootstrap + 1 :] == []
    assert sandbox_gateway.C2_SANDBOX_TIMEOUT_CAP_SECONDS == 10


# --- P48-ARCH-05-R1: child interpreters see the same src as pytest ----------

CHILD = (
    "import subprocess, sys\n\n\n"
    "def test_child_imports_package():\n"
    "    out = subprocess.run(\n"
    "        [sys.executable, '-c', 'import acme; print(acme.VALUE)'],\n"
    "        capture_output=True, text=True,\n"
    "    )\n"
    "    assert out.returncode == 0, out.stderr\n"
    "    assert out.stdout.strip() == '1'\n"
)
SHOW_ENV = (
    "import os, subprocess, sys\n"
    "out = subprocess.run([sys.executable, '-c', "
    "'import os; print(os.environ.get(\"PYTHONPATH\"))'], capture_output=True,"
    " text=True)\n"
    "print('CHILD_PYTHONPATH=' + out.stdout.strip())\n"
)


def _bootstrap(tmp_path, files, spec):
    """The production bootstrap with the Launcher's flags, cwd and fixed env."""

    import json
    import subprocess
    import sys

    ws = tmp_path / "ws"
    _write(ws / "src", files)
    (ws / "args.json").write_text(json.dumps(spec))
    home = tmp_path / "home"
    home.mkdir()
    return subprocess.run(
        [sys.executable, "-B", "-E", "-s", "-c", docker_executor.PYTEST_BOOTSTRAP],
        cwd=ws / "src",
        env={"PATH": "/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(home)},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _child_pythonpath(result) -> str:
    return re.search(r"CHILD_PYTHONPATH=(.*)", result.stdout).group(1)


def test_src_layout_child_interpreter_imports_the_package(tmp_path):
    files = {**SRC, "tests/test_child.py": CHILD}
    ran = _bootstrap(tmp_path, files, {"tool": "pytest", "args": [OPTION, "-q"]})
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "2 passed" in ran.stdout


def test_src_layout_genuine_failure_still_fails(tmp_path):
    files = {**SRC, "tests/test_child.py": CHILD.replace("== '1'", "== '2'")}
    ran = _bootstrap(tmp_path, files, {"tool": "pytest", "args": [OPTION, "-q"]})
    assert ran.returncode == 1
    assert "1 failed, 1 passed" in ran.stdout


@pytest.mark.parametrize(
    "files, args, expected",
    [
        # The one derived entry: the workspace src, absolute.
        (SRC, [OPTION, "-s", "tests/show.py"], "{src}/src"),
        # Flat layout: the Gateway sends no option, nothing is set.
        ({"pkg/__init__.py": ""}, ["-s", "tests/show.py"], "None"),
        # The option anywhere but first is not the Gateway's decision.
        (SRC, ["-s", "tests/show.py", OPTION], "None"),
        # Missing src directory.
        ({"tests/__init__.py": ""}, [OPTION, "-s", "tests/show.py"], "None"),
    ],
)
def test_bootstrap_derives_only_the_workspace_src(tmp_path, files, args, expected):
    files = {**files, "tests/show.py": SHOW_ENV}
    ran = _bootstrap(tmp_path, files, {"tool": "pytest", "args": args})
    src = str((tmp_path / "ws" / "src").resolve())
    assert _child_pythonpath(ran) == expected.format(src=src), ran.stderr


def test_bootstrap_ignores_a_src_symlink(tmp_path):
    outside = _write(tmp_path / "outside", {"acme/__init__.py": "VALUE = 9\n"})
    ws = tmp_path / "ws" / "src"
    _write(ws, {"tests/show.py": SHOW_ENV})
    (ws / "src").symlink_to(outside, target_is_directory=True)
    ran = _bootstrap(
        tmp_path, {}, {"tool": "pytest", "args": [OPTION, "-s", "tests/show.py"]}
    )
    assert _child_pythonpath(ran) == "None", ran.stderr


def test_compileall_tool_sets_no_environment(tmp_path):
    files = {**SRC, "ok.py": "x = 1\n"}
    ran = _bootstrap(tmp_path, files, {"tool": "compileall", "args": ["ok.py"]})
    assert ran.returncode == 0, ran.stderr
    assert "PYTHONPATH" not in ran.stdout + ran.stderr


def test_child_import_parity_for_step_baseline_and_candidate(
    claimed, host, no_local_step_execution, workspace, tmp_path
):
    """Step and candidate verification run the same request and both pass."""

    _db, context, _flat = claimed
    _write(workspace, {"tests/test_child.py": CHILD})
    executor = c23.LocalPytestExecutor(tmp_path / "staging")
    host(executor)
    command = "python -m pytest tests -q"
    step = c23._pytest_step(workspace, context, command)
    assert step["status"] == "completed", step
    with sandbox_gateway.bound_sandbox_execution_context(context):
        code, _out = sandbox_gateway.execute_candidate_command_in_sandbox(
            project_dir=workspace, command=command, timeout_seconds=10
        )
    assert code == 0
    first, second = _own_arguments(executor)
    assert first == second


# --- Attribution: Sandbox failure is not a candidate failure -----------------


@pytest.mark.parametrize("status", ["INTERNAL_ERROR", "CANCELLED"])
def test_sandbox_failure_after_submission_is_infrastructure(
    claimed, host, no_local_step_execution, status
):
    _db, context, root = claimed
    host(
        lambda request, _c: ExecutionResult(
            request.request_id, status, None, "1 failed pytest", "", duration=0.1
        )
    )
    result = c23._pytest_step(root, context, "python -m pytest tests -q")
    refusal = result["verification_refusal"]
    assert refusal["refusal_class"] == "infrastructure"
    assert refusal["reason"] == status.lower()
    assert refusal["execution_kind"] == "unknown"
    assert "1 failed" not in result["output"]
    envelope = build_debug_feedback_envelope(
        task_execution_id=1,
        task_id=1,
        step_index=1,
        failure_phase="execution",
        verification_refusal=refusal,
    )
    assert not envelope.eligible_for_debug_repair
    assert status.lower() in sandbox_gateway.SANDBOX_INFRASTRUCTURE_REFUSALS


MISSING_CONFTEST = (
    "ImportError while loading conftest '/ws/src/conftest.py'.\n"
    "conftest.py:3: in <module>\n"
    "    from hypothesis import settings\n"
    "E   ModuleNotFoundError: No module named 'hypothesis'\n"
)
COLLECTING = "___ ERROR collecting {test} ___\n{test}:1: in <module>\n{rest}"


def _assess(root: Path, output: str, *, exit_code=4, kind="host_sandbox"):
    key = workspace_snapshot_key(5, 9)
    baseline = root / AUTO_SNAPSHOT_ROOT / key
    command = "python -m pytest tests -q"
    assessment = execution_flow.assess_step_execution(
        db=None,
        session_id=1,
        task_id=5,
        project_dir=root,
        step={"verification": command, "ops": [{"op": "append_file"}]},
        step_result={
            "status": "failed",
            "output": output,
            "verification_output": output,
            "error": output,
            "_verification_evidence": [
                {"execution_kind": kind, "process_exit_code": exit_code}
            ],
        },
        step_started_at=datetime.now(UTC),
        validation_profile="implementation",
        task_execution_id=9,
    )
    assert baseline.is_dir()
    return assessment


def _baseline(root: Path, files: dict[str, str]) -> None:
    _write(root / AUTO_SNAPSHOT_ROOT / workspace_snapshot_key(5, 9), files)
    _write(root, files)


def test_missing_environment_module_never_reaches_debug_repair(tmp_path):
    _baseline(tmp_path, {"conftest.py": "import os\nfrom hypothesis import settings\n"})
    assessment = _assess(tmp_path, MISSING_CONFTEST)
    assert assessment.step_status == "failed"
    assert assessment.verification_refusal["reason"] == (
        "sandbox_module_unavailable:hypothesis"
    )
    envelope = build_debug_feedback_envelope(
        task_execution_id=9,
        task_id=5,
        step_index=1,
        failure_phase="execution",
        stdout=MISSING_CONFTEST,
        verification_refusal=assessment.verification_refusal,
    )
    assert envelope.failure_class == "verification_refused_unsupported_operation"
    assert not envelope.eligible_for_debug_repair


@pytest.mark.parametrize(
    "baseline, output, kwargs",
    [
        # The candidate added the import, to a new or an existing file.
        ({"a.py": ""}, MISSING_CONFTEST, {}),
        ({"conftest.py": "import os\n"}, MISSING_CONFTEST, {}),
        # A module of the project itself: the candidate may have removed it.
        (
            {
                "conftest.py": "from hypothesis import settings\n",
                "src/hypothesis/a.py": "",
            },
            MISSING_CONFTEST,
            {},
        ),
        # Another error is reported too.
        (
            {"conftest.py": "from hypothesis import settings\n"},
            MISSING_CONFTEST + "E   SyntaxError: invalid syntax\n",
            {},
        ),
        # Tests ran and failed.
        (
            {"conftest.py": "from hypothesis import settings\n"},
            MISSING_CONFTEST,
            {"exit_code": 1},
        ),
        # Not a contained run.
        (
            {"conftest.py": "from hypothesis import settings\n"},
            MISSING_CONFTEST,
            {"kind": "subprocess"},
        ),
        (
            {"conftest.py": "from hypothesis import settings\n"},
            "E   ImportError: cannot import name 'x' from 'acme'\n",
            {},
        ),
    ],
)
def test_candidate_findings_keep_their_debug_repair(tmp_path, baseline, output, kwargs):
    _baseline(tmp_path, baseline)
    assert _assess(tmp_path, output, **kwargs).verification_refusal is None


# --- CORE-22: causal attribution of baseline collection errors ---------------


def _classify(output, planned, *, code=2, root=None):
    return pv.classify_baseline_pytest_result(
        return_code=code,
        output=output,
        pytest_args=("tests",),
        planned=planned,
        baseline_root=root,
    )


DEFERRED = ("deferred_until_mutation", "collection_error_in_planned_source")


@pytest.mark.parametrize(
    "rest, planned",
    [
        ("pkg/m.py:1: in <module>\nE   RuntimeError: x\n", {"pkg/m.py"}),
        (
            "E   ImportError: cannot import name 'new' from 'pkg' "
            "(/ws/src/pkg/__init__.py)\n",
            {"pkg/__init__.py"},
        ),
        (
            "E   ImportError: cannot import name 'new' from 'pkg' "
            "(/ws/src/pkg/__init__.py)\n",
            {"pkg/new.py"},
        ),
        ("E   ModuleNotFoundError: No module named 'pkg.new'\n", {"pkg/new.py"}),
        ("E   ModuleNotFoundError: No module named 'acme'\n", {"src/acme/__init__.py"}),
        (
            'E     File "/ws/src/pkg/__init__.py", line 1\nE   SyntaxError: bad\n',
            {"pkg/__init__.py"},
        ),
    ],
)
def test_collection_error_through_a_planned_file_is_deferred(rest, planned):
    output = COLLECTING.format(test="tests/test_a.py", rest=rest)
    assert _classify(output, planned) == DEFERRED
    # The same error with an unrelated Plan stays correctable before mutation.
    assert _classify(output, {"other/z.py"}) == ("unusable", "collection_error")


def test_unrelated_file_names_do_not_defer():
    output = COLLECTING.format(test="test_six.py", rest="E   AttributeError: x\n")
    assert _classify(output, {"six.py"}) == ("unusable", "collection_error")
    output = COLLECTING.format(
        test="tests/test_a.py", rest="a/six.py:1: in f\nE   E: x\n"
    )
    assert _classify(output, {"six.py"}) == ("unusable", "collection_error")


def test_missing_environment_module_is_named_on_the_baseline(tmp_path):
    _write(tmp_path, {"conftest.py": "from hypothesis import settings\n"})
    unusable = ("unusable", "sandbox_module_unavailable")
    assert _classify(MISSING_CONFTEST, {"a.py"}, code=4, root=tmp_path) == unusable
    # Without the project's own import as evidence nothing is claimed.
    (tmp_path / "conftest.py").write_text("")
    assert _classify(MISSING_CONFTEST, {"a.py"}, code=4, root=tmp_path) == (
        "indeterminate",
        "exit_4_without_missing_target",
    )


# --- M: the two remaining copy sites, and the rebuild endpoint ---------------


@pytest.mark.parametrize("link", ["notes.txt", "data"])
def test_backup_refuses_a_symlink_and_leaves_no_backup(
    db_session, project_root, outside, link
):
    project, _task = copies._records(db_session, project_root)
    source = project_root / "task-1"
    source.mkdir()
    (source / "a.py").write_text("a\n")
    (source / link).symlink_to(outside if link == "data" else outside / "secret.txt")
    result = OverwriteProtectionService(db_session).create_backup_of_existing(
        project.id, "task-1", "b"
    )
    assert result["success"] is False
    assert "workspace_copy_symlink" in result["error"]
    assert not (project_root / "task-1_backup_b").exists()
    assert copies._leaked(project_root) == []


def test_backup_refuses_a_task_folder_that_is_a_link_outside(
    db_session, project_root, outside
):
    project, _task = copies._records(db_session, project_root)
    (project_root / "task-1").symlink_to(outside)
    result = OverwriteProtectionService(db_session).create_backup_of_existing(
        project.id, "task-1", "b"
    )
    assert "workspace_copy_outside_project" in result["error"]
    assert copies._leaked(project_root) == []


def test_ordinary_backup_is_unchanged_and_never_overwrites(db_session, project_root):
    project, _task = copies._records(db_session, project_root)
    source = project_root / "task-1"
    (source / "empty").mkdir(parents=True)
    (source / "run.sh").write_text("x\n")
    (source / "run.sh").chmod(0o755)
    service = OverwriteProtectionService(db_session)
    result = service.create_backup_of_existing(project.id, "task-1", "b")
    backup = project_root / "task-1_backup_b"
    assert (result["success"], result["files_backed_up"]) == (True, 1)
    assert (backup / "run.sh").stat().st_mode & 0o777 == 0o755
    assert (backup / "empty").is_dir()
    again = service.create_backup_of_existing(project.id, "task-1", "b")
    assert again["success"] is False
    assert (backup / "run.sh").read_text() == "x\n"


def test_backup_of_the_project_root_does_not_copy_itself(db_session, project_root):
    project, _task = copies._records(db_session, project_root)
    result = OverwriteProtectionService(db_session).create_backup_of_existing(
        project.id, ".", "b"
    )
    assert result["success"] is True, result
    assert result["files_backed_up"] == 2


def test_rejection_archives_no_outside_content_and_still_completes(
    db_session, project_root, outside
):
    project, task = copies._records(db_session, project_root)
    session = SessionModel(project_id=project.id, name="s")
    db_session.add(session)
    db_session.commit()
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.DONE,
    )
    db_session.add(execution)
    db_session.commit()
    service = TaskService(db_session)
    key = workspace_snapshot_key(task.id, execution.id)
    service.create_workspace_snapshot(
        project, project_root, snapshot_key=key, preserve_project_root_rules=True
    )
    (project_root / "new.txt").write_text("candidate\n")
    (project_root / "run.sh").unlink()
    (project_root / "run.sh").symlink_to(outside / "secret.txt")
    change_set = {
        "task_execution_id": execution.id,
        "added_files": ["new.txt", "gone.txt"],
        "modified_files": ["run.sh"],
        "disposition": "captured",
    }
    service.get_task_execution_change_set = lambda **_kw: dict(change_set)
    service.mark_task_execution_change_set_disposition = lambda **_kw: None

    result = service.reject_task_execution_change_set(
        project, task, task_execution_id=execution.id, snapshot_key=key
    )

    archive = Path(result["archive_path"])
    assert (archive / "new.txt").read_text() == "candidate\n"
    assert result["copied_files"] == 1
    assert not (archive / "run.sh").exists()
    manifest = (archive / "manifest.json").read_text()
    assert '"reason": "workspace_copy_symlink"' in manifest
    assert result["restore_result"]["restored"] is True
    assert (project_root / "run.sh").read_text() == "#!/bin/sh\n"
    assert copies._leaked(project_root) == []


def test_rebuild_endpoint_answers_409_for_an_unsafe_source(
    db_session, authenticated_client, project_root, outside
):
    project, _task, source = copies._promotable(db_session, project_root)
    (source / "notes.txt").symlink_to(outside / "secret.txt")
    response = authenticated_client.post(
        f"/api/v1/projects/{project.id}/baseline/rebuild"
    )
    assert response.status_code == 409
    assert "publication_source_unsafe" in response.json()["detail"]
    assert (project_root / "pkg" / "mod.py").exists()


def test_snapshot_still_refuses_symlinks(workspace):
    (workspace / "link").symlink_to("tests")
    with pytest.raises(SandboxSnapshotRejected, match="symlink"):
        build_workspace_snapshot(workspace)
