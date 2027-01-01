"""P52-VERIFY-27: the contained TypeScript type check.

Real API, Worker, Completion and acceptance. The Launcher is a stand-in without a
container: either scripted, or (where Node and TypeScript are installed) running
the Launcher's own program. Containment itself is checked on the Host.
"""

import base64
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.config import settings
from app.models import TaskStatus
from app.services.orchestration.execution import type_check as tc
from app.services.orchestration.review_policy.change_sets import known_failure_refusal
from app.services.sandbox_bridge import contract, docker_executor, transport
from app.services.sandbox_bridge.contract import ExecutionResult
from app.tests import test_p46d04_canonical_lifecycle_reliability as plan_world
from app.tests.test_p47_portability01_snapshot_capacity import _Launcher
from app.tests.test_p52_exec06_iterative_executor import (  # noqa: F401
    DONE,
    TESTS,
    call,
    db_session_factory,
    edit,
    lab,
    world,
)
from app.tests.test_p52_exec17_iterative_capabilities import (
    accept,
    latest,
    send_back,
)
from app.tests.test_p52_product25_practical_projects import (
    _describe,
    _error,
    _original,
)
from app.tests.test_p52_product26_development_continuity import _step

TYPESCRIPT = Path(__file__).parents[2] / "frontend/node_modules/typescript"
NODE = shutil.which("node")
GOOD = "export const size: number = 1;\n"
BAD = 'export const size: number = "1";\n'
CONFIG = '{"compilerOptions": {"strict": true, "types": []}, "include": ["."]}\n'


def write(folder, files):
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)


def install(root, version="5.9.3", folder="web"):
    write(
        root / folder / "node_modules/typescript",
        {
            "package.json": json.dumps({"version": version}),
            "lib/typescript.js": "// compiler\n",
            "lib/lib.d.ts": "",
        },
    )


def report(found=(), *, files=1, unchecked=(), left_out=0):
    line = json.dumps(
        {
            "version": "5.9.3",
            "files": files,
            "unchecked": list(unchecked),
            "found": list(found),
            "left_out": left_out,
        }
    )
    return (2 if found else 0), f"type-check-report:{line}\n"


def scripted(sources):
    """Every line with a quoted number is an error, as in ``BAD``."""

    return report(
        [
            [path, number, 2322, "Type 'string' is not assignable to type 'number'."]
            for path, text in sources.items()
            if path.endswith(".ts")
            for number, line in enumerate(text.splitlines(), 1)
            if re.search(r'number = "', line)
        ]
    )


@pytest.fixture
def types(lab):  # noqa: F811
    """A package with a TypeScript part beside its Python."""

    def start(**files):
        for name, text in {"web/tsconfig.json": CONFIG, "web/a.ts": GOOD}.items():
            _original(lab.workspace, name, files.pop(name, text))
        for name, text in files.items():
            _original(lab.workspace, name, text)
        install(lab.workspace)

    lab.start, lab.runs, lab.answer = start, [], scripted
    python = lab.launcher.execute

    def execute(request):
        tool, args = contract.decode_tool_invocation(
            request.code, request.execution_profile
        )
        if tool != "tsc":
            return python(request)
        sent = {
            entry["path"]: base64.b64decode(entry["content"])
            for entry in request.workspace_snapshot
        }
        lab.runs.append((args, sent))
        answer = lab.answer(
            {k: v.decode() for k, v in sent.items() if not k.endswith(".gz")}
        )
        if isinstance(answer, ExecutionResult):
            return ExecutionResult(
                request.request_id,
                answer.execution_status,
                answer.exit_code,
                answer.stdout,
                answer.stderr,
                error_code=answer.error_code,
            )
        code, output = answer
        status = "SUCCESS" if code == 0 else "EXECUTION_FAILED"
        return ExecutionResult(request.request_id, status, code, output, "")

    lab.launcher.execute = execute
    lab.launcher.profiles = lambda: contract.PROFILES
    return lab


def behavior(state):
    return state["review"]["task_behavior_verification"]


def change(old, new, path="web/a.ts"):
    return call("edit_file", path=path, old=old, new=new)


# ------------------------------------------------------------ review and acceptance


