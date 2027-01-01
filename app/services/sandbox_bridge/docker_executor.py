"""Fixed-profile Docker execution. Requests cannot influence Docker argv."""

from __future__ import annotations

import os
from pathlib import Path
import re
import selectors
import subprocess
import time
import uuid

from .contract import (
    PYTEST_PROFILE,
    SNAPSHOT_TOOLS,
    TYPE_CHECK_PROFILE,
    ExecutionRequest,
    ExecutionResult,
    MAX_OUTPUT_BYTES,
    decode_workspace_snapshot,
)
from .staging import StagedWorkspace

IMAGE = "python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b"
# Local image ID (``sha256:<64 hex>``) of the image built from
# scripts/sandbox/pytest-image/ on the Host. This default is one linux/arm64
# build. IMAGE above is a multi-architecture index, but a local build has its
# own ID, so another Host names its reviewed build in PYTEST_IMAGE_ENV, which
# only the root-owned service unit sets. A missing or different local image
# fails closed; no ``--platform`` is forced.
PYTEST_IMAGE: str | None = (
    "sha256:4fe5ac69330c35161326f6737210c24163ed525a230a24d894b1cb3b1b2fd42b"
)
PYTEST_IMAGE_ENV = "P43_SANDBOX_BRIDGE_PYTEST_IMAGE"
# The official multi-architecture image of Node 26, for the type check only. The
# compiler is not in it: it comes with the project's own packages.
NODE_IMAGE = "node:26-slim@sha256:a74d637856659a6f5bb7e8e815a0c9c0be1901711ae0d0279c1e8a53e8d0c27e"
_PINNED_IMAGE = re.compile(r"^sha256:[0-9a-f]{64}$")
# Fixed in-container bootstrap, run with cwd /ws/src. The request supplies only
# /ws/args.json, read before any workspace code runs. ``compileall`` mirrors
# ``python -m compileall -q`` (exit 1 on any syntax error) without writing
# bytecode, since the snapshot is read-only. P48-ARCH-05-R1: when the Gateway
# sends its constant src-layout option first, child interpreters get the same
# workspace ``src`` as pytest (``PYTHONPATH`` = that one absolute path; the
# outer ``env -i`` sets nothing else, and this process itself runs with -E).
PYTEST_BOOTSTRAP = (
    "import json,os,sys\n"
    "spec=json.load(open('../args.json',encoding='utf-8'))\n"
    "if spec['args'][:1]==['--override-ini=pythonpath=src']"
    " and os.path.isdir('src') and not os.path.islink('src'):\n"
    "    os.environ['PYTHONPATH']=os.path.abspath('src')\n"
    "if spec['tool']=='compileall':\n"
    "    import traceback\n"
    "    failed=0\n"
    "    for path in spec['args']:\n"
    "        try:\n"
    "            compile(open(path,'rb').read(),path,'exec',dont_inherit=True)\n"
    "        except (SyntaxError,ValueError,OSError):\n"
    "            failed=1\n"
    "            traceback.print_exc(limit=0)\n"
    "    sys.exit(failed)\n"
    "import pytest\n"
    "sys.exit(int(pytest.main(['-p','no:cacheprovider',*spec['args']])))\n"
)

