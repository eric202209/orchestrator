"""PHASE36-MAINT-GR12 — Planning repair context continuity.

REENTRY-5's initial Plan saw the permission block only through the advisory
``read_file`` observation (the canonical head window ended before it).  GR2
rejected that Plan's whole-file rewrite, and every repair prompt was then built
without the observation, so the repair could see only the head of the file.

These cases drive the real discovery reader, materializer, initial prompt
builder, validator and ``PlannerService.repair_output``.  Only the provider
seam (``_invoke_repair_prompt``) is replaced; no provider is called.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.tests.test_phase36_maint_gr4_long_file_grounding_continuation import (
    PERMISSION_BLOCK,
    ROUTER,
    TARGET,
)
from app.tests.test_phase36_maint_gr5_planning_visible_narrow_mutation_authority import (
    GR2_CODE,
    _observed,
    _plan,
    _read_observation,
    _replace,
    _validate,
    _workspace,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")

OBSERVATION_HEADER = "## READ-ONLY OBSERVATION"
SOURCE_HEADER = "## CURRENT SOURCE MATERIALIZATION"
DEFECT = 'prefix="/permissions"'
REWRITE_MARKER = "# GR12 regenerated tail marker"
REWRITE = ROUTER.replace(DEFECT + ",\n", "") + REWRITE_MARKER + "\n"


def _fixture(tmp_path: Path):
    root = _workspace(tmp_path)
    observation = _read_observation(root)
    materialization = _observed(root, observation)
    rejected = _plan({"op": "write_file", "path": TARGET, "content": REWRITE})
    verdict = _validate(root, rejected, materialization)
    return root, observation, materialization, rejected, verdict


def _section(prompt: str, header: str) -> str:
    """Text from ``header`` up to the next heading or the rejected-Plan block."""
    start = prompt.index(header)
    ends = [
        index
        for index in (
            prompt.find("\n## ", start + len(header)),
            prompt.find("\nBad:\n", start),
        )
        if index != -1
    ]
    return prompt[start : min(ends)] if ends else prompt[start:]


# --- R1/R2: the initial attempt -------------------------------------------


def test_r2_gr2_rejects_initial_whole_file_rewrite(tmp_path):
    *_, verdict = _fixture(tmp_path)

    assert not verdict.accepted
    assert any(GR2_CODE in str(reason) for reason in verdict.reasons)


# --- R3/R4: continuity across repair 1 and repair 2 ------------------------


# --- R5-R9: provenance, separation, retained context ----------------------


# --- R10-R12: boundedness, absence, supersession --------------------------


# --- R13/R16: authority stays where it was --------------------------------


def test_r16_gr5_narrow_replace_from_observation_is_verified_system_side(
    tmp_path,
):
    root = _workspace(tmp_path)
    observation = _read_observation(root)
    materialization = _observed(root, observation)
    narrow = _plan(_replace())

    accepted = _validate(root, narrow, materialization)
    # The same exact edit becomes stale once the file changes: authorization
    # is the system-side version fence, not the observation that showed it.
    (root / TARGET).write_text(
        ROUTER.replace(PERMISSION_BLOCK, PERMISSION_BLOCK.replace("Approval", "X")),
        encoding="utf-8",
    )
    stale = _validate(root, narrow, materialization)

    assert accepted.accepted
    assert not stale.accepted


# --- REENTRY-5 counterfactual prompt replay ---------------------------------