def test_a_passing_type_check_is_recorded_and_still_needs_a_person(types):
    types.start()
    state = types.work(change("1", "2"), DONE)

    assert state["task"] is TaskStatus.DONE, _error(types)
    seen = behavior(state)
    assert seen["type_check"]["status"] == "passed"
    assert seen["type_check"]["version"] == "5.9.3"
    assert seen["type_check"]["checked_files"] == ["web/a.ts"]
    assert "files_without_check" not in seen
    # Types say nothing about behavior.
    assert state["review"]["held_for_review"] is True
    assert state["review"]["verification_insufficient"] is True
    assert seen["task_specific"] is False
    assert [args for args, _ in types.runs] == [["web/tsconfig.json"]] * 2
    assert plan_world._accept(types).status_code == 200


@pytest.mark.parametrize("bad", [False, True])
def test_a_plan_gets_the_same_check_and_is_never_published_by_it(
    types, monkeypatch, bad
):
    """The Python acceptance test passes, and policy would publish everything."""

    types.start()
    with types.factory() as db:
        db.get(plan_world.Task, types.task_id).coding_workflow = "plan"
        db.commit()
    monkeypatch.setattr(settings, "WORKSPACE_REVIEW_POLICY", "auto_publish_all")
    monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)
    monkeypatch.setattr(
        "app.services.orchestration.phases.completion_flow._run_evaluator",
        lambda **_: {"verdict": "PASS", "candidate_evidence_status": "complete"},
    )
    _describe(
        types,
        "Correct the value",
        "`value` in calculator.py should return 2, also on the page.\n\n"
        "Independent acceptance contract (required):\n"
        "- `python -m pytest -q test_calculator.py`\n",
    )
    page = {"op": "write_file", "path": "web/new.ts", "content": BAD if bad else GOOD}
    types.provider = plan_world._DeterministicProviderAdapter(
        [_step([*plan_world._calculator_plan()[0]["ops"], page])]
    )
    monkeypatch.setattr(
        plan_world.worker, "create_agent_runtime", lambda *_a, **_k: types.provider
    )
    types.run()

    state = types.state()
    assert state["task"] is TaskStatus.DONE, _error(types)
    seen = behavior(state)
    assert seen["status"] == "explicit_acceptance_passed"
    assert seen["type_check"]["status"] == ("new_errors" if bad else "passed")
    assert state["review"]["held_for_review"] is True
    assert "return 1" in (types.workspace / "calculator.py").read_text()
    answer = plan_world._accept(types)
    assert answer.status_code == (409 if bad else 200)
    assert not bad or "web/new.ts:1 (TS2322)" in answer.text


def test_passing_python_tests_do_not_hide_a_new_type_error(types):
    types.start()
    state = types.work(edit(), change("1", '"1"'), TESTS, DONE)

    assert state["task"] is TaskStatus.DONE, _error(types)
    record = behavior(state)["type_check"]
    assert (record["status"], record["new_count"]) == ("new_errors", 1)
    refused = plan_world._accept(types)
    assert refused.status_code == 409 and "type error(s)" in refused.text
    assert (types.workspace / "web/a.ts").read_text() == GOOD


def test_an_older_error_is_named_and_does_not_block(types):
    types.start(**{"web/old.ts": BAD})
    state = types.work(
        change("export", "// moved\nexport", "web/old.ts"), change("1", "2"), DONE
    )
    record = behavior(state)["type_check"]
    assert record["status"] == "older_errors_only"
    assert [(e["path"], e["line"]) for e in record["older_errors"]] == [
        ("web/old.ts", 2)
    ]
    assert plan_world._accept(types).status_code == 200


def test_request_changes_shows_the_errors_and_settles_them(types, monkeypatch):
    types.start()
    types.work(change("1", '"1"'), DONE)
    _source, after = send_back(types, monkeypatch, change('"1"', "3"), DONE)

    first = types.model.requests[0]["messages"][1]["content"]
    assert "web/a.ts(1): TS2322: Type 'string' is not assignable" in first
    seen = after.review["task_behavior_verification"]["type_check"]
    assert (seen["status"], "earlier_not_known" in seen) == ("passed", False)
    assert accept(types, after.id).status_code == 200


