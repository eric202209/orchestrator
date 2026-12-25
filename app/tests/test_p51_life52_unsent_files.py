"""One large or credential-like file no longer makes a project unverifiable."""

from __future__ import annotations

import base64

import pytest

from app.services.orchestration.execution.sandbox_gateway import (
    SandboxSnapshotRejected,
    build_workspace_snapshot,
    unsent_project_files,
)
from app.services.sandbox_bridge.contract import (
    MAX_SNAPSHOT_FILE_BYTES,
    PREVIOUS_CAPACITY,
    MAX_SNAPSHOT_FILES,
)

KIB = 1024


@pytest.fixture
def project(tmp_path):
    def write(files):
        for name, data in {
            "pkg/core.py": b"X = 1\n",
            "tests/test_core.py": b"def test(): pass\n",
            **files,
        }.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return tmp_path.resolve()

    return write


def _sent(root):
    return {entry["path"] for entry in build_workspace_snapshot(root)[0]}


def test_everything_is_sent_when_it_fits(project):
    root = project({"docs/logo.png": b"x" * KIB, "README.md": b"hi"})
    assert _sent(root) == {
        "pkg/core.py",
        "tests/test_core.py",
        "docs/logo.png",
        "README.md",
    }
    assert unsent_project_files(root) == []


def test_credentials_are_neither_sent_nor_a_reason_to_refuse(project):
    secret = b"TOKEN=do-not-send"
    names = [".env", ".env.example", "tests/server.pem", "id_rsa"]
    root = project({name: secret for name in names})
    entries, _digest = build_workspace_snapshot(root)
    assert {entry["path"] for entry in entries} == {"pkg/core.py", "tests/test_core.py"}
    assert all(secret not in base64.b64decode(e["content"]) for e in entries)
    # A template of setting names holds nothing a reviewer must know about.
    assert unsent_project_files(root) == [".env", "id_rsa", "tests/server.pem"]


def test_documentation_images_do_not_displace_code_or_test_data(project):
    image = b"x" * (900 * KIB)
    root = project(
        {
            **{f"docs/img{i}.png": image for i in range(5)},
            "docs/small.md": b"text",
            "tests/data.json": b"y" * (500 * KIB),
            "docs/one-huge.bin": b"x" * (MAX_SNAPSHOT_FILE_BYTES + 1),
            "pyproject.toml": b"[project]\n",
        }
    )
    sent = _sent(root)
    assert {
        "pkg/core.py",
        "tests/test_core.py",
        "tests/data.json",
        "docs/small.md",
        "pyproject.toml",
    } <= sent
    assert set(unsent_project_files(root)) == {
        "docs/one-huge.bin",
        *(f"docs/img{i}.png" for i in range(2, 5)),
    }
    # Room is left for the packages the project has installed.
    total = sum(entry["size"] for entry in build_workspace_snapshot(root)[0])
    assert total <= PREVIOUS_CAPACITY.total_bytes * 3 / 4


def test_many_data_files_leave_every_python_file(project):
    root = project({f"data/{i:05d}.txt": b"x" for i in range(MAX_SNAPSHOT_FILES + 50)})
    sent = _sent(root)
    assert {"pkg/core.py", "tests/test_core.py"} <= sent
    assert len(sent) <= MAX_SNAPSHOT_FILES


def test_a_small_edit_does_not_change_which_files_are_sent(project):
    files = {f"docs/img{i}.png": b"x" * (900 * KIB) for i in range(5)}
    root = project(files)
    before = _sent(root)
    (root / "pkg/core.py").write_bytes(b"X = 1\n" * 2000)
    assert _sent(root) == before


def test_python_over_the_limit_is_still_refused(project):
    big = b"#" * PREVIOUS_CAPACITY.file_bytes
    root = project({f"pkg/m{i}.py": big for i in range(5)})
    with pytest.raises(SandboxSnapshotRejected) as refused:
        build_workspace_snapshot(root)
    assert refused.value.reason == "snapshot_too_large"
