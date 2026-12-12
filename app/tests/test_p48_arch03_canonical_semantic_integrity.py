"""P48-ARCH-03: path identity, explicit verification and grounding feedback.

Provider-free.  Every case runs the real canonical producer or consumer:
the Plan sanitizer, the existing-file normalizer, the expected-file
verification strengthener, the APA mutation-path identity, the Validator's
op-path check and the GR13 repair reasons with the compact repair prompt.
"""

from __future__ import annotations

import inspect
import json

import pytest

from app.services.orchestration.operations.file_ops_contract import (
    strip_current_directory_prefix,
)
from app.services.orchestration.phases import planning_support
from app.services.orchestration.phases.planning_verification import (
    _strengthen_weak_expected_file_verifications,
    _test_exists_verification_targets,
)
from app.services.orchestration.phases.post_plan_source_grounding import (
    DETAIL_REPLACE_OLD_TEXT_ABSENT,
    FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE,
    POST_PLAN_GROUNDING_CAPACITY_EXCEEDED,
    POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
    PostPlanSourceGroundingResult,
)
from app.services.orchestration.planning.normalization import (
    normalize_existing_file_target_plan,
)
from app.services.orchestration.planning.plan_sanitizer import (
    sanitize_common_plan_issues,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.validation.accepted_path_authority import (
    plan_mutation_paths,
)
from app.services.orchestration.validation.path_authority import (
    PathDeclarationError,
    declare,
)
from app.services.orchestration.validation.rules.core_file_ops import (
    _plan_invalid_file_ops_paths,
)

# --- Finding A: one literal-prefix rule --------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("src/main.py", "src/main.py"),
        ("./src/main.py", "src/main.py"),
        ("././src/main.py", "src/main.py"),
        ("../src/main.py", "../src/main.py"),
        ("/src/main.py", "/src/main.py"),
        (".env", ".env"),
        (".github/workflows/ci.yml", ".github/workflows/ci.yml"),
        ("..hidden", "..hidden"),
        ("", ""),
        (None, ""),
    ],
)
def test_prefix_rule_removes_only_literal_current_directory(raw, expected):
    assert strip_current_directory_prefix(raw) == expected


def _write_plan(path: str) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "write",
            "commands": [],
            "ops": [{"op": "write_file", "path": path, "content": "x\n"}],
            "expected_files": [path],
        }
    ]


@pytest.mark.parametrize(
    ("raw", "identity"),
    [
        ("./src/main.py", "src/main.py"),
        (".env", ".env"),
        (".github/workflows/ci.yml", ".github/workflows/ci.yml"),
        ("../src/main.py", "../src/main.py"),
        ("/src/main.py", "/src/main.py"),
    ],
)
def test_apa_mutation_identity_is_the_declared_identity(raw, identity):
    assert plan_mutation_paths(_write_plan(raw)) == {identity}
    try:
        declared = declare(identity).value
    except PathDeclarationError:
        declared = None
    # A valid path gets the same identity APA and execution use; an invalid
    # one stays invalid instead of becoming a different, valid target.
    if raw.startswith(("../", "/")):
        assert declared is None
    else:
        assert declared == identity


def _python_c_write(path: str) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "write file",
            "commands": [
                'python -c "from pathlib import Path; '
                f"Path('{path}').write_text('hi')\""
            ],
            "verification": f"test -f {path}",
            "expected_files": [],
        }
    ]


@pytest.mark.parametrize("path", ["/etc/cron.d/x", "../outside.py"])
def test_sanitizer_does_not_turn_invalid_write_into_contained_op(path):
    step = sanitize_common_plan_issues(_python_c_write(path))[0]
    assert not step.get("ops")
    assert path in step["commands"][0]


@pytest.mark.parametrize(("path", "op_path"), [(".env", ".env"), ("./ok.py", "ok.py")])
def test_sanitizer_write_conversion_keeps_dotfile_identity(path, op_path):
    step = sanitize_common_plan_issues(_python_c_write(path))[0]
    assert [op["path"] for op in step["ops"]] == [op_path]


def _mkdir_only(path: str) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "make dir",
            "commands": [],
            "ops": [{"op": "mkdir", "path": path}],
            "verification": None,
            "expected_files": [],
        }
    ]


@pytest.mark.parametrize("path", ["/abs/dir", "../up"])
def test_mkdir_synthesis_never_retargets_and_validator_still_refuses(path, tmp_path):
    plan = sanitize_common_plan_issues(_mkdir_only(path))
    assert not any("mkdir" in command for command in plan[0].get("commands") or [])
    assert plan[0]["ops"] == [{"op": "mkdir", "path": path}]
    assert _plan_invalid_file_ops_paths(plan, tmp_path) == [1]