def test_an_earlier_error_stays_open_when_it_cannot_be_checked_again(
    types, monkeypatch
):
    types.start()
    types.work(change("1", '"1"'), DONE)
    types.answer = lambda _sources: (134, "FATAL ERROR: JavaScript heap out of memory")
    runs = len(types.runs)
    # The file is as in the project again, so this change no longer names it.
    back = [change('"1"', "1"), edit(), TESTS, DONE]
    _source, after = send_back(types, monkeypatch, *back)

    assert after.change["modified"] == ["shapes/area.py"]
    seen = after.review["task_behavior_verification"]["type_check"]
    assert seen["status"] == "not_established"
    assert seen["incomplete"]["causes"] == ["out_of_memory"]
    assert [error["path"] for error in seen["earlier_not_known"]] == ["web/a.ts"]
    assert after.review["held_for_review"] is True
    assert len(types.runs) == runs + 1  # not waited for again


# -------------------------------------------------------------- without a result


def refused(code):
    return ExecutionResult("x", "REJECTED", None, "", "", error_code=code)


@pytest.mark.parametrize(
    "answer, cause",
    [
        (refused("unauthorized_peer"), "sandbox_refused"),
        (ExecutionResult("x", "UNAVAILABLE", 125, "", ""), "sandbox_unavailable"),
        (ExecutionResult("x", "TIMEOUT", None, "", ""), "time_limit"),
        ((137, ""), "out_of_memory"),
        ((1, "TypeError: no\n"), "no_report"),
        ((0, report([["a", 1, 2, "x"]])[1]), "no_report"),
        (report(files=0), "configuration_checks_no_file"),
        (report([["web/a.ts", 1, 6305, "not built"]]), "project_references_not_built"),
    ],
)
def test_a_run_without_a_result_is_never_a_pass(types, answer, cause):
    types.start()
    types.answer = lambda _sources: answer
    state = types.work(edit(), change("1", "2"), TESTS, DONE)

    assert state["task"] is TaskStatus.DONE, _error(types)
    seen = behavior(state)
    assert seen["type_check"]["status"] == "not_established"
    assert seen["type_check"]["incomplete"]["causes"] == [cause]
    assert seen["files_without_check"] == ["web/a.ts"]
    assert state["review"]["held_for_review"] is True
    # Nothing is known against the change; the reviewer decides.
    assert plan_world._accept(types).status_code == 200


@pytest.mark.parametrize(
    "version, cause",
    [(None, "compiler_not_installed"), ("7.1.2", "compiler_unsupported")],
)
def test_the_compiler_must_be_installed_and_supported(types, version, cause):
    types.start()
    shutil.rmtree(types.workspace / "web/node_modules")
    if version:
        install(types.workspace, version)
    state = types.work(change("1", "2"), DONE)
    assert behavior(state)["type_check"]["incomplete"]["causes"] == [cause]
    assert behavior(state)["files_without_check"] == ["web/a.ts"]
    assert types.runs == []


def test_a_typescript_file_without_configuration_is_unchecked(types):
    types.start()
    state = types.work(call("create_file", path="lib/x.ts", content=GOOD), DONE)
    assert behavior(state)["type_check"]["incomplete"]["causes"] == ["no_configuration"]
    assert behavior(state)["files_without_check"] == ["lib/x.ts"]


def test_errors_are_not_attributed_when_the_original_was_not_checked(types):
    types.start()
    types.answer = lambda sources: (
        scripted(sources) if sources["web/a.ts"] == BAD else (137, "")
    )
    state = types.work(change("1", '"1"'), DONE)
    record = behavior(state)["type_check"]
    assert record["incomplete"]["causes"] == ["original_not_checked"]
    assert (
        record["new_errors"] == [] and "1 error(s)" in record["incomplete"]["message"]
    )
    assert behavior(state)["files_without_check"] == ["web/a.ts"]


def test_errors_beyond_the_limit_are_not_called_older(types):
    types.start(**{"web/old.ts": BAD})
    wrong = [["web/old.ts", 1, 2322, "x"]]
    types.answer = lambda s: report(wrong, left_out=3 if "2" in s["web/a.ts"] else 0)
    record = behavior(types.work(change("1", "2"), DONE))["type_check"]
    assert record["status"] == "not_established"
    assert record["incomplete"]["causes"] == ["too_many_errors"]


