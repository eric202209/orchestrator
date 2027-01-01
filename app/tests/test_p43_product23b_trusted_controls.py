"""P43-PRODUCT-23B: snapshot metadata and the Host pytest-image preflight (offline).

Docker is stubbed; the snapshot rules and the installer functions are the real ones.
"""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess

import pytest

from app.services.orchestration.execution.sandbox_gateway import (
    SandboxSnapshotRejected,
    build_workspace_snapshot,
)
from app.tests import test_p43_product23a_contained_coding as c23a

host, c2_env, no_network = c23a.host, c23a.c2_env, c23a.no_network
no_local_step_execution, lifecycle = c23a.no_local_step_execution, c23a.lifecycle

REPO = c23a.REPO
HOST_SCRIPT = REPO / "scripts" / "maintenance" / "p43_sandbox_bridge_host.sh"


# --- Snapshot metadata ------------------------------------------------------


def _workspace(root: Path) -> Path:
    for rel, text in {
        "pkg/__init__.py": "",
        "pkg/runtime.json": "{}",
        "pkg/.agent/notes.txt": "project-owned",
        "runtime.json": '{"runtime_schema_version": 1}',
        ".agent/auto-snapshots/pre-run/pkg/__init__.py": "",
        "tests/test_pkg.py": "def test_ok():\n    assert True\n",
    }.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def test_snapshot_skips_root_control_state_and_task_sandbox_metadata_only(tmp_path):
    root = _workspace(tmp_path / "ws")
    plain = [e["path"] for e in build_workspace_snapshot(root)[0]]
    sandbox = [
        e["path"] for e in build_workspace_snapshot(root, task_sandbox_root=True)[0]
    ]
    # The root .agent is never sent; nested project files of the same names are.
    assert plain == [
        "pkg/.agent/notes.txt",
        "pkg/__init__.py",
        "pkg/runtime.json",
        "runtime.json",
        "tests/test_pkg.py",
    ]
    assert sandbox == [path for path in plain if path != "runtime.json"]


def test_snapshot_metadata_skips_keep_fail_closed_checks(tmp_path):
    root = _workspace(tmp_path / "ws")
    shutil.rmtree(root / ".agent")
    (root / ".agent").symlink_to(root / "pkg")
    with pytest.raises(SandboxSnapshotRejected, match="symlink"):
        build_workspace_snapshot(root)
    (root / ".agent").unlink()
    (root / "runtime.json").unlink()
    (tmp_path / "outside.json").write_text("{}")
    (root / "runtime.json").symlink_to(tmp_path / "outside.json")
    with pytest.raises(SandboxSnapshotRejected, match="symlink"):
        build_workspace_snapshot(root, task_sandbox_root=True)


# --- Host pytest-image preflight (Docker stubbed) ---------------------------


def _shell_function(script: Path, name: str) -> str:
    text = script.read_text(encoding="utf-8")
    match = re.search(rf"(?ms)^{name}\(\) \{{[^\n]*\n.*?^\}}\n", text)
    assert match is not None, name
    return match.group(0)