# P52-VERIFY-27: what ``tsc --noEmit`` does, through the compiler's interface. The
# command itself would not say which files it checked, and it reports success for a
# configuration that only refers to others. The project is copied to the temporary
# folder, where the packages can be put at their own places beside it.
TYPE_CHECK_BOOTSTRAP = r"""
const fs = require('node:fs'), path = require('node:path'), zlib = require('node:zlib');
const src = '/ws/src', root = '/tmp/project';
const config = JSON.parse(fs.readFileSync('/ws/args.json', 'utf8')).args[0];
const put = (name, data) => {
  const target = path.join(root, name);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, data);
};
for (const entry of fs.readdirSync(src, { recursive: true, withFileTypes: true }))
  if (entry.isFile()) {
    const file = path.join(entry.parentPath, entry.name);
    put(path.relative(src, file), fs.readFileSync(file));
  }
// One line of JSON, then the files one after another. Nothing of it stays in memory.
const unpack = () => {
  const data = zlib.gunzipSync(fs.readFileSync(path.join(src, '.sandbox-deps/types.gz')));
  let start = data.indexOf(10) + 1;
  const { files, ...rest } = JSON.parse(data.subarray(0, start));
  for (const [name, size] of files) put(name, data.subarray(start, (start += size)));
  return rest;
};
const pack = unpack();
for (const [name, target] of Object.entries(pack.links)) {
  fs.mkdirSync(path.dirname(path.join(root, name)), { recursive: true });
  fs.symlinkSync(target, path.join(root, name));
}
process.chdir(root);
const compiler = path.join(root, pack.compiler, 'lib/typescript.js');
const ts = require(compiler);
fs.rmSync(compiler); // the temporary folder counts as memory
const shown = (file) => path.relative(root, file);
const found = new Map(), covered = new Set(), seen = new Set();
const note = (d) => {
  if (d.category !== ts.DiagnosticCategory.Error) return;
  const line = d.file && d.start !== undefined ? d.file.getLineAndCharacterOfPosition(d.start).line + 1 : 0;
  const text = ts.flattenDiagnosticMessageText(d.messageText, ' ').replaceAll(root + '/', '').slice(0, 300);
  const item = JSON.stringify([d.file ? shown(d.file.fileName) : '', line, d.code, text]);
  found.set(item + (d.start ?? ''), item);
};
const check = (file) => {
  if (seen.has(file) || seen.size >= 16) return;
  seen.add(file);
  const host = { ...ts.sys, onUnRecoverableConfigFileDiagnostic: note };
  const parsed = ts.getParsedCommandLineOfConfigFile(file, { noEmit: true }, host);
  if (!parsed) return;
  const references = parsed.projectReferences ?? [];
  if (!parsed.fileNames.length && references.length) {
    for (const item of references) check(ts.resolveProjectReferencePath(item));
    return;
  }
  const program = ts.createProgram({
    rootNames: parsed.fileNames,
    options: parsed.options,
    projectReferences: references,
    configFileParsingDiagnostics: parsed.errors,
  });
  ts.getPreEmitDiagnostics(program).forEach(note);
  for (const item of program.getSourceFiles()) covered.add(shown(item.fileName));
};
check(path.join(root, config));
const own = [...covered].filter((name) => !name.split('/').includes('node_modules'));
const sorted = [...found.values()].sort();
let size = 0;
const kept = sorted.filter((item) => (size += Buffer.byteLength(item) + 1) < 40000);
console.log('type-check-report:' + JSON.stringify({
  version: ts.version,
  files: own.length,
  unchecked: pack.ask.filter((name) => !covered.has(name)),
  found: kept.map((item) => JSON.parse(item)),
  left_out: sorted.length - kept.length,
}));
process.exitCode = sorted.length ? 2 : 0;
"""


def pinned_pytest_image() -> str | None:
    # A set but invalid Host pin is refused; it never falls back to the default.
    image = os.environ.get(PYTEST_IMAGE_ENV, PYTEST_IMAGE)
    return image if isinstance(image, str) and _PINNED_IMAGE.fullmatch(image) else None


