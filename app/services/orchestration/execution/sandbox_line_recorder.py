"""Which of the listed statements a contained pytest run executes.

A file of the contained pytest snapshot, never imported by the Orchestrator.
pytest loads it before the project. It prints one line at the end, and only
when nothing else took over tracing during the run.
"""

import json
import os
import sys
import threading

_ROOT = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(_ROOT, "sandbox_line_recorder.json"), "rb") as _handle:
    _LISTED = json.load(_handle)
_HIT = {os.path.join(_ROOT, path): set() for path in _LISTED["statements"]}
_KNOWN = {}


def _trace(frame, _event, _arg):
    name = frame.f_code.co_filename
    if name not in _KNOWN:
        _KNOWN[name] = _HIT.get(os.path.abspath(name))
    lines = _KNOWN[name]
    if lines is None:
        return None
    lines.add(frame.f_lineno)
    return _trace


sys.settrace(_trace)
threading.settrace(_trace)


def pytest_unconfigure():
    if sys.gettrace() is not _trace:
        return
    sys.settrace(None)
    threading.settrace(None)
    missed = {
        path: [
            number
            for number, (first, last) in enumerate(statements)
            if _HIT[os.path.join(_ROOT, path)].isdisjoint(range(first, last + 1))
        ]
        for path, statements in _LISTED["statements"].items()
    }
    print(
        "\n" + _LISTED["marker"] + json.dumps(missed), file=sys.__stdout__, flush=True
    )
