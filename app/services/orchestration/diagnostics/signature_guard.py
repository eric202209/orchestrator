"""Post-repair signature guard for bounded execution debug repair."""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from app.services.orchestration.validation.path_authority import (
    PathAuthorityError,
    declare,
)


BOUNDED_DEBUG_REPAIR_SIGNATURE_VIOLATION_REASON = (
    "bounded_execution_debug_repair_signature_contract_violation"
)
COMPLETION_REPAIR_SIGNATURE_VIOLATION_REASON = (
    "completion_repair_signature_contract_violation"
)
COMPLETION_REPAIR_POST_DIFF_VIOLATION_REASON = (
    "completion_repair_post_execution_signature_drift_violation"
)


@dataclass(frozen=True)
class SignatureViolation:
    path: str
    qualified_name: str
    violation_type: str
    pre_signature: str | None
    post_signature: str | None


@dataclass(frozen=True)
class CompletionRepairSignatureGuardResult:
    """Pre-apply completion-repair signature-guard outcome."""

    checked: bool
    candidate_unavailable: bool
    violations: list[SignatureViolation]


def check_bounded_debug_repair_signature_contract(
    *,
    project_dir: Path,
    ops: Any,
    change_set: Mapping[str, Any] | None = None,
) -> list[SignatureViolation]:
    """Return violations where repair ops change existing Python function signatures.

    Passing a new value through a function is not a broken contract while every
    existing call stays valid. A private function may also gain a required
    parameter: its callers are in the project, and verification runs them.

    A function the attempt itself added is not an existing contract: Repair may
    correct its signature. ``change_set`` names the snapshot that decides this;
    without it every current function counts as existing. For the attempt's own
    tests, ``replace_in_attempt_appended_test`` decides what may be removed.

    Checks for: signature_changed, duplicate_definition, post_parse_error,
    missing_existing_definition.  Does not mutate the workspace.
    """
    if _has_unsimulatable_python_ops(ops, project_dir):
        return [
            SignatureViolation(
                path="<preview>",
                qualified_name="<candidate>",
                violation_type="candidate_unavailable",
                pre_signature=None,
                post_signature=None,
            )
        ]
    candidate_contents = _candidate_python_contents(project_dir, ops)
    if not candidate_contents:
        return []

    violations: list[SignatureViolation] = []
    for rel_path, post_content in candidate_contents.items():
        current_path = project_dir / rel_path
        try:
            pre_content = current_path.read_text(encoding="utf-8")
        except OSError:
            continue

        try:
            post_tree = ast.parse(post_content)
        except SyntaxError as exc:
            violations.append(
                SignatureViolation(
                    path=rel_path,
                    qualified_name="<module>",
                    violation_type="post_parse_error",
                    pre_signature=None,
                    post_signature=str(exc)[:200],
                )
            )
            continue

        try:
            pre_tree = ast.parse(pre_content)
        except SyntaxError:
            continue

        contract_violations = _compare_signature_contract(rel_path, pre_tree, post_tree)
        contract_violations = [
            violation
            for violation in contract_violations
            if violation.violation_type != "signature_changed"
            or not _only_extends_signature(pre_tree, post_tree, violation)
        ]
        original = _original_definitions(change_set, rel_path)
        if original is not None:
            contract_violations = [
                violation
                for violation in contract_violations
                if violation.qualified_name in original
                or violation.violation_type
                not in {"signature_changed", "missing_existing_definition"}
            ]
        pre_display = _collect_function_sigs(pre_tree)
        post_display = _collect_function_sigs(post_tree)
        violations.extend(
            SignatureViolation(
                path=violation.path,
                qualified_name=violation.qualified_name,
                violation_type=violation.violation_type,
                pre_signature=(
                    _sig_str(pre_display[violation.qualified_name][0])
                    if pre_display.get(violation.qualified_name)
                    else None
                ),
                post_signature=(
                    " | ".join(
                        _sig_str(args)
                        for args in post_display.get(violation.qualified_name, [])
                    )
                    or None
                ),
            )
            for violation in contract_violations
        )

    return violations


def _original_definitions(
    change_set: Mapping[str, Any] | None, rel_path: str
) -> set[str] | None:
    """Functions the file had before the attempt; None when that is unknown."""

    snapshot = Path(str((change_set or {}).get("snapshot_path") or ""))
    if not change_set or not snapshot.is_dir():
        return None
    path = snapshot / rel_path
    if not path.exists():
        return set()
    try:
        return set(
            _collect_contract_signatures(ast.parse(path.read_text(encoding="utf-8")))
        )
    except (OSError, SyntaxError, ValueError):
        return None


