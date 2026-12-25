"""P47-CORE-15 provider-free regression seams.

These tests exercise the production Discovery, shared structural outline and
retry-policy owners without a provider, queue, database or Runtime Workspace.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.services.orchestration.planning.change_prompt import (
    render_observation_for_change,
)
from app.services.orchestration.planning import read_only_discovery as rod
from app.services.orchestration.planning.read_only_discovery import (
    assess_discovery_recovery_admission,
    execute_discovery_request,
    materialize_observation_source_context,
    parse_discovery_request,
)
from app.services.orchestration.planning.source_materialization import (
    materialize_planner_source_context,
)


def _large_python_workspace(root: Path) -> Path:
    package = root / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    methods = "".join(
        f"    def member_{index}(self, value):\n"
        f"        marker = {index}\n"
        "        return value + marker\n\n"
        for index in range(90)
    )
    (package / "large.py").write_text(
        "class Large:\n" + methods,
        encoding="utf-8",
    )
    return root


def test_large_read_file_retains_bounded_structural_facts(tmp_path):
    root = _large_python_workspace(tmp_path)
    observation = execute_discovery_request(
        root,
        parse_discovery_request(
            json.dumps({"action": "read_file", "path": "pkg/large.py"})
        ),
    )

    assert observation.truncated is True
    assert observation.structural_outline
    assert "Large.member_40" in observation.structural_outline
    rendered = render_observation_for_change(observation, None)
    assert rendered.startswith("## ALSO IN THE PROJECT")
    assert "Large.member_30" in rendered


def test_truncated_read_file_keeps_the_remaining_investigation_opportunity(tmp_path):
    root = _large_python_workspace(tmp_path)
    observation = execute_discovery_request(
        root,
        parse_discovery_request(
            json.dumps({"action": "read_file", "path": "pkg/large.py"})
        ),
    )
    materialization = materialize_observation_source_context(
        project_dir=root,
        prompt="Fix the implementation behavior in the package.",
        planner_contract=None,
        observation=observation,
        materialize=materialize_planner_source_context,
        source_cache={},
    )

    decision = assess_discovery_recovery_admission(
        prompt="Fix the implementation behavior in the package.",
        observation=observation,
        materialization=materialization,
    )

    assert decision.status == rod.DISCOVERY_ADMISSION_REQUIRED
    assert decision.reason == "partial_source_shown"
    recovery = rod._recovery_prompt_context(observation, decision)
    assert "bounded_structural_outline" in recovery
    assert "Large.member_0" in recovery