def test_a_declared_package_that_is_not_installed_is_no_code_error(types):
    types.start(**{"web/package.json": '{"dependencies": {"left": "1"}}'})
    wrong = [
        ["web/a.ts", 1, 2307, "Cannot find module 'left' or its type declarations."],
        ["web/a.ts", 2, 7006, "Parameter 'x' implicitly has an 'any' type."],
        ["web/b.ts", 1, 2307, "Cannot find module 'invented' or its types."],
    ]
    types.answer = lambda s: report(wrong if "2" in s["web/a.ts"] else [])
    state = types.work(change("1", "2"), DONE)
    record = behavior(state)["type_check"]
    assert record["missing_packages"] == ["left"]
    assert record["incomplete"]["causes"] == ["missing_dependencies"]
    assert [error["path"] for error in record["new_errors"]] == ["web/b.ts"]


def test_a_stop_during_the_check_ends_the_attempt(types):
    types.start()

    def stop(_sources):
        types.stop()
        return report()

    types.answer = stop
    plan_world._assert_stopped(types.work(change("1", "2"), DONE))
    assert len(types.runs) == 1


# ---------------------------------------------------------------- what is sent


def test_only_what_the_compiler_reads_is_sent(types):
    types.start(
        **{
            "web/.env": "TOKEN=hidden-value\n",
            "web/.npmrc": "token=hidden-value\n",
            "web/package-lock.json": "{}",
            "web/style.css": "a {}\n",
        }
    )
    types.work(change("1", "2"), DONE)
    for _args, sent in types.runs:
        assert sorted(sent) == [
            ".sandbox-deps/types.gz",
            "web/a.ts",
            "web/tsconfig.json",
        ]
        assert not any(b"hidden-value" in data for data in sent.values())


def packed(root, sources):
    import gzip

    data = gzip.decompress(
        tc._packed(root, "web/tsconfig.json", list(sources.items()), [])
    )
    header = json.loads(data.partition(b"\n")[0])
    return {name for name, _size in header["files"]}, header["links"]


def test_declarations_follow_imports_and_stay_inside_the_project(tmp_path):
    root = tmp_path / "project"
    install(root)
    modules = root / "web/node_modules"
    write(
        modules,
        {
            "used/package.json": "{}",
            "used/index.d.ts": "import { Deep } from 'deep';\n",
            "used/index.js": "code",
            "deep/package.json": "{}",
            "deep/index.d.ts": "",
            "untyped/package.json": "{}",
            "untyped/index.js": "code",
            "unused/index.d.ts": "",
            "@types/scope__name/index.d.ts": "",
            "extra/tsconfig.json": "{}",
        },
    )
    write(tmp_path / "outside", {"index.d.ts": "secret"})
    (modules / "outside").symlink_to(tmp_path / "outside")
    write(modules / ".store/linked", {"index.d.ts": "import 'deep';\n"})
    (modules / "linked").symlink_to(".store/linked")
    files, links = packed(
        root,
        {
            "web/a.ts": b"import 'used'; import('untyped'); import x from '@scope/name';"
            b"import 'outside'; import '../../../etc/passwd'; import 'linked';",
            "web/tsconfig.json": b'{"extends": "extra/tsconfig.json"}',
        },
    )
    names = {name.removeprefix("web/node_modules/") for name in files}
    assert {n for n in names if not n.startswith("typescript/")} == {
        "used/package.json",
        "used/index.d.ts",
        "deep/package.json",
        "deep/index.d.ts",
        "untyped/package.json",
        "untyped/index.js",
        "@types/scope__name/index.d.ts",
        "extra/tsconfig.json",
        ".store/linked/index.d.ts",
    }
    assert links == {"web/node_modules/linked": ".store/linked"}


# ------------------------------------------------- a compiler or package that lies


@pytest.mark.parametrize(
    "line",
    [
        {"found": [["/dev/zero", 1, 2322, "x"]]},
        {"found": [["../outside.ts", 1, 2322, "x"]]},
        {"found": [["a/./b.ts", 1, 2322, "x"]]},
        {"left_out": -1},
        {"files": -1},
        '{"found": ' + "[" * 20_000 + "]" * 20_000 + "}",
    ],
)
def test_a_manipulated_report_is_no_result(line):
    if isinstance(line, dict):
        line = json.dumps(
            {"version": "5", "files": 1, "unchecked": [], "found": [], "left_out": 0}
            | line
        )
    with pytest.raises(tc.Unavailable) as error:
        tc.read_report(2 if "2322" in line else 0, f"type-check-report:{line}")
    assert error.value.cause == "no_report"


