"""Structured operation repair helpers for execution debugging."""

from __future__ import annotations

import ast
from dataclasses import dataclass
import re
from typing import Any, Iterable, Mapping

from app.services.orchestration.operations.file_ops_contract import (
    normalize_file_op_shape,
    validate_file_op_shape,
)

WRAPPED_ASSISTANT_TEXT_KEYS = (
    "finalAssistantVisibleText",
    "final_assistant_visible_text",
    "assistant_visible_text",
)


def extract_wrapped_assistant_text(parsed_data: dict[str, Any]) -> str | None:
    """Return assistant-visible repair text from runtime envelope objects."""

    for key in WRAPPED_ASSISTANT_TEXT_KEYS:
        value = parsed_data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def normalize_replacement_ops(parsed_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize typed replacement operations from a debug repair payload."""

    raw_ops: Any = None
    if isinstance(parsed_data.get("ops"), list):
        raw_ops = parsed_data.get("ops")
    elif isinstance(parsed_data.get("replacement_ops"), list):
        raw_ops = parsed_data.get("replacement_ops")
    elif isinstance(parsed_data.get("replacement_op"), dict):
        raw_ops = [parsed_data.get("replacement_op")]
    elif isinstance(parsed_data.get("op"), dict):
        raw_ops = [parsed_data.get("op")]

    if not raw_ops:
        return []

    normalized_ops: list[dict[str, Any]] = []
    for operation in raw_ops:
        if not isinstance(operation, dict):
            return []
        normalized = normalize_file_op_shape(operation)
        if not validate_file_op_shape(normalized):
            return []
        normalized_ops.append(normalized)
    return normalized_ops


@dataclass(frozen=True)
class AttemptAppendedTest:
    """A test file as ``protected baseline`` + ``attempt appends``.

    A file this attempt created has an empty baseline.

    P46C-01-C4: evidence only.  It narrows what a Debug Repair may change in a
    file the accepted Plan may already mutate; it grants no path authority.
    """

    baseline: bytes
    appended: bytes
    # Added tests that still fail after an earlier repair of this attempt.
    retirable: frozenset[str] = frozenset()
    # Names pytest would give a meaning in the whole file (``fixture_names``).
    fixtures: frozenset[str] = frozenset()

    @property
    def content(self) -> bytes:
        return self.baseline + self.appended

    @property
    def first_appended_line(self) -> int:
        return self.baseline.count(b"\n") + 1


def replace_in_attempt_appended_test(
    owned: AttemptAppendedTest, current: bytes, operation: Mapping[str, Any]
) -> tuple[bytes, str | None]:
    """Resulting file bytes of one repair op, or why it may not be applied.

    Only an exact ``replace_in_file`` whose target occurs once in the whole
    file and lies entirely in the appended bytes is allowed.  One that only adds
    imports to the original part is carried out in the added part.  The result must
    keep every baseline byte and baseline top-level statement, bind no name the
    baseline uses, and keep every added test with at least as many assertions.
    Methods added to the last baseline class may change in place only.
    Only a ``retirable`` test may be removed, and never the last added one.
    This does not judge whether a changed expectation is correct.
    """

    old, new = operation.get("old"), operation.get("new")
    if (
        operation.get("op") != "replace_in_file"
        or "selector" in operation
        or not isinstance(old, str)
        or not isinstance(new, str)
        or not old
    ):
        return current, "appended_test_operation_not_allowed"
    try:
        target, replacement = old.encode("utf-8"), new.encode("utf-8")
    except UnicodeEncodeError:
        return current, "appended_test_operation_not_allowed"
    start = current.find(target)
    if start < 0:
        return current, "appended_test_target_missing"
    if start != current.rfind(target):
        return current, "appended_test_target_ambiguous"
    if start < len(owned.baseline):
        imports = _only_adds_imports(old, new)
        if not imports:
            return current, "protected_baseline_content"
        updated = _with_imports(owned, current, imports)
    else:
        updated = current[:start] + replacement + current[start + len(target) :]
    try:
        baseline_body = ast.parse(owned.baseline).body
        after = ast.parse(updated).body
    except (SyntaxError, ValueError, RecursionError):
        return current, "appended_test_structure_changed"
    try:
        before = ast.parse(current).body
    except (SyntaxError, ValueError, RecursionError):
        if baseline_body:
            return current, "appended_test_structure_changed"
        before = []
    changed = _added_statements(baseline_body, after)
    if changed is None:
        return current, "protected_baseline_content"
    methods, statements = changed
    old_methods, old_statements = _added_statements(baseline_body, before) or ([], [])
    if _drops_test_requirement(
        [*old_methods, *old_statements], [*methods, *statements], owned.retirable
    ) or (
        baseline_body
        and (
            not _members(methods) <= _members(old_methods)
            or _may_affect_baseline(
                baseline_body, old_statements, statements, owned.fixtures
            )
        )
    ):
        return current, "appended_test_structure_changed"
    return updated, None


def _only_adds_imports(old: str, new: str) -> str:
    """The import lines ``new`` puts between the otherwise unchanged ``old``."""

    kept, added = old.splitlines(), []
    for line in new.splitlines():
        if kept and line == kept[0]:
            kept.pop(0)
        elif line.strip():
            added.append(line)
    text = "\n".join(added)
    try:
        body = ast.parse(text).body
    except SyntaxError:
        return ""
    if kept or not all(isinstance(node, (ast.Import, ast.ImportFrom)) for node in body):
        return ""
    return text


def _with_imports(owned: AttemptAppendedTest, current: bytes, imports: str) -> bytes:
    """What an added test imports belongs to the added text, not to the original."""

    at = len(owned.baseline)
    added = current[at:]
    line = imports.encode("utf-8") + b"\n"
    if added.lstrip(b"\r\n")[:1].isspace():
        # The added text continues the last class; an import cannot precede it.
        return current.rstrip(b"\r\n") + b"\n\n\n" + line
    lead = b"" if owned.baseline.endswith(b"\n") else b"\n"
    return current[:at] + lead + b"\n\n" + line + added


def _added_statements(
    baseline: list[ast.stmt], body: list[ast.stmt]
) -> tuple[list[ast.stmt], list[ast.stmt]] | None:
    """What ``body`` adds to the baseline; None when a baseline part changed.

    Indented text at the end of a file adds members to its last class. They are
    returned first, as a class of that name holding only the added members.
    """

    count = len(baseline)
    head, rest = body[:count], body[count:]
    if [ast.dump(node) for node in head] == [ast.dump(node) for node in baseline]:
        return [], rest
    if len(head) != count or not isinstance(head[-1], ast.ClassDef):
        return None
    last, original = head[-1], baseline[-1]
    kept = len(getattr(original, "body", ()))
    without = _class_with(last, last.body[:kept])
    if [ast.dump(node) for node in [*head[:-1], without]] != [
        ast.dump(node) for node in baseline
    ]:
        return None
    return [_class_with(last, last.body[kept:])], rest


def _class_with(node: ast.ClassDef, members: list[ast.stmt]) -> ast.ClassDef:
    fields = {name: getattr(node, name) for name in node._fields if name != "body"}
    return ast.ClassDef(**fields, body=members)


def _members(classes: list[ast.stmt]) -> set[tuple[type, str]]:
    """Members of the extended class; one without a name is told by its content."""

    return {
        (type(member), getattr(member, "name", None) or ast.dump(member))
        for node in classes
        for member in getattr(node, "body", ())
    }


def _assertions_by_test(body: list[ast.stmt], prefix: str = "") -> dict[str, int]:
    """Number of checks in each test function, by the name pytest reports."""

    found: dict[str, int] = {}
    for node in body:
        if isinstance(node, ast.ClassDef):
            found.update(_assertions_by_test(node.body, f"{prefix}{node.name}::"))
        elif isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef)
        ) and node.name.startswith("test"):
            found[prefix + node.name] = sum(map(_is_check, ast.walk(node)))
    return found


def _is_check(node: ast.AST) -> bool:
    if isinstance(node, ast.Assert):
        return True
    if not isinstance(node, ast.Call):
        return False
    name = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
    return name.startswith("assert") or name in {"raises", "warns"}


def added_test_names(owned: AttemptAppendedTest) -> frozenset[str]:
    """Tests in the text the attempt wrote, by the name pytest reports."""

    try:
        added = _added_statements(
            ast.parse(owned.baseline).body, ast.parse(owned.content).body
        )
    except (SyntaxError, ValueError, RecursionError):
        return frozenset()
    methods, statements = added or ([], [])
    return frozenset(_assertions_by_test([*methods, *statements]))


def _drops_test_requirement(
    before: list[ast.stmt], after: list[ast.stmt], retirable: frozenset[str]
) -> bool:
    earlier, later = _assertions_by_test(before), _assertions_by_test(after)
    if earlier and not later:
        return True
    return any(
        later[name] < checks if name in later else name not in retirable
        for name, checks in earlier.items()
    )


# pytest's own fixtures; several of them build on each other.
_PYTEST_FIXTURES = frozenset(
    "cache capfd capfdbinary caplog capsys capsysbinary capteesys "
    "doctest_namespace monkeypatch pytestconfig pytester record_property "
    "record_testsuite_property record_xml_attribute recwarn request testdir "
    "tmp_path tmp_path_factory tmpdir tmpdir_factory".split()
)


def fixture_names(sources: Iterable[bytes]) -> frozenset[str]:
    """Names of the fixtures defined in ``sources``, as pytest knows them.

    A module that binds one, also by importing it, replaces it for every test
    of the module, and an ``autouse`` one then runs for every test.
    """

    names = set(_PYTEST_FIXTURES)
    for source in sources:
        if b"fixture" not in source:
            continue
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                made_by, bound = node.decorator_list, [node.name]
            elif isinstance(node, ast.Assign):
                made_by = [node.value]
                bound = [item.id for item in node.targets if isinstance(item, ast.Name)]
            else:
                continue
            for maker in made_by:
                text = ast.dump(maker)
                if "fixture" in text:
                    names.update(bound)
                    names.update(
                        re.findall(r"arg='name', value=Constant\(value='(\w+)'", text)
                    )
    return frozenset(names)


def _may_affect_baseline(
    baseline: list[ast.stmt],
    before: list[ast.stmt],
    after: list[ast.stmt],
    fixtures: frozenset[str],
) -> bool:
    """Whether a changed top-level statement could reach a baseline test.

    An existing function, class or assignment may change in place. A new
    import, function or class may only bind names the baseline never mentions
    and that are no fixture: pytest applies those without a mention.
    """

    def identity(node: ast.stmt) -> tuple[Any, ...]:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return (type(node), node.name)
        if isinstance(node, ast.Assign):
            return (type(node), *(ast.dump(target) for target in node.targets))
        return (ast.dump(node),)

    known = {identity(node) for node in before}
    unchanged = {ast.dump(node) for node in before}
    mentioned = {
        str(value)
        for statement in baseline
        for node in ast.walk(statement)
        for field in ("id", "arg", "name", "asname", "value")
        if isinstance(value := getattr(node, field, None), str)
    }
    for node in after:
        if ast.dump(node) in unchanged:
            continue
        # An autouse fixture runs for baseline tests too.
        if "autouse" in ast.dump(node):
            return True
        if identity(node) in known:
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = {
                alias.asname or alias.name.partition(".")[0] for alias in node.names
            }
            if any(alias.name in fixtures for alias in node.names):
                return True
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = {node.name}
        else:
            return True
        if any(
            name == "*"
            or name in mentioned
            or name in fixtures
            or name.lower().startswith(
                ("pytest_", "pytestmark", "setup", "teardown", "__")
            )
            for name in names
        ):
            return True
    return False


def changes_test_support(before: bytes, after: bytes, fixtures: frozenset[str]) -> bool:
    """Whether an edited test module could treat its original tests differently.

    The rule Repair is held to, for any edit: tests that were added or edited
    are the attempt's own, everything else must stay out of reach.
    """

    try:
        original, current = ast.parse(before).body, ast.parse(after).body
    except (SyntaxError, ValueError, RecursionError):
        return True
    names = [getattr(node, "name", None) for node in current]

    def support(node: ast.stmt) -> str:
        """The statement without the tests in it; empty for a test."""

        if names.count(getattr(node, "name", None)) == 1:
            if isinstance(node, ast.ClassDef):
                others = [item for item in node.body if support_member(item)]
                return ast.dump(_class_with(node, others))
            if not support_member(node):
                return ""
        return ast.dump(node)

    def support_member(node: ast.stmt) -> bool:
        return not (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test")
        )

    known = {support(node) for node in original}
    kept = {support(node) for node in current}
    added = [node for node in current if support(node) not in known | {""}]
    return bool(known - kept - {""}) or _may_affect_baseline(
        original, [], added, fixtures
    )
