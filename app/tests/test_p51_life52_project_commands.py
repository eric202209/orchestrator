"""Commands a project declares can be started by its contained tests."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from app.models import Project, Task
from app.services.orchestration.execution import sandbox_dependencies as deps
from app.services.orchestration.execution import sandbox_gateway as gateway
from app.services.sandbox_bridge.docker_executor import PYTEST_BOOTSTRAP

PYPROJECT = '[project]\nname = "shop"\n[project.scripts]\nshop-tool = "shop.cli:main"\n'
TESTS = """import shutil
import subprocess

import pytest


def test_command_by_name():
    run = subprocess.run(["shop-tool", "a", "b"], capture_output=True, text=True)
    assert (run.returncode, run.stdout) == (3, "shop-tool a b\\n")


def test_nothing_else_is_started():
    with pytest.raises(FileNotFoundError):
        subprocess.run(["other-tool"])
    assert subprocess.run(["echo", "x"], capture_output=True).stdout == b"x\\n"
    assert shutil.which("shop-tool") is None
"""


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def tree(tmp_path):
    return _write(
        tmp_path / "tree",
        {
            "pyproject.toml": PYPROJECT,
            "shop/__init__.py": "",
            "shop/cli.py": "import sys\n\n\ndef main():\n"
            "    print(*sys.argv)\n    return 3\n",
            "tests/test_cli.py": TESTS,
        },
    )


def _commands(tree: Path) -> list[dict]:
    snapshot, _ = gateway.build_workspace_snapshot(tree)
    return deps.project_environment(snapshot, None, gateway.dependency_rules())[0]


def _declared(entries: list[dict]) -> dict:
    listing = [item for item in entries if str(item["path"]).endswith(".json")]
    return json.loads(base64.b64decode(listing[0]["content"]))["commands"]


def _run(tree: Path, tmp_path: Path, entries: list[dict]):
    """The production bootstrap on the staged files, without the container."""

    snapshot, _ = gateway.build_workspace_snapshot(tree)
    staged = tmp_path / "staged"
    for entry in [*snapshot, *entries]:
        path = staged / str(entry["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(str(entry["content"])))
    plugin = ["-p", deps.ENVIRONMENT_PLUGIN] if entries else []
    arguments = [*plugin, "-p", "no:cacheprovider", "tests"]
    (tmp_path / "args.json").write_text(
        json.dumps({"tool": "pytest", "args": arguments})
    )
    return subprocess.run(
        [sys.executable, "-B", "-s", "-c", PYTEST_BOOTSTRAP],
        cwd=staged,
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )


def test_a_declared_command_runs_and_no_other(tree, tmp_path):
    run = _run(tree, tmp_path, _commands(tree))
    assert run.returncode == 0, run.stdout + run.stderr
    assert "2 passed" in run.stdout


def test_without_the_plugin_the_command_is_missing(tree, tmp_path):
    run = _run(tree, tmp_path, [])
    assert run.returncode == 1
    assert "FileNotFoundError" in run.stdout


@pytest.mark.parametrize(
    "name, text",
    [
        ("pyproject.toml", PYPROJECT),
        ("pyproject.toml", '[tool.poetry.scripts]\nshop-tool = "shop.cli:main"\n'),
        (
            "setup.cfg",
            "[options.entry_points]\nconsole_scripts =\n  shop-tool = shop.cli:main\n",
        ),
        (
            "setup.py",
            "from setuptools import setup\nraise SystemExit('never run')\n"
            "setup(entry_points={'console_scripts': ['shop-tool = shop.cli:main']})\n",
        ),
    ],
)
def test_each_way_to_declare_a_command_is_read(tree, name, text):
    (tree / "pyproject.toml").unlink()
    _write(tree, {name: text})
    assert _declared(_commands(tree)) == {"shop-tool": "shop.cli:main"}


def test_a_malformed_declaration_is_not_a_command(tree):
    _write(
        tree,
        {
            "pyproject.toml": "[project.scripts]\n"
            '"a b" = "shop.cli:main"\nbad = "shop.cli:main\'); print(\'x"\n'
            'good = "shop.cli:main"\n'
        },
    )
    assert _declared(_commands(tree)) == {"good": "shop.cli:main"}


def test_a_project_that_starts_no_process_is_sent_unchanged(tree):
    _write(tree, {"tests/test_cli.py": "def test_ok():\n    assert True\n"})
    assert _commands(tree) == []


def test_the_gateway_adds_the_commands_when_they_fit(tree, db_session, monkeypatch):
    owner = Project(name="shop", workspace_path=str(tree))
    db_session.add(owner)
    db_session.flush()
    task = Task(project_id=owner.id, title="Total")
    db_session.add(task)
    db_session.commit()
    context = SimpleNamespace(db=db_session, task_id=task.id)
    snapshot, digest = gateway.build_workspace_snapshot(tree)

    sent, sent_digest, options = gateway._with_project_dependencies(
        context, snapshot, digest, src_layout=False
    )
    assert options == ["-p", deps.ENVIRONMENT_PLUGIN]
    assert len(sent) == len(snapshot) + 2 and sent_digest != digest

    def too_large(_entries):
        raise gateway.RequestRejected("snapshot_too_large")

    monkeypatch.setattr(gateway, "decode_workspace_snapshot", too_large)
    assert gateway._with_project_dependencies(
        context, snapshot, digest, src_layout=False
    ) == (snapshot, digest, [])