def signature_violation_event_details(
    violations: list[SignatureViolation],
) -> dict[str, Any]:
    return {
        "bounded_execution_debug_repair_signature_violations": [
            {
                "path": v.path,
                "qualified_name": v.qualified_name,
                "violation_type": v.violation_type,
                "pre_signature": v.pre_signature,
                "post_signature": v.post_signature,
            }
            for v in violations
        ],
        "bounded_execution_debug_repair_signature_violation_paths": sorted(
            {v.path for v in violations}
        ),
        "bounded_execution_debug_repair_signature_violation_types": sorted(
            {v.violation_type for v in violations}
        ),
    }


def check_completion_repair_signature_contract(
    *,
    project_dir: Path,
    ops: Any,
) -> CompletionRepairSignatureGuardResult:
    """Strictly check previewable completion-repair Python edits without mutation.

    This deliberately does not execute command-only repairs to obtain a preview.
    E45 continues to use its name-only comparison above; completion repair alone
    uses the strict fingerprint below.
    """
    if not isinstance(ops, list) or not ops:
        return CompletionRepairSignatureGuardResult(
            checked=False, candidate_unavailable=True, violations=[]
        )

    candidate_contents = _candidate_python_contents(project_dir, ops)
    candidate_unavailable = _has_unsimulatable_python_ops(ops, project_dir)
    violations: list[SignatureViolation] = []
    for rel_path, post_content in candidate_contents.items():
        current_path = project_dir / rel_path
        try:
            pre_content = current_path.read_text(encoding="utf-8")
        except OSError:
            # New files have no existing source contract to preserve.
            continue

        try:
            post_tree = ast.parse(post_content)
        except SyntaxError as exc:
            violations.append(
                SignatureViolation(
                    path=rel_path,
                    qualified_name="<module>",
                    violation_type="post_parse_error",
                    pre_signature=None,
                    post_signature=str(exc)[:200],
                )
            )
            continue

        try:
            pre_tree = ast.parse(pre_content)
        except SyntaxError:
            # There is no reliable existing AST contract to compare.
            continue

        violations.extend(_compare_signature_contract(rel_path, pre_tree, post_tree))

    return CompletionRepairSignatureGuardResult(
        checked=True,
        candidate_unavailable=candidate_unavailable,
        violations=violations,
    )


def completion_repair_signature_violation_event_details(
    result: CompletionRepairSignatureGuardResult,
) -> dict[str, Any]:
    """Return non-sensitive completion-repair guard telemetry."""
    violations = result.violations
    return {
        "completion_repair_signature_guard_checked": result.checked,
        "completion_repair_signature_guard_candidate_unavailable": (
            result.candidate_unavailable
        ),
        "completion_repair_signature_violation_count": len(violations),
        "completion_repair_signature_violation_types": sorted(
            {v.violation_type for v in violations}
        ),
        "completion_repair_signature_violation_paths": sorted(
            {v.path for v in violations}
        ),
        "completion_repair_signature_violations": [
            {
                "path": v.path,
                "qualified_name": v.qualified_name,
                "violation_type": v.violation_type,
                "pre_signature": v.pre_signature,
                "post_signature": v.post_signature,
            }
            for v in violations
        ],
    }


def merge_repeated_definitions(
    ops: Any, *, project_dir: Path, change_set: Mapping[str, Any] | None
) -> Any:
    """Let Repair correct a function by writing it again.

    Models often add a complete corrected function instead of replacing the
    one that is there. An exact copy is dropped. A different one takes the place
    of a definition this attempt added, as Python itself would use the later
    one. A different copy of an original definition stays for the guard above,
    and so does everything in a test file, where it would replace a test.
    """

    from app.services.orchestration.planning.orientation_import_facts import (
        is_test_path,
    )

    if not isinstance(ops, list):
        return ops
    merged: list[Any] = []
    for op in ops:
        field = {"append_file": "content", "replace_in_file": "new"}.get(
            str(op.get("op")) if isinstance(op, dict) else ""
        )
        path = str(op.get("path") or "") if field else ""
        added = op.get(field) if field else None
        if not path.endswith(".py") or is_test_path(path) or not isinstance(added, str):
            merged.append(op)
            continue
        try:
            current = (project_dir / declare(path).value).read_text(encoding="utf-8")
            present = _top_level_sources(current)
            written = _top_level_sources(added)
        except (OSError, PathAuthorityError, SyntaxError, ValueError):
            merged.append(op)
            continue
        original = _original_top_level_names(change_set, path)
        replaced = str(op.get("old") or "")
        kept = added
        for name, text in written.items():
            before = present.get(name)
            if (
                before is None
                or before in replaced
                or added.count(text) != 1
                or current.count(before) != 1
            ):
                continue
            if text != before:
                if original is None or name in original:
                    continue
                merged.append(
                    {
                        "op": "replace_in_file",
                        "path": op["path"],
                        "old": before,
                        "new": text,
                    }
                )
            kept = kept.replace(text, "", 1)
        if kept == added:
            merged.append(op)
        elif kept.strip() and kept.strip() != replaced.strip():
            merged.append({**op, field: kept})
    return merged or ops