def test_reported_text_is_bounded_and_can_be_stored():
    error = tc.read_report(*report([["a.ts", 1, 2322, "\ud800" + "x" * 9_000]]))[
        "found"
    ][0]
    assert len(error["message"]) == 300
    assert json.dumps(error, ensure_ascii=False).encode()


def test_a_reported_name_never_leads_out_of_the_project(tmp_path):
    original, project = tmp_path / "original", tmp_path / "project"
    for place in (original, project):
        write(place, {"a.ts": "same\n"})
        (place / "linked").symlink_to(tmp_path)
    write(tmp_path, {"outside.ts": "same\n"})
    line = tc._unchanged_lines(original, project)
    assert line("a.ts", 1) == 1
    assert line("linked/outside.ts", 1) is None


def test_hostile_package_folders_expose_and_block_nothing(tmp_path):
    root = tmp_path / "project"
    install(root)
    modules = root / "web/node_modules"
    write(tmp_path / "host", {"index.d.ts": "secret", "typescript.js": "secret"})
    write(modules, {"dep/index.d.ts": "", "deep/package.json": "[" * 99_999})
    (modules / "dep/types").symlink_to(tmp_path / "host")
    os.mkfifo(modules / "dep/pipe.d.ts")  # Opening it would wait forever.
    source = {"web/a.ts": b"import 'dep'; import 'deep';"}
    files, _links = packed(root, source)
    assert "web/node_modules/dep/index.d.ts" in files
    assert not [name for name in files if "pipe" in name or "dep/types" in name]

    shutil.rmtree(modules / "typescript/lib")
    (modules / "typescript/lib").symlink_to(tmp_path / "host")
    assert not [name for name in packed(root, source)[0] if "/lib/" in name]


# ----------------------------------------------- during the work of the iterative one


def test_the_iterative_workflow_can_check_types_before_it_finishes(types):
    types.start(**{"web/old.ts": BAD})
    look = call("run_tests", paths=["web/a.ts"])
    state = types.work(change("1", '"1"'), look, change('"1"', "3"), look, DONE)

    assert "run_tests with this path alone checks its types" in types.model.seen(2)
    first, second = types.model.seen(3), types.model.seen(5)
    assert first.startswith("FAILED.") and "web/a.ts(1): TS2322" in first
    assert "1 error(s) are older than this change" in first
    assert second.startswith("PASSED") and "old.ts" not in second
    # Two for the first look, one for the second; then Completion checks by itself.
    assert len(types.runs) == 3 + 2
    assert behavior(state)["type_check"]["status"] == "older_errors_only"
    assert state["review"]["held_for_review"] is True


def test_a_look_at_types_says_when_there_is_no_result(types):
    types.start()
    types.launcher.profiles = frozenset
    look = call("run_tests", paths=["web/a.ts"])
    mixed = call("run_tests", paths=["web/a.ts", "tests/test_area.py"])
    types.work(change("1", "2"), look, mixed, edit(), DONE)
    assert types.model.seen(3).startswith("No complete type check: the installed Host")
    assert "PASSED" not in types.model.seen(3) + types.model.seen(4)
    # A project file without TypeScript gets the answer it always got.
    assert types.model.seen(5) == (
        "Changed shapes/area.py. Earlier test results no longer count."
    )


def test_a_stop_during_a_look_at_types_ends_the_attempt(types):
    types.start()
    types.answer = lambda _sources: types.stop() or report()
    look = call("run_tests", paths=["web/a.ts"])
    plan_world._assert_stopped(types.work(change("1", "2"), look, DONE))
    assert (len(types.runs), len(types.model.requests)) == (1, 2)


# ------------------------------------------------------------- comparing errors


def found(path, line, code, message):
    return {"path": path, "line": line, "code": code, "message": message}


