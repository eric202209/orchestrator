"""Every test's outcome of a contained pytest run, as one compact line.

A file of the contained pytest snapshot, never imported by the Orchestrator.
What pytest prints for a person can exceed the Sandbox output limit; this line
holds only what a comparison of two runs needs, and goes to stderr, which has a
limit of its own. It is written last, and only by a run that was not stopped,
so a run without it has no usable result. The project's code runs beside it and
could influence it, as it could influence what pytest prints.
"""

import base64
import json
import os
import re
import zlib

_STDERR = os.dup(2)  # before pytest captures it
# Below the Sandbox's 64 KiB per stream, with room for messages of the project.
_LIMIT = 60_000
_MISSING = re.compile(r"ModuleNotFoundError: No module named '([\w.]+)'")
_COLLECT_ERROR = re.compile(r"(?m)^E +([A-Za-z_][\w.]*(?:Error|Exception)\b.*)$")
_finished = []


def _failure(report):
    """The exception type, and the module it did not find when that is all."""

    shown = getattr(report, "longrepr", None)
    if type(shown).__name__ == "FixtureLookupErrorRepr":
        return [f"fixture {str(shown.argname)[:80]!r} not found", ""]
    message = getattr(getattr(shown, "reprcrash", None), "message", "") or ""
    if type(shown).__name__ == "CollectErrorRepr":
        # A file that could not be imported has only its text.
        found = _COLLECT_ERROR.findall(str(shown.longrepr))
        message = found[-1] if found else ""
    message = message.partition("\n")[0]
    kind = re.match(r"[A-Za-z_][\w.]*", message)
    missing = _MISSING.fullmatch(message)
    return [kind.group(0) if kind else "", missing.group(1) if missing else ""]


def pytest_sessionfinish(session):
    if not (session.shouldstop or session.shouldfail):
        _finished.append(session)


def pytest_unconfigure(config):
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if not _finished or reporter is None:
        return
    outcomes = {
        name: [
            [report.nodeid, *(_failure(report) if name in ("failed", "error") else ())]
            for report in reporter.stats.get(name, [])
        ]
        for name in ("passed", "failed", "error", "skipped", "xfailed", "xpassed")
    }
    text = base64.b64encode(zlib.compress(json.dumps(outcomes).encode(), 9)).decode()
    if len(text) > _LIMIT:
        text = "too-large"
    os.write(_STDERR, f"\ntest-outcomes:{text}\n".encode())