def _original_top_level_names(
    change_set: Mapping[str, Any] | None, rel_path: str
) -> set[str] | None:
    """Functions and classes from before the attempt; None when unknown."""

    snapshot = Path(str((change_set or {}).get("snapshot_path") or ""))
    if not change_set or not snapshot.is_dir():
        return None
    try:
        tree = ast.parse((snapshot / rel_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, SyntaxError, ValueError):
        return None
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }


def _top_level_sources(text: str) -> dict[str, str]:
    """Source of each function and class defined exactly once at top level."""

    lines = text.splitlines(keepends=True)
    found: dict[str, list[str]] = {}
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = min([node.lineno, *(item.lineno for item in node.decorator_list)])
            source = "".join(lines[start - 1 : node.end_lineno]).rstrip("\n")
            found.setdefault(node.name, []).append(source)
    return {name: items[0] for name, items in found.items() if len(items) == 1}


def _candidate_python_contents(
    project_dir: Path,
    ops: Any,
) -> dict[str, str]:
    """Simulate post-repair file contents for Python files without mutating the workspace."""
    if not isinstance(ops, list):
        return {}
    contents: dict[str, str] = {}
    for op in ops:
        if not isinstance(op, dict):
            continue
        op_name = str(op.get("op") or "").strip()
        raw_path = str(op.get("path") or "").strip()
        try:
            rel_path = declare(raw_path).value
        except PathAuthorityError:
            continue
        if not rel_path.endswith(".py"):
            continue
        current_content = contents.get(rel_path)
        if current_content is None:
            try:
                current_content = (project_dir / rel_path).read_text(encoding="utf-8")
            except OSError:
                current_content = ""
        if op_name == "write_file":
            contents[rel_path] = str(op.get("content") or "")
        elif op_name == "replace_in_file":
            old = str(op.get("old") or "")
            new = str(op.get("new") or "")
            if old and current_content.count(old) == 1:
                contents[rel_path] = current_content.replace(old, new, 1)
        elif op_name == "append_file":
            contents[rel_path] = current_content + str(op.get("content") or "")
    return contents


def _has_unsimulatable_python_ops(ops: list[Any], project_dir: Path) -> bool:
    if not isinstance(ops, list):
        return True
    supported = {"write_file", "replace_in_file", "append_file"}
    contents: dict[str, str] = {}
    for op in ops:
        if not isinstance(op, dict):
            continue
        raw_path = str(op.get("path") or "").strip()
        if not raw_path.replace("\\", "/").endswith(".py"):
            continue
        try:
            path = declare(raw_path).value
        except PathAuthorityError:
            return True
        if op.get("op") not in supported or "selector" in op or op.get("regex"):
            return True
        if op.get("op") == "replace_in_file":
            old = op.get("old")
            if not isinstance(old, str) or not old:
                return True
            if path not in contents:
                try:
                    contents[path] = (project_dir / path).read_text(encoding="utf-8")
                except OSError:
                    return True
            count = contents[path].count(old)
            if count != 1:
                return True
            contents[path] = contents[path].replace(old, str(op.get("new") or ""), 1)
        elif op.get("op") == "write_file":
            contents[path] = str(op.get("content") or "")
        elif op.get("op") == "append_file":
            contents[path] = contents.get(path, "") + str(op.get("content") or "")
    return False


def _collect_function_sigs(tree: ast.Module) -> dict[str, list[list[str]]]:
    """Return {qualified_name: [arglist, ...]} for top-level functions and class methods."""
    result: dict[str, list[list[str]]] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            result.setdefault(node.name, []).append(_arg_names(node.args))
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qname = f"{node.name}.{child.name}"
                    result.setdefault(qname, []).append(_arg_names(child.args))
    return result


