"""PHASE36-MAINT GRRC — GR13 repair evidence contract.

REENTRY-13's GR13 repair provider received only the entering canonical source
(``permissions.py``) plus the GR12 observation.  The repair prompt builder's
own internal materialization (``router.py`` lines 1-71) was suppressed from the
prompt but still written to repair metadata, so the retained record implied
the provider had seen ``router.py`` (G1).  Repair metadata now labels every
builder record with whether it reached the provider and records the exact
provider-visible source separately.

These cases also pin that the production GR13 funnel keeps the initial
attempt's observed-path replace affordance (the RTRV G2 reproduction bypassed
``collect_repair_guidance_block``) and that no evidence, path or mutation
authority changed.  No provider is called.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.orchestration.planning.read_only_discovery import (
    execute_discovery_request,
    materialize_observation_source_context,
    parse_discovery_request,
)
from app.services.orchestration.planning.source_materialization import (
    MaterializedSourceFile,
    PlannerSourceMaterialization,
    describe_provider_visible_source,
    materialize_planner_source_context,
)

pytestmark = pytest.mark.usefixtures("small_source_budget")

ROUTER = "app/api/v1/router.py"
PERM = "app/api/v1/endpoints/permissions.py"
TASK = (
    "The public permission routes are registered under a doubled path. "
    "Fix the registration so the endpoints are reachable at their documented "
    "location and keep all other routes unchanged."
)
ENDPOINTS = ["auth", "users", "projects", "tasks", "sessions", "isolation"]
ROUTER_SRC = (
    '"""API v1 router."""\n\nfrom fastapi import APIRouter, Depends\n\n'
    "from app.api.v1.endpoints import isolation, permissions, context\n"
    "from app.dependencies import get_current_active_user\n\n"
    "api_router = APIRouter()\n\n"
    + "".join(
        f"api_router.include_router(\n    {name}.router,\n"
        f'    prefix="/{name}{i}",\n    tags=["{name}"],\n)\n\n'
        for i in range(4)
        for name in ENDPOINTS
    )
    + "api_router.include_router(\n    permissions.router,\n"
    '    prefix="/permissions",\n    tags=["permissions"],\n'
    "    dependencies=[Depends(get_current_active_user)],\n)\n"
)
PERM_SRC = (
    '"""Permission API endpoints."""\n\nfrom fastapi import APIRouter\n\n'
    "router = APIRouter()\n\n\n"
    + "".join(
        f'@router.get("/permissions/r{i}")\nasync def r{i}():\n'
        f'    return {{"i": {i}}}\n\n\n'
        for i in range(120)
    )
)
FABRICATED_OLD = (
    'app.include_router(permissions.router, prefix="/permissions", '
    'tags=["permissions"])'
)
PLAN = [
    {
        "step_number": 1,
        "description": "Remove the doubled permissions prefix",
        "commands": [],
        "verification": f"python -m py_compile {ROUTER}",
        "rollback": None,
        "expected_files": [ROUTER],
        "ops": [
            {
                "op": "replace_in_file",
                "path": ROUTER,
                "old": FABRICATED_OLD,
                "new": "app.include_router(permissions.router)",
            }
        ],
    }
]
SOURCE_HEADER = "## CURRENT SOURCE MATERIALIZATION"
OBSERVATION_HEADER = "## READ-ONLY OBSERVATION"
LEGACY_OFFERED = "Legacy replace_in_file may use exact old/new"
VERBATIM = "Copy old verbatim from text supplied for that path"
UNAVAILABLE = "Legacy replace_in_file is unavailable"


def _workspace(root: Path) -> Path:
    root = root.resolve()
    (root / "app/api/v1/endpoints").mkdir(parents=True)
    (root / ROUTER).write_text(ROUTER_SRC, encoding="utf-8")
    (root / PERM).write_text(PERM_SRC, encoding="utf-8")
    return root


def _entering(root: Path, *, observe: bool = True):
    observation = execute_discovery_request(
        root,
        parse_discovery_request(json.dumps({"action": "read_file", "path": PERM})),
    )
    materialization = materialize_observation_source_context(
        project_dir=root,
        prompt=TASK,
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )
    return (observation if observe else None), materialization


def _builder_file(metadata: dict, path: str) -> dict:
    files = metadata["planner_source_materialization"]["files"]
    return next(item for item in files if item["relative_path"] == path)


# --- G1: builder materialization vs provider-visible evidence ---------------


def _record(path: str, content: str | None, status: str) -> MaterializedSourceFile:
    return MaterializedSourceFile(
        relative_path=path,
        workspace_identity="w",
        content=content,
        content_hash=None,
        version_identity="v1",
        status=status,
        truncated=False,
        source_length=None,
        source_length_chars=None,
        included_prompt_length=0,
        omission_reason=None if content is not None else "maximum_total_source_bytes",
    )


def test_g1_omitted_reduced_and_absent_source_are_not_overstated():
    kept = _record("a.py", "line one\nline two\nline three\n", "existing")
    omitted = _record("b.py", None, "source_omitted_by_explicit_bound")
    materialization = PlannerSourceMaterialization(
        workspace_identity="w", files=(kept, omitted)
    )
    full = materialization.to_prompt_block()

    records = describe_provider_visible_source(full, materialization, origin="t")
    assert [(r["relative_path"], r["provider_visible"]) for r in records] == [
        ("a.py", True),
        ("b.py", False),
    ]
    assert records[1]["suppression_reason"] == (
        "content_not_materialized:maximum_total_source_bytes"
    )

    reduced = full.replace(kept.content, "line two\n")
    (reduced_record, _) = describe_provider_visible_source(
        reduced, materialization, origin="t"
    )
    assert reduced_record["provider_rendering"] == "reduced_excerpt"

    # No source block: the provider-visible set is empty.
    assert not any(
        r["provider_visible"]
        for r in describe_provider_visible_source(
            "## READ-ONLY OBSERVATION\ncontent:\nline one\n",
            materialization,
            origin="t",
        )
    )
    assert describe_provider_visible_source(full, None, origin="t") == []


# --- G2: initial-vs-repair affordance continuity (production funnel) --------