def test_errors_are_compared_by_what_the_change_did():
    same = found("a.ts", 1, 2322, "one")
    before = [same, found("a.ts", 5, 2322, "old text"), found("b.ts", 1, 2304, "gone")]
    after = [
        {**same, "line": 3},
        same,
        found("a.ts", 7, 2322, "new text"),
        found("a.ts", 9, 2322, "other"),
    ]
    kinds = tc.compare(before, after, _line)
    assert [e["line"] for e in kinds["older"]] == [3]
    assert [e["message"] for e in kinds["changed"]] == ["new text"]
    # The same error once more, and the same code on an edited line.
    assert [(e["line"], e["message"]) for e in kinds["new"]] == [
        (1, "one"),
        (9, "other"),
    ]
    assert [e["message"] for e in kinds["resolved"]] == ["gone"]


def _line(path, line):
    return {("a.ts", 7): 5}.get((path, line))


def test_the_refusal_names_type_errors_beside_failing_tests():
    errors = [found("a.ts", 4, 2322, "x")]
    evidence = {
        "task_behavior_verification": {
            "new_failures": ["tests/t.py::test_a"],
            "type_check": {"new_errors": errors, "new_count": 30},
        }
    }
    text = known_failure_refusal(evidence)
    assert "1 test(s) fail" in text and "30 type error(s)" in text
    evidence["task_behavior_verification"].pop("new_failures")
    assert known_failure_refusal(evidence).startswith("30 type error(s)")


# ------------------------------------------------------------------ the Launcher


def unreachable():
    raise ConnectionRefusedError


@pytest.mark.parametrize(
    "profiles, cause",
    [
        (lambda: contract.PROFILES - {contract.TYPE_CHECK_PROFILE}, "without"),
        (frozenset, "without"),
        (unreachable, "unreachable"),
    ],
)
def test_nothing_is_sent_to_a_launcher_that_cannot_run_it(types, profiles, cause):
    types.start()
    types.launcher.profiles = profiles
    state = types.work(edit(), change("1", "2"), TESTS, DONE)
    causes = behavior(state)["type_check"]["incomplete"]["causes"]
    assert len(causes) == 1 and causes[0].startswith(f"launcher_{cause}")
    assert types.runs == []
    assert state["review"]["held_for_review"] is True


@pytest.mark.parametrize("old", [False, True])
def test_the_real_transport_says_what_it_can_run(tmp_path, monkeypatch, old):
    if old:  # To one that does not know the question it is any other bad request.
        known = transport.SandboxClient._ask
        monkeypatch.setattr(
            transport.SandboxClient,
            "_ask",
            lambda self, operation, *names: known(
                self, operation.replace("profiles", "unknown"), *names
            ),
        )
    with _Launcher(tmp_path) as launcher:
        names = launcher.client.profiles()
    assert names == (frozenset() if old else contract.PROFILES)


def test_the_profile_accepts_only_its_own_tool():
    for profile, tools in contract.SNAPSHOT_TOOLS.items():
        for tool in ("pytest", "compileall", "tsc", "node"):
            code = contract.encode_tool_invocation(tool, ["tsconfig.json"])
            if tool in tools:
                assert contract.decode_tool_invocation(code, profile)[0] == tool
            else:
                with pytest.raises(contract.RequestRejected):
                    contract.decode_tool_invocation(code, profile)


def test_both_snapshot_profiles_have_the_same_isolation(tmp_path):
    executor = docker_executor.DockerExecutor(tmp_path)
    commands = {}
    for profile in contract.SNAPSHOT_TOOLS:
        argv = executor._argv("p43-sbx-" + "1" * 32, tmp_path / "w", profile)
        entry = argv.index("--entrypoint")
        commands[profile] = [a for a in argv[:entry] if "--workdir" not in a]
    python, node = commands.values()
    assert python == node
    assert {"--network=none", "--read-only", "--memory=512m", "--cpus=1"} <= set(node)
    assert docker_executor.NODE_IMAGE in argv and argv[-3].startswith("--max-semi")
    assert re.fullmatch(r"node:[\w.-]+@sha256:[0-9a-f]{64}", docker_executor.NODE_IMAGE)


# ------------------------------------------- the Launcher's program, really run