@pytest.mark.parametrize(("path", "target"), [(".config", ".config"), ("./pkg", "pkg")])
def test_mkdir_synthesis_targets_the_declared_directory(path, target):
    plan = sanitize_common_plan_issues(_mkdir_only(path))
    assert f"mkdir -p {target}" in plan[0]["commands"]


def test_existing_file_normalizer_keeps_invalid_and_dotfile_targets(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n")
    (tmp_path / ".env").write_text("A=1\n")
    for raw in ("../src/app.py", "/src/app.py", ".env"):
        plan, _ = normalize_existing_file_target_plan(
            _write_plan(raw), project_dir=tmp_path
        )
        assert plan[0]["ops"][0]["path"] == raw
        assert plan[0]["expected_files"] == [raw]


def test_verification_targets_keep_dotfile_and_parent_identity():
    assert _test_exists_verification_targets("test -f ./a.py && test -f .env") == [
        "a.py",
        ".env",
    ]
    assert _test_exists_verification_targets("test -f ../a.py") == ["../a.py"]
    step = _strengthen_weak_expected_file_verifications(
        [
            {
                "step_number": 1,
                "description": "config",
                "commands": [],
                "verification": "test -f .env",
                "expected_files": [".env"],
            }
        ]
    )[0]
    assert ".env" in step["verification"]
    assert "'env'" not in step["verification"]


# --- Finding B: explicit verification is preserved ---------------------------

_RUN = "subprocess.run(['python','app.py'],capture_output=True).stdout.strip()==b'ok'"


@pytest.mark.parametrize(
    "verification",
    [
        f'python -c "import subprocess,sys; sys.exit({_RUN})"',
        f'python -c "import subprocess,sys,os; sys.exit(0 if {_RUN} '
        "and os.path.exists('out.txt') else 1)\"",
        f'python -c "import subprocess,sys; sys.exit(0 if not {_RUN} else 1)"',
    ],
)
def test_explicit_subprocess_verification_is_not_rebuilt(verification):
    plan = [
        {
            "step_number": 1,
            "description": "check",
            "commands": ["true"],
            "verification": verification,
            "expected_files": [],
        }
    ]
    assert sanitize_common_plan_issues(plan)[0]["verification"] == verification


def test_sanitizer_interface_takes_no_task_prompt():
    assert list(inspect.signature(sanitize_common_plan_issues).parameters) == ["plan"]
    assert list(
        inspect.signature(PlannerService.sanitize_common_plan_issues).parameters
    ) == ["plan"]


# --- Finding C: failure-specific grounding feedback --------------------------


def _grounding(code, *, path=None, detail=None):
    return PostPlanSourceGroundingResult(
        materialization=None,
        failure_code=code,
        failure_path=path,
        failure_detail=detail,
        failure_class=FAILURE_CLASS_PLAN_TARGET_UNGROUNDABLE,
    )


def _replace_plan(path: str) -> list[dict]:
    return [
        {
            "step_number": 1,
            "description": "edit",
            "ops": [{"op": "replace_in_file", "path": path, "old": "a", "new": "b"}],
        }
    ]


@pytest.mark.parametrize(
    ("grounding", "fact", "absent"),
    [
        (
            _grounding(
                POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
                path="app/x.py",
                detail=DETAIL_REPLACE_OLD_TEXT_ABSENT,
            ),
            "old text does not occur in that file's current source",
            "no complete authoritative source",
        ),
        (
            _grounding(
                POST_PLAN_GROUNDING_CAPACITY_EXCEEDED,
                detail="grounding would exceed the hidden verification source bound",
            ),
            "grounding would exceed the hidden verification source bound",
            "an existing file",
        ),
        (
            _grounding(
                POST_PLAN_GROUNDING_INCOMPLETE_EVIDENCE,
                path="app/x.py",
                detail="deterministic source builder did not return complete evidence",
            ),
            "no complete authoritative source; replace_in_file cannot be admitted",
            "old text",
        ),
    ],
)
def test_repair_reasons_state_the_producer_failure(grounding, fact, absent):
    reasons = planning_support._post_plan_grounding_repair_reasons(
        _replace_plan("app/x.py"), grounding
    )
    assert reasons[0].startswith(grounding.failure_code)
    assert fact in reasons[1]
    assert not any(absent in reason for reason in reasons)
    assert len(reasons) == 3 and all(len(reason) <= 100 for reason in reasons)
    prompt = PlannerService.build_compact_planning_repair_prompt(
        json.dumps(_replace_plan("app/x.py")), rejection_reasons=reasons
    )
    assert all(reason in prompt for reason in reasons)
