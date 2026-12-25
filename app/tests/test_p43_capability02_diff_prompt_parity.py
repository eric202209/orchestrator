"""P43-CAPABILITY-02 diff-scoped Debug Repair prompt parity controls.

The fixture is the P43-PRODUCT-07-R2 (TaskExecution 406) workspace after the
accepted Plan's steps 1-2 plus the retained failure envelope. The rendered
prompt is a reconstruction through the production builders; it is not claimed
byte-identical to the provider request.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.services.orchestration.diagnostics.debug_feedback import (
    DebugFeedbackEnvelope,
    bounded_debug_repair_ops_authority_rejection,
    parse_bounded_debug_repair_output_strict,
)
from app.services.orchestration.phases.execution_debug_repair import (
    bounded_debug_repair_command_authority_rejection,
    derive_bounded_debug_repair_generated_test_paths,
)
from app.services.orchestration.phases.execution_local_steps import (
    local_step_commands_are_executable,
)
from app.services.orchestration.prompt_templates import StepResult
from app.tests.test_p43_product06_generated_test_repair_authority import (
    PLAN as P06_PLAN,
    _authority as p06_authority,
    _state as p06_state,
)
from app.services.orchestration.validation.accepted_path_authority import (
    accepted_plan_identity,
)
from types import SimpleNamespace

FIXTURE = (
    Path(__file__).parent / "fixtures" / "p43_capability02_r2_debug_repair_shape.json"
)
GENERATED = "tests/test_pagination_regression.py"
ACCEPTANCE = "tests/test_pagekit_acceptance.py"
EXISTING = "tests/test_paging.py"
SOURCE = "pagekit/paging.py"


def _fixture() -> dict:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    for path, content in data["files"].items():
        assert (
            hashlib.sha256(content.encode("utf-8")).hexdigest() == data["sha256"][path]
        )
    return data


def _workspace(tmp_path: Path, data: dict) -> Path:
    root = tmp_path / "406"
    for path, content in data["files"].items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return root


def _envelope(data: dict, workspace: Path) -> DebugFeedbackEnvelope:
    return DebugFeedbackEnvelope(**data["envelope"], workspace_path=str(workspace))


def _repair_output(path: str, command: str) -> str:
    return json.dumps(
        [
            {
                "title": "Correct the generated regression call",
                "diagnosis": "Scripted diagnosis.",
                "repair_type": "ops_fix",
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": path,
                        "old": "    page = paginate(items, 3, 4)",
                        "new": "    page = paginate(items, 4, 3)",
                    }
                ],
                "verification_command": command,
            }
        ]
    )


def test_one_line_generated_test_fix_admissible_and_r2_command_rejected(tmp_path):
    data = _fixture()
    workspace = _workspace(tmp_path, data)
    envelope = _envelope(data, workspace)
    accepted_step = data["accepted_plan"][1]
    accepted_command = accepted_step["verification"]

    def admitted(command: str) -> bool:
        return local_step_commands_are_executable(
            project_dir=workspace, commands=[command], verification_command=command
        )

    valid = parse_bounded_debug_repair_output_strict(
        _repair_output(GENERATED, accepted_command),
        envelope=envelope,
        source_edit_context=False,
        authorized_generated_test_paths=(GENERATED,),
    )
    assert valid.payload is not None
    assert (
        bounded_debug_repair_command_authority_rejection(
            valid.payload, accepted_step, command_is_admitted=admitted
        )
        is None
    )

    r2_command = data["r2_debug_repair_command"]
    r2_like = parse_bounded_debug_repair_output_strict(
        _repair_output(GENERATED, r2_command),
        envelope=envelope,
        source_edit_context=False,
        authorized_generated_test_paths=(GENERATED,),
    )
    rejection = bounded_debug_repair_command_authority_rejection(
        r2_like.payload, accepted_step, command_is_admitted=admitted
    )
    assert rejection == f"debug_repair_command_not_authorized: {r2_command}"


@pytest.mark.parametrize(
    ("path", "projection"),
    [
        (GENERATED, ()),  # no generated-test authority
        (ACCEPTANCE, (GENERATED,)),  # protected acceptance
        (EXISTING, (GENERATED,)),  # existing baseline test
        ("tests/test_other_generated.py", (GENERATED,)),  # unrelated path
    ],
)
def test_test_paths_outside_the_projection_stay_unauthorized(
    tmp_path, path, projection
):
    data = _fixture()
    workspace = _workspace(tmp_path, data)
    result = parse_bounded_debug_repair_output_strict(
        _repair_output(path, data["accepted_plan"][1]["verification"]),
        envelope=_envelope(data, workspace),
        source_edit_context=False,
        authorized_generated_test_paths=projection,
    )
    assert result.payload is None
    assert result.rejection_reason == "unauthorized_source_path"


def test_legacy_or_cross_execution_provenance_creates_no_projection(tmp_path):
    (tmp_path / "pagekit").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "pagekit" / "paging.py").write_text(
        "def paginate(items):\n    return list(items)\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_pagination_regression.py").write_text(
        "def test_page():\n    assert [8, 9] == [9]\n", encoding="utf-8"
    )
    authority = p06_authority(tmp_path)
    task = SimpleNamespace(workspace_status="isolated", promoted_at=None)
    current = p06_state(tmp_path).execution_results[0]
    legacy = StepResult(
        step_number=1,
        status="failed",
        files_changed=list(current.files_changed),
    )
    for result, execution_id in ((legacy, 404), (current, 405)):
        state = p06_state(tmp_path)
        state.execution_results = [result]
        assert (
            derive_bounded_debug_repair_generated_test_paths(
                accepted_path_authority=authority,
                accepted_plan=P06_PLAN,
                orchestration_state=state,
                current_step_result=result,
                task_execution_id=execution_id,
                task_execution_status="running",
                project_dir=tmp_path,
                task=task,
            )
            == ()
        )
    # Ops authority still requires a grant even when a projection names a path.
    assert (
        bounded_debug_repair_ops_authority_rejection(
            [
                {
                    "op": "replace_in_file",
                    "path": "tests/test_unknown.py",
                    "old": "a",
                    "new": "b",
                }
            ],
            authority=authority,
            project_dir=tmp_path,
            generated_test_paths=("tests/test_unknown.py",),
        )
        == "unauthorized_source_path"
    )
    assert accepted_plan_identity(P06_PLAN)