def _arg_names(args: ast.arguments) -> list[str]:
    names = [a.arg for a in args.posonlyargs + args.args]
    if args.vararg:
        names.append(f"*{args.vararg.arg}")
    names.extend(a.arg for a in args.kwonlyargs)
    if args.kwarg:
        names.append(f"**{args.kwarg.arg}")
    return names


def _sig_str(args: list[str]) -> str:
    return f"({', '.join(args)})"


def _collect_contract_signatures(tree: ast.Module) -> dict[str, list[tuple[str, str]]]:
    result: dict[str, list[tuple[str, str]]] = {}

    def add(qualified_name: str, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        role = "function"
        for decorator in node.decorator_list:
            if isinstance(decorator, ast.Name) and decorator.id == "overload":
                role = "overload"
            elif isinstance(decorator, ast.Name) and decorator.id == "property":
                role = "property_getter"
            elif isinstance(decorator, ast.Attribute) and decorator.attr in {
                "setter",
                "deleter",
            }:
                role = f"property_{decorator.attr}"
        result.setdefault(qualified_name, []).append(
            (role, _strict_signature_fingerprint(node))
        )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            add(node.name, node)
        elif isinstance(node, ast.ClassDef):
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    add(f"{node.name}.{child.name}", child)
    return result


def _valid_definition_family(definitions: list[tuple[str, str]]) -> bool:
    roles = [role for role, _ in definitions]
    if len(roles) == 1:
        return True
    if set(roles).issubset({"overload", "function"}):
        return roles.count("function") == 1 and roles.count("overload") >= 1
    return (
        roles.count("property_getter") == 1
        and set(roles).issubset(
            {"property_getter", "property_setter", "property_deleter"}
        )
        and roles.count("property_setter") <= 1
        and roles.count("property_deleter") <= 1
    )


def _compare_signature_contract(
    path: str, before: ast.Module, after: ast.Module
) -> list[SignatureViolation]:
    return _compare_signature_maps(
        path, _collect_contract_signatures(before), _collect_contract_signatures(after)
    )


def _compare_signature_maps(
    path: str,
    pre: dict[str, list[tuple[str, str]]],
    post: dict[str, list[tuple[str, str]]],
) -> list[SignatureViolation]:
    """Compare the same role-aware contract for previews and post-edit checks."""
    violations: list[SignatureViolation] = []
    for name in sorted(set(pre) | set(post)):
        old, new = pre.get(name, []), post.get(name, [])
        if not old:
            if len(new) > 1 and not _valid_definition_family(new):
                violations.append(
                    SignatureViolation(
                        path, name, "duplicate_definition", None, str(new)
                    )
                )
            continue
        if sorted(old) == sorted(new):
            continue
        violation_type = "signature_changed"
        if not new or (len(new) < len(old) and len(old) > 1):
            violation_type = "missing_existing_definition"
        elif len(new) > 1 and not _valid_definition_family(new):
            violation_type = "duplicate_definition"
        elif _valid_definition_family(old) and _valid_definition_family(new):
            old_roles = sorted(role for role, _ in old)
            new_roles = sorted(role for role, _ in new)
            if old_roles != new_roles:
                violation_type = (
                    "missing_existing_definition"
                    if len(new_roles) < len(old_roles)
                    else "signature_changed"
                )
        violations.append(
            SignatureViolation(
                path,
                name,
                violation_type,
                " | ".join(f"{role}:{sig}" for role, sig in old),
                " | ".join(f"{role}:{sig}" for role, sig in new) if new else None,
            )
        )
    return violations


def _only_extends_signature(
    before: ast.Module, after: ast.Module, violation: SignatureViolation
) -> bool:
    """Whether the function only gained parameters that break no known caller."""

    def find(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
        body: list[ast.stmt] = tree.body
        *owners, name = violation.qualified_name.split(".")
        for owner in owners:
            body = [
                item
                for node in body
                if isinstance(node, ast.ClassDef) and node.name == owner
                for item in node.body
            ]
        return [
            node
            for node in body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == name
        ]

    def parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple:
        args = node.args
        positional = [*args.posonlyargs, *args.args]
        defaults = [None] * (len(positional) - len(args.defaults)) + args.defaults
        text = [
            (ast.dump(argument), default and ast.dump(default))
            for argument, default in zip(positional, defaults)
        ]
        named = {
            (ast.dump(argument), default and ast.dump(default))
            for argument, default in zip(args.kwonlyargs, args.kw_defaults)
        }
        rest = [
            type(node),
            len(args.posonlyargs),
            [item and ast.dump(item) for item in (args.vararg, args.kwarg)],
            [ast.dump(item) for item in node.decorator_list],
            node.returns and ast.dump(node.returns),
        ]
        return text, named, rest

    old, new = find(before), find(after)
    if len(old) != 1 or len(new) != 1:
        return False
    old_text, old_named, old_rest = parameters(old[0])
    new_text, new_named, new_rest = parameters(new[0])
    added = new_text[len(old_text) :]
    if (
        old_rest != new_rest
        or new_text[: len(old_text)] != old_text
        or not old_named <= new_named
        or (added and old[0].args.vararg)  # it would take over a given argument
    ):
        return False
    private = old[0].name.startswith("_") and not old[0].name.endswith("__")
    return private or all(
        default for _argument, default in [*added, *(new_named - old_named)]
    )


def _strict_signature_fingerprint(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> str:
    """Stable, AST-level source signature representation for completion repair."""
    args = node.args
    positional = [*args.posonlyargs, *args.args]
    positional_defaults = [None] * (len(positional) - len(args.defaults)) + list(
        args.defaults
    )
    parameters: list[dict[str, Any]] = []

    for index, (argument, default) in enumerate(zip(positional, positional_defaults)):
        parameters.append(
            _strict_parameter(
                argument,
                kind=(
                    "positional_only"
                    if index < len(args.posonlyargs)
                    else "positional_or_keyword"
                ),
                default=default,
            )
        )
    if args.vararg:
        parameters.append(_strict_parameter(args.vararg, kind="vararg", default=None))
    for argument, default in zip(args.kwonlyargs, args.kw_defaults):
        parameters.append(
            _strict_parameter(argument, kind="keyword_only", default=default)
        )
    if args.kwarg:
        parameters.append(_strict_parameter(args.kwarg, kind="varkw", default=None))

    return json.dumps(
        {
            "parameters": parameters,
            "return_annotation": _ast_representation(node.returns),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _strict_parameter(
    argument: ast.arg,
    *,
    kind: str,
    default: ast.expr | None,
) -> dict[str, Any]:
    return {
        "annotation": _ast_representation(argument.annotation),
        "default": _ast_representation(default) if default is not None else None,
        "has_default": default is not None,
        "kind": kind,
        "name": argument.arg,
    }


def _ast_representation(node: ast.AST | None) -> str | None:
    return (
        ast.dump(node, annotate_fields=True, include_attributes=False)
        if node is not None
        else None
    )


def snapshot_public_python_signatures(
    project_dir: Path,
    rel_paths: list[str],
) -> dict[str, dict[str, list[str]]]:
    """Fingerprint public Python functions in the given relative paths.

    Returns {rel_path: {qualified_name: [fingerprint]}} for each existing .py
    file.  Skips missing files and files that fail to parse silently.
    """
    snapshot: dict[str, dict[str, list[str]]] = {}
    for raw in rel_paths:
        try:
            clean = declare(str(raw or "").strip()).value
        except PathAuthorityError:
            continue
        if not clean.endswith(".py"):
            continue
        abs_path = project_dir / clean
        try:
            content = abs_path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            tree = ast.parse(content)
        except SyntaxError:
            continue
        sigs = {
            name: [f"{role}:{fingerprint}" for role, fingerprint in definitions]
            for name, definitions in _collect_contract_signatures(tree).items()
        }
        if sigs:
            snapshot[clean] = sigs
    return snapshot


def check_post_execution_signature_drift(
    pre_snapshot: dict[str, dict[str, list[str]]],
    project_dir: Path,
) -> CompletionRepairSignatureGuardResult:
    """Compare pre-execution signature snapshot against current workspace state.

    Used as a fallback guard for command-only completion repairs where E59 could
    not preview structured file ops (candidate_unavailable=True).  Fires after
    the repair has already been applied by the external runtime.
    """
    violations: list[SignatureViolation] = []
    files_checked = 0
    for rel_path, pre_sigs in pre_snapshot.items():
        abs_path = project_dir / rel_path
        try:
            content = abs_path.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            tree = ast.parse(content)
        except SyntaxError:
            continue
        files_checked += 1
        post_sigs = _collect_contract_signatures(tree)
        pre_contract = {
            name: [(item.split(":", 1)[0], item.split(":", 1)[1]) for item in values]
            for name, values in pre_sigs.items()
        }
        violations.extend(_compare_signature_maps(rel_path, pre_contract, post_sigs))
    return CompletionRepairSignatureGuardResult(
        checked=files_checked > 0,
        candidate_unavailable=False,
        violations=violations,
    )
