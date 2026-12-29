"""Shell routing probes only; never start a real service or initialize a DB."""

from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_dev_route_is_retired_before_any_bootstrap(tmp_path):
    repo = tmp_path / "development-checkout"
    repo.mkdir()
    shutil.copyfile(ROOT / "start.sh", repo / "start.sh")
    result = subprocess.run(
        ["bash", str(repo / "start.sh"), "dev", "start"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 78, result.stderr
    assert "retired" in result.stderr
    assert not (repo / "logs").exists()
    assert not (repo / "run").exists()
    assert not (repo / "orchestrator.db").exists()


def test_direct_dev_runtime_entrypoint_is_retired(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts/dev_runtime.py"), "start"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 78
    assert "retired" in result.stderr


@pytest.mark.parametrize(
    "root",
    [
        "/root/.openclaw/workspace/vault/orchestrator-production",
        "/root/.openclaw/workspace/vault/orchestrator-production/nested",
        "/root/.openclaw/workspace/vault/orchestrator-production-runtime",
    ],
)
def test_dev_route_refuses_protected_paths_before_any_action(root):
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; PROJECT_ROOT="$2"; dispatch_startup dev start',
            "routing-test",
            str(ROOT / "start.sh"),
            root,
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 78
    assert "retired" in result.stderr


@pytest.mark.parametrize(
    "args, expected",
    [
        (["--help"], 0),
        (["-h"], 0),
        (["dev"], 78),
        (["dev", "--help"], 78),
        (["dev", "-h"], 78),
    ],
)
def test_help_and_missing_dev_command_have_no_startup_side_effects(
    tmp_path, args, expected
):
    repo = tmp_path / "development-checkout"
    repo.mkdir()
    shutil.copyfile(ROOT / "start.sh", repo / "start.sh")
    (repo / ".env").write_text("exit 99\n")
    before = set(repo.iterdir())
    result = subprocess.run(
        ["bash", str(repo / "start.sh"), *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected, result.stderr
    if args[0] == "dev":
        assert "retired" in result.stderr
    else:
        assert "Usage:" in result.stdout + result.stderr
    assert "Starting Orchestrator Network" not in result.stdout
    assert set(repo.iterdir()) == before


def test_dev_start_is_retired_without_creating_runtime(tmp_path):
    repo = tmp_path / "development-checkout"
    repo.mkdir()
    shutil.copyfile(ROOT / "start.sh", repo / "start.sh")
    result = subprocess.run(
        ["bash", str(repo / "start.sh"), "dev", "start"],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 78
    assert "retired" in result.stderr
    assert not (repo / "venv").exists()
    assert not (repo / "logs").exists()
    assert not (repo / "run").exists()


@pytest.mark.parametrize(
    "args, expected",
    [([], "legacy"), (["start_worker_only", "fixture"], "worker:fixture")],
)
def test_existing_conventional_and_worker_only_dispatch_unchanged(args, expected):
    result = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; shift; main() { printf legacy; }; start_worker_only() { printf "worker:%s" "$1"; }; dispatch_startup "$@"',
            "routing-test",
            str(ROOT / "start.sh"),
            *args,
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == expected


def _worker_only_checkout(tmp_path, *, worker_running=False):
    """A checkout whose Worker is a shell script that records its command line."""
    repo = tmp_path / "checkout"
    for name in ("run", "logs", "venv/bin", "caller-path"):
        (repo / name).mkdir(parents=True)
    # The shell stands in for the interpreter that start.sh compares and runs,
    # and the machine's own Worker must not decide the result.
    shell = Path("/bin/sh").resolve()
    source = (ROOT / "start.sh").read_text(encoding="utf-8")
    start = source.index("worker_only_check_processes() {")
    end = source.index("\n}\n", start) + len("\n}\n")
    status = 0 if worker_running else 1
    source = (
        source[:start]
        + f"worker_only_check_processes() {{ return {status}; }}\n"
        + source[end:]
    ).replace("/usr/bin/python3.12", str(shell))
    (repo / "start.sh").write_text(source, encoding="utf-8")
    interpreter = repo / "venv/bin/python3"
    shutil.copyfile(shell, interpreter)
    celery = repo / "venv/bin/celery"
    celery.write_text(
        f"#!{interpreter}\n"
        'printf "%s\\n" "$PATH" "$0" "$@" >> "$WORKER_CANDIDATE_PIN_PATH.partial"\n'
        'mv "$WORKER_CANDIDATE_PIN_PATH.partial" "$WORKER_CANDIDATE_PIN_PATH.started"\n',
        encoding="utf-8",
    )
    for path in (interpreter, celery):
        path.chmod(0o755)
    for name in ("logs/worker.log", "run/worker.pid", "run/beat.pid"):
        (repo / name).write_text("earlier\n", encoding="utf-8")
    for name in ("env", "setsid", "nohup", "dirname", "pgrep", "pkill", "stat", "cmp"):
        shadow = repo / "caller-path" / name
        shadow.write_text(f"#!/bin/sh\n: > '{repo}/shadow-used'\nexit 93\n")
        shadow.chmod(0o755)
    return repo


def _start_worker_only(repo, *arguments):
    return subprocess.run(
        ["/usr/bin/bash", str(repo / "start.sh"), "start_worker_only", *arguments],
        cwd=repo,
        env={"PATH": str(repo / "caller-path"), "HOME": "/root", "LANG": "C.UTF-8"},
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_worker_only_start_launches_one_worker_and_ignores_the_caller_path(tmp_path):
    repo = _worker_only_checkout(tmp_path)
    result = _start_worker_only(repo, str(repo / "pin.json"))

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("LAUNCH_ATTEMPTED pid=")
    assert result.stdout.count("\n") == 1
    started = repo / "pin.json.started"
    deadline = time.monotonic() + 10
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert started.read_text(encoding="utf-8").splitlines() == [
        f"{repo}/venv/bin:/usr/bin:/bin",
        f"{repo}/venv/bin/celery",
        "-A",
        "app.celery_app",
        "worker",
        "--concurrency=4",
        "--loglevel=info",
    ]
    assert not (repo / "shadow-used").exists()
    # The schedule and the records of an earlier Worker are left alone.
    for name in ("logs/worker.log", "run/worker.pid", "run/beat.pid"):
        assert (repo / name).read_text(encoding="utf-8") == "earlier\n"


@pytest.mark.parametrize(
    "assignment",
    [
        "PATH={0}",
        "export PATH={0}",
        "export\tPATH={0}",
        "WORKER_CANDIDATE_PIN_PATH={0}",
    ],
)
def test_worker_only_start_refuses_an_env_file_that_redirects_it(tmp_path, assignment):
    repo = _worker_only_checkout(tmp_path)
    (repo / ".env").write_text(assignment.format(repo / "caller-path") + "\n")
    result = _start_worker_only(repo, str(repo / "pin.json"))

    assert result.returncode == 78
    assert "worker .env must not set" in result.stderr
    assert "LAUNCH_ATTEMPTED" not in result.stdout
    assert not (repo / "shadow-used").exists()


def test_worker_only_start_refuses_other_arguments_and_a_second_worker(tmp_path):
    repo = _worker_only_checkout(tmp_path, worker_running=True)
    pin = str(repo / "pin.json")

    for arguments in ((), (pin, "beat"), ("pin.json",)):
        assert _start_worker_only(repo, *arguments).returncode == 64
    second = _start_worker_only(repo, pin)
    assert second.returncode == 78
    assert "existing Celery worker" in second.stderr
    assert not (repo / "pin.json.started").exists()
