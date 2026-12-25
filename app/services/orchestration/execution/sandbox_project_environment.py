"""The project's installed environment inside the contained pytest run.

A file of the contained pytest snapshot, never imported by the Orchestrator.
pytest loads it first.  It does two things an installation would have done:

- Pure Python packages arrive as one compressed archive; it unpacks them into
  the Sandbox's own temporary folder and puts them on the import path.
- Installing a package creates one small script per declared command, which
  imports a function and calls it.  No staged file is executable, so
  ``subprocess.run(["tool", ...])`` cannot find such a script.  The same
  function is started with the Sandbox's own interpreter instead.

It starts nothing else, and only inside the Sandbox.
"""

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

_ROOT = os.path.dirname(os.path.abspath(__file__))
_SENT = os.path.join(_ROOT, ".sandbox-deps")
_UNPACKED = os.path.join(tempfile.gettempdir(), "sandbox-packages")
with open(os.path.join(_SENT, "environment.json"), "rb") as _handle:
    _DECLARED = json.load(_handle)
_COMMANDS = _DECLARED["commands"]
_PATHS = [os.path.normpath(os.path.join(_ROOT, path)) for path in _DECLARED["paths"]]

if _DECLARED["archives"]:
    _parts = []
    for _name in _DECLARED["archives"]:
        with open(os.path.join(_SENT, _name), "rb") as _handle:
            _parts.append(_handle.read())
    with zipfile.ZipFile(io.BytesIO(b"".join(_parts))) as _archive:
        _archive.extractall(_UNPACKED)
    del _parts, _archive
    # Beside the packages that were sent as files, after the project's own.
    _after = sys.path.index(_SENT) + 1 if _SENT in sys.path else len(sys.path)
    sys.path.insert(_after, _UNPACKED)
    if _PATHS:
        _PATHS.append(_UNPACKED)

if _PATHS:
    # Started interpreters find the project and its dependencies as if installed.
    os.environ["PYTHONPATH"] = os.pathsep.join(
        dict.fromkeys([*_PATHS, *filter(None, [os.environ.get("PYTHONPATH")])])
    )


def _script(name):
    module, _, function = _COMMANDS[name].partition(":")
    return (
        "import sys; from importlib import import_module; from operator import "
        f"attrgetter; sys.path[:1] = []; sys.path.extend({_PATHS!r}); "
        f"sys.argv[0] = {name!r}; "
        f"sys.exit(attrgetter({function!r})(import_module({module!r}))())"
    )


def _is_missing_command(name, env):
    directory, base = os.path.split(name)
    if base not in _COMMANDS:
        return False
    if directory:
        # The place an installer would have put it.
        return directory == os.path.dirname(sys.executable) and not os.path.exists(name)
    return shutil.which(name, path=(env or os.environ).get("PATH")) is None


def _resolved(args, shell, env):
    if shell:
        text = args if isinstance(args, str) else None
        if text is None:
            return args
        functions = [
            f'{name}() {{ \'{sys.executable}\' -c "{_script(name)}" "$@"; }}\n'
            for name in _COMMANDS
            if re.fullmatch(r"[A-Za-z_]\w*", name)
            and re.search(rf"(?<![\w./-]){name}(?![\w./-])", text)
            and _is_missing_command(name, env)
        ]
        return "".join(functions) + text
    words = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
    if not words or isinstance(words[0], bytes):
        return args
    name = os.fspath(words[0])
    if not isinstance(name, str) or not _is_missing_command(name, env):
        return args
    return [sys.executable, "-c", _script(os.path.basename(name)), *words[1:]]


class _Popen(subprocess.Popen):
    def __init__(self, args, bufsize=-1, executable=None, *rest, **options):
        started = args
        if executable is None and not rest:
            started = _resolved(args, options.get("shell"), options.get("env"))
        super().__init__(started, bufsize, executable, *rest, **options)
        self.args = args


_Popen.__name__ = _Popen.__qualname__ = "Popen"
if _COMMANDS:
    subprocess.Popen = _Popen