@pytest.fixture
def compiled(types, tmp_path):
    """The scripted answer replaced by the program itself, outside a container."""

    if not NODE or not (TYPESCRIPT / "lib/typescript.js").is_file():
        pytest.skip("Node or the Dashboard's TypeScript is not installed")
    start = types.start

    def real(**files):
        start(**files)
        target = types.workspace / "web/node_modules/typescript"
        shutil.copy(TYPESCRIPT / "package.json", target)
        for path in [
            TYPESCRIPT / "lib/typescript.js",
            *TYPESCRIPT.glob("lib/lib*.d.ts"),
        ]:
            shutil.copy(path, target / "lib")

    def answer(_sources):
        args, sent = types.runs[-1]
        folder = tmp_path / f"tsc-{len(types.runs)}"
        for name, data in sent.items():
            (folder / "src" / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / "src" / name).write_bytes(data)
        (folder / "args.json").write_text(json.dumps({"tool": "tsc", "args": args}))
        program = docker_executor.TYPE_CHECK_BOOTSTRAP.replace(
            "/ws/", f"{folder}/"
        ).replace("/tmp/project", f"{folder}/project")
        done = subprocess.run(
            [NODE, "-e", program],
            cwd="/",
            env={"HOME": str(folder)},
            capture_output=True,
            text=True,
        )
        return done.returncode, done.stdout + done.stderr

    types.start, types.answer = real, answer
    return types


def test_the_real_compiler_separates_old_and_new_errors(compiled):
    compiled.start(**{"web/old.ts": BAD, "web/use.ts": "export {};\n"})
    compiled.work(
        call(
            "create_file",
            path="web/b.ts",
            content='import { size } from "./a";\nexport const s: string = size;\n',
        ),
        change("export {}", 'import "missing"; import m from "gone"; m', "web/use.ts"),
        DONE,
    )
    record = behavior(compiled.state())["type_check"]
    assert [(e["path"], e["line"], e["code"]) for e in record["new_errors"]] == [
        ("web/b.ts", 2, 2322),
        ("web/use.ts", 1, 2307),
    ]
    assert [e["path"] for e in record["older_errors"]] == ["web/old.ts"]
    assert record["checked_files"] == ["web/b.ts", "web/use.ts"]
    assert plan_world._accept(compiled).status_code == 409


def test_configuration_runs_no_project_code_and_hides_nothing(compiled):
    """Plugins stay unloaded, and a file the configuration leaves out is named."""

    compiled.start(
        **{
            "web/plugin.js": 'require("fs").writeFileSync(process.env.HOME + "/ran", "")',
            "web/tsconfig.json": json.dumps(
                {
                    "compilerOptions": {
                        "types": [],
                        "plugins": [
                            {"name": "./plugin.js", "transform": "./plugin.js"}
                        ],
                        "typeRoots": ["/"],
                    },
                    "files": ["a.ts", "/etc/passwd"],
                }
            ),
        }
    )
    state = compiled.work(
        change("1", "2"), call("create_file", path="web/b.ts", content=BAD), DONE
    )
    seen = behavior(state)
    assert seen["type_check"]["checked_files"] == ["web/a.ts"]
    assert seen["files_without_check"] == ["web/b.ts"]
    text = json.dumps(seen)
    assert "/etc/passwd" in text and "root:" not in text
    assert not list(compiled.workspace.parent.rglob("ran"))


@pytest.mark.parametrize("imports", [False, True])
def test_project_references(compiled, imports):
    source = 'import { size } from "../lib/b";\nexport const s: string = size;\n'
    compiled.start(
        **{
            "web/tsconfig.json": '{"files": [], "references": '
            '[{"path": "./app"}, {"path": "./lib"}]}',
            "web/app/tsconfig.json": '{"compilerOptions": {"types": []}'
            + (', "references": [{"path": "../lib"}]}' if imports else "}"),
            "web/app/c.ts": GOOD,
            "web/lib/tsconfig.json": '{"compilerOptions": '
            '{"types": [], "composite": true}}',
            "web/lib/b.ts": GOOD,
        }
    )
    new = source if imports else GOOD.replace("1", "2")
    state = compiled.work(change(GOOD, new, "web/app/c.ts"), DONE)
    record = behavior(state)["type_check"]
    assert record["configurations"] == ["web/app/tsconfig.json"]
    if imports:
        assert record["incomplete"]["causes"] == ["project_references_not_built"]
    else:
        assert record["status"] == "passed"