def _run_bash(body: str) -> str:
    command = (
        "set -euo pipefail\nFAILURES=0\n"
        "ok() { printf 'PASS %s\\n' \"$*\"; }\n"
        "bad() { printf 'FAIL %s\\n' \"$*\"; FAILURES=$((FAILURES + 1)); }\n"
        "info() { printf 'INFO %s\\n' \"$*\"; }\n"
        + body
        + '\necho "failures=$FAILURES"\n'
    )
    out = subprocess.run(["bash", "-c", command], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return out.stdout


PINNED = "sha256:" + "c" * 64


@pytest.mark.parametrize(
    ("pin", "inspect", "expected"),
    [
        (
            "",
            "",
            ["INFO pytest image unpinned", "C2_PYTEST_IMAGE=UNPINNED", "failures=0"],
        ),
        (
            "pytest:latest",
            "",
            ["FAIL pytest image pin is not an immutable", "failures=1"],
        ),
        (PINNED, "absent", ["FAIL pinned pytest image absent locally", "failures=1"]),
        (PINNED, "amd64", ["FAIL pinned pytest image identity mismatch", "failures=1"]),
        (
            PINNED,
            "rebased",
            ["FAIL pinned pytest image is not built FROM", "failures=1"],
        ),
        (PINNED, "ok", [f"C2_PYTEST_IMAGE={PINNED}", "failures=0"]),
    ],
)
def test_pytest_image_preflight_distinguishes_stages(
    pin, inspect, expected, host_arch="aarch64"
):
    docker = (
        "docker() {\n"
        f"  [[ $1 == info ]] && {{ echo {host_arch}; return; }}\n"
        '  local target="${@: -1}" fmt="$4"\n'
        f"  case {inspect or 'none'} in absent) [[ $target == $IMAGE ]] || return 1;; esac\n"
        "  if [[ $fmt == *RootFS* ]]; then\n"
        '    if [[ $target == $IMAGE ]]; then echo "l1 l2 "; '
        f"elif [[ {inspect or 'none'} == rebased ]]; then echo 'l9 l2 l3 '; "
        "else echo 'l1 l2 l3 '; fi\n"
        "  else\n"
        f"    arch=arm64; [[ {inspect or 'none'} == amd64 ]] && arch=amd64\n"
        '    echo "$target linux/$arch"\n'
        "  fi\n"
        "}\n"
    )
    body = (
        f"IMAGE=base@sha256:{'a' * 64}\nPYTEST_IMAGE={pin!r}\n"
        + docker
        + _shell_function(HOST_SCRIPT, "pytest_image_check")
        + "pytest_image_check\n"
    )
    out = _run_bash(body)
    for text in expected:
        assert text in out, out


def test_pytest_image_preflight_follows_the_host_architecture():
    # P48-ARCH-02: an x86_64 Host accepts its own amd64 pin, and refuses arm64.
    test_pytest_image_preflight_distinguishes_stages(
        PINNED,
        "amd64",
        [f"C2_PYTEST_IMAGE={PINNED}", "failures=0"],
        host_arch="x86_64",
    )
    test_pytest_image_preflight_distinguishes_stages(
        PINNED,
        "ok",
        ["FAIL pinned pytest image identity mismatch", "failures=1"],
        host_arch="x86_64",
    )


def test_pytest_image_pin_is_read_from_black_wrapped_source(tmp_path):
    text = HOST_SCRIPT.read_text(encoding="utf-8")
    block = re.search(r"(?ms)^PYTEST_IMAGE=\$\(.*?^\)$", text)
    assert block is not None
    source = tmp_path / "docker_executor.py"
    for literal, expected in (
        ("PYTEST_IMAGE: str | None = None\n", ""),
        (f'PYTEST_IMAGE: str | None = (\n    "{PINNED}"\n)\n', PINNED),
        (f'PYTEST_IMAGE: str | None = "{PINNED}"\n', PINNED),
    ):
        source.write_text('IMAGE = "x"\n' + literal)
        out = subprocess.run(
            [
                "bash",
                "-c",
                f"SRC={tmp_path}\n{block.group(0)}\nprintf '%s' \"$PYTEST_IMAGE\"",
            ],
            capture_output=True,
            text=True,
        )
        assert out.returncode == 0, out.stderr
        assert out.stdout == expected
    # The current source is the image-build preparation stage.
    real = subprocess.run(
        [
            "bash",
            "-c",
            f"SRC={REPO}/app/services/sandbox_bridge\n{block.group(0)}\n"
            "printf '%s' \"$PYTEST_IMAGE\"",
        ],
        capture_output=True,
        text=True,
    )
    from app.services.sandbox_bridge import docker_executor

    assert real.stdout == (docker_executor.PYTEST_IMAGE or "")


def test_installer_keeps_the_host_pytest_pin_until_another_is_given(tmp_path):
    from app.services.sandbox_bridge import docker_executor

    # `install` is stubbed because -o root needs root; paths are temporary.
    unit = tmp_path / "bridge.service"
    pin = tmp_path / "bridge.service.d" / "pytest-image.conf"
    source, first, second = ("sha256:" + c * 64 for c in "abd")
    functions = "".join(
        _shell_function(HOST_SCRIPT, name)
        for name in (
            "select_pytest_image",
            "install_pytest_image",
            "write_drop_in",
            "remove_drop_in",
        )
    )

    def install(choice=""):
        return _run_bash(
            f"set -euo pipefail\nSOURCE_PYTEST_IMAGE={source}\n{functions}"
            'install() { mkdir -p "${@: -1}"; }\n'
            f"P43_SANDBOX_PYTEST_IMAGE={choice}\nselect_pytest_image {unit}\n"
            f'install_pytest_image {unit}\necho "$PYTEST_IMAGE"\n'
        ).splitlines()[0]

    assert install() == source and not pin.exists()
    assert install(first) == first
    assert pin.read_text() == (
        f"[Service]\nEnvironment={docker_executor.PYTEST_IMAGE_ENV}={first}\n"
    )
    assert install() == first
    assert install(second) == second and second in pin.read_text()
    assert install(source) == source and not pin.parent.exists()