class DockerExecutor:
    def __init__(
        self,
        staging_root: str | Path,
        *,
        docker: str = "docker",
        name_prefix: str = "p43-sbx-",
    ):
        self.staging_root, self.docker = Path(staging_root), docker
        self.name_prefix = name_prefix

    def _argv(
        self, name: str, workspace: Path, profile: str | None = None
    ) -> list[str]:
        if profile in SNAPSHOT_TOOLS:
            return self._snapshot_argv(name, workspace, profile)
        return [
            self.docker,
            "run",
            "--pull=never",
            "--rm",
            "--name",
            name,
            "--network=none",
            "--ipc=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--cpus=1",
            "--memory=512m",
            "--memory-swap=512m",
            "--pids-limit=64",
            "--ulimit",
            "nofile=256:256",
            "--ulimit",
            "fsize=16777216:16777216",
            "--mount",
            f"type=bind,src={workspace},dst=/ws",
            "--workdir=/ws/output",
            "--entrypoint",
            "/usr/bin/env",
            IMAGE,
            "-i",
            "HOME=/ws",
            "TMPDIR=/ws/output",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            "LC_CTYPE=C.UTF-8",
            "python3",
            "-I",
            "/ws/input.py",
        ]

    def _snapshot_argv(self, name: str, workspace: Path, profile: str) -> list[str]:
        # Same fixed isolation as the script profile. The bind is read-only
        # and the only writable path is a size-capped noexec tmpfs, so nothing
        # the sandbox writes survives it or reaches the Worker.
        if profile == TYPE_CHECK_PROFILE:
            image, workdir = NODE_IMAGE, "/"
            # Both leave room for the rest of Node and the temporary folder within
            # the memory limit; Node does not know that limit.
            heap = ["--max-old-space-size=340", "--max-semi-space-size=4"]
            command = ["node", *heap, "-e", TYPE_CHECK_BOOTSTRAP]
        else:
            image, workdir = pinned_pytest_image(), "/ws/src"
            command = ["python3", "-B", "-E", "-s", "-c", PYTEST_BOOTSTRAP]
        if image is None:
            raise RuntimeError("pytest_image_unpinned")
        return [
            self.docker,
            "run",
            "--pull=never",
            "--rm",
            "--name",
            name,
            "--network=none",
            "--ipc=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user=65534:65534",
            "--cpus=1",
            "--memory=512m",
            "--memory-swap=512m",
            "--pids-limit=64",
            "--ulimit",
            "nofile=256:256",
            "--ulimit",
            "fsize=16777216:16777216",
            "--mount",
            f"type=bind,src={workspace},dst=/ws,readonly",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=67108864,mode=1777",
            f"--workdir={workdir}",
            "--entrypoint",
            "/usr/bin/env",
            image,
            "-i",
            "HOME=/tmp",
            "TMPDIR=/tmp",
            "PATH=/usr/local/bin:/usr/bin:/bin",
            "LC_CTYPE=C.UTF-8",
            *command,
        ]

    def _docker_control(self, *args: str) -> bool:
        try:
            return (
                subprocess.run(
                    [self.docker, *args],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                    check=False,
                ).returncode
                == 0
            )
        except (OSError, subprocess.TimeoutExpired):
            return False

    def execute(self, request: ExecutionRequest, cancel) -> ExecutionResult:
        started = time.monotonic()
        name = self.name_prefix + uuid.uuid4().hex
        staged = None
        proc = None
        out, err = bytearray(), bytearray()
        truncated = False
        status, code, error = "EXECUTION_FAILED", None, None
        manifest, artifacts = [], []
        cleanup_ok = True
        with_snapshot = request.execution_profile in SNAPSHOT_TOOLS
        if (
            request.execution_profile == PYTEST_PROFILE
            and pinned_pytest_image() is None
        ):
            return ExecutionResult(
                request.request_id,
                "REJECTED",
                None,
                "",
                "",
                error_code="pytest_image_unpinned",
            )
        try:
            snapshot = (
                decode_workspace_snapshot(request.workspace_snapshot)[0]
                if with_snapshot
                else None
            )
            staged = StagedWorkspace(self.staging_root, request.code, snapshot)
            if "," in str(staged.path):
                raise RuntimeError("unsafe_docker_mount_path")
            proc = subprocess.Popen(
                self._argv(name, staged.path, request.execution_profile),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                close_fds=True,
                start_new_session=True,
                env={"PATH": "/usr/bin:/bin"},
            )
            selector = selectors.DefaultSelector()
            for stream, target in ((proc.stdout, out), (proc.stderr, err)):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, target)
            deadline = started + request.timeout_seconds
            timed_out = cancelled = False
            while proc.poll() is None or selector.get_map():
                if cancel.is_set():
                    cancelled = True
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                for key, _ in selector.select(0.05):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    target = key.data
                    if len(target) < MAX_OUTPUT_BYTES:
                        target.extend(chunk[: MAX_OUTPUT_BYTES - len(target)])
                    if len(target) + len(chunk) > MAX_OUTPUT_BYTES:
                        truncated = True
            if timed_out or cancelled:
                self._docker_control("stop", "--time", "2", name)
                try:
                    proc.wait(timeout=2.5)
                except subprocess.TimeoutExpired:
                    self._docker_control("kill", name)
                    proc.kill()
                    proc.wait(timeout=2)
                status = "TIMEOUT" if timed_out else "CANCELLED"
            else:
                code = proc.wait()
                status = (
                    "SUCCESS"
                    if code == 0
                    else ("UNAVAILABLE" if code == 125 else "EXECUTION_FAILED")
                )
                if code == 125:
                    error = "docker_runtime_unavailable"
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            if status == "SUCCESS" and not with_snapshot:
                # v3 returns no artifacts: sandbox files never propagate.
                manifest, artifacts = staged.collect()
        except FileNotFoundError:
            status, error = "UNAVAILABLE", "docker_unavailable"
        except Exception as exc:
            status, error = "INTERNAL_ERROR", type(exc).__name__
        finally:
            if proc is not None and proc.poll() is None:
                try:
                    self._docker_control("stop", "--time", "1", name)
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    cleanup_ok = False
            if proc is not None and not self._docker_control("rm", "-f", name):
                # A failed rm is safe only when inspect explicitly confirms absence.
                try:
                    inspected = subprocess.run(
                        [self.docker, "inspect", name],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=3,
                        text=True,
                        check=False,
                    )
                    inspect_error = (inspected.stderr + inspected.stdout).lower()
                    absent = inspected.returncode != 0 and (
                        "no such object" in inspect_error
                        or "no such container" in inspect_error
                    )
                    cleanup_ok = absent
                except Exception:
                    cleanup_ok = False
            if staged is not None:
                try:
                    staged.cleanup()
                except OSError:
                    cleanup_ok = False
        if not cleanup_ok:
            status, error, manifest, artifacts = (
                "INTERNAL_ERROR",
                "cleanup_failed",
                [],
                [],
            )
        return ExecutionResult(
            request.request_id,
            status,
            code,
            out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"),
            truncated,
            error,
            time.monotonic() - started,
            manifest,
            artifacts,
        )
