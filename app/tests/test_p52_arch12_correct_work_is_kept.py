"""P52-ARCH-12: what the workflow around a change must not cost a correct one."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.models import TaskStatus
from app.services.agents.agent_runtime import ExecutionTopology
from app.services.orchestration.diagnostics.debug_feedback import (
    build_debug_feedback_envelope,
)
from app.services.orchestration.execution import baseline_comparison as bc
from app.services.orchestration.phases.planning_correction import correction_problems
from app.services.orchestration.planning.plan_checks import settle_plan_checks
from app.services.orchestration.planning.plan_correction import (
    replace_mismatch_reasons,
)
from app.services.orchestration.validation.validator import ValidatorService
from app.tests import test_p51_life52_baseline_relative as life52

attempt, host = life52.attempt, life52.host
c2_env, no_network = life52.c2_env, life52.no_network
no_local_step_execution = life52.no_local_step_execution
failing_project, fresh_cache = life52.failing_project, life52.fresh_cache

SOURCE_ONLY = [
    {
        "step_number": 1,
        "description": "Change the value",
        "ops": [{"op": "append_file", "path": "stats.py", "content": "X = 1\n"}],
        "commands": [],
        "verification": None,
        "rollback": None,
        "expected_files": ["stats.py"],
    }
]


@pytest.fixture
def contained(monkeypatch):
    monkeypatch.setenv("WORKER_BRIDGE_MODE", "c2b-sandbox")
    monkeypatch.setenv("WORKER_ISOLATION_MODE", "disposable")


@pytest.fixture
def project(tmp_path):
    (tmp_path / "stats.py").write_text("def total(v):\n    return sum(v)\n")
    return tmp_path


def _settle(project, plan=SOURCE_ONLY):
    return settle_plan_checks(
        plan,
        project_dir=project,
        execution_topology=ExecutionTopology.STRUCTURED_ORCHESTRATOR,
    )[0]


def _verdict(project, plan, severity="standard"):
    return ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Add X to stats.py",
        execution_profile="full_lifecycle",
        project_dir=project,
        validation_severity=severity,
    )


# --- Planning -----------------------------------------------------------------


def test_a_source_only_plan_is_given_the_projects_own_tests(contained, project):
    (project / "tests").mkdir()
    (project / "tests/test_stats.py").write_text(
        "from stats import total\n\n\ndef test_total():\n    assert total([1]) == 1\n"
    )
    plan = _settle(project)
    assert plan[0]["ops"] == SOURCE_ONLY[0]["ops"]
    assert "tests/test_stats.py" in str(plan[-1]["commands"])


def test_a_plan_nothing_can_check_is_a_warning_only_where_it_is_held(
    contained, project, monkeypatch
):
    plan = _settle(project)
    assert plan == SOURCE_ONLY
    assert _verdict(project, plan).accepted
    # An operator who asks for the strict level still gets it.
    assert not _verdict(project, plan, "high").accepted
    monkeypatch.delenv("WORKER_BRIDGE_MODE")
    assert not _verdict(project, plan).accepted


def test_an_edit_that_fits_two_places_is_answered_during_planning(project):
    (project / "stats.py").write_text("a = 1\nb = 1\n")

    def plan(*olds):
        ops = [
            {"op": "replace_in_file", "path": "stats.py", "old": old, "new": "= 2"}
            for old in olds
        ]
        return [{"step_number": 1, "ops": ops}]

    def ambiguous(*olds):
        return replace_mismatch_reasons(plan(*olds), project, ambiguous_only=True)

    assert "occurs 2 times" in ambiguous("= 1")[0]
    # The first edit may resolve or hide the second: only what is known counts.
    assert ambiguous("a = 1", "= 1") == []
    assert ambiguous("not there", "= 1") == []


def test_a_named_edit_is_listed_once(project):
    import json

    (project / "stats.py").write_text("a = 1\nb = 1\n")
    plan = [
        {
            "step_number": 1,
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "stats.py",
                    "old": "= 1",
                    "new": "= 2",
                }
            ],
        }
    ]
    reasons = replace_mismatch_reasons(plan, project)
    ctx = SimpleNamespace(orchestration_state=SimpleNamespace(project_dir=project))
    rejected = SimpleNamespace(output_text=json.dumps(plan), reasons=reasons)
    assert correction_problems(ctx, rejected) == reasons


# --- Failures no edit can correct ---------------------------------------------

BEFORE = {"tests/test_plugin.py::test_loads": ("plugin_mod",)}


def _absent(places, *, before=BEFORE, after=BEFORE, task_text="Fix the title"):
    return bc._need_an_absent_module(
        SimpleNamespace(missing_modules=before, failures=dict.fromkeys(before, ())),
        SimpleNamespace(missing_modules=after, failures=dict.fromkeys(after, ())),
        places,
        task_text=task_text,
    )


def test_a_module_neither_state_has_is_not_a_failure_of_the_change(tmp_path):
    assert _absent([tmp_path]) == set(BEFORE)
    # The Task is about the module, or about the test.
    assert not _absent([tmp_path], task_text="Add plugin_mod")
    assert not _absent([tmp_path], task_text="Make test_loads pass")
    # The change caused another missing module, or none was missing before.
    assert not _absent([tmp_path], before={})
    assert not _absent([tmp_path], after={next(iter(BEFORE)): ("other",)})


@pytest.mark.parametrize("path", ["plugin_mod.py", "src/plugin_mod.py", "plugin_mod/x"])
def test_a_module_the_project_has_is_still_a_relevant_failure(tmp_path, path):
    (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / path).write_text("")
    assert not _absent([tmp_path])


def test_an_uninstalled_plugin_costs_no_repair(attempt, failing_project):
    failing_project(
        "\n\ndef test_plugin():\n"
        "    import importlib\n\n"
        '    transfer({"B": []}, ["A", "B"], "A")\n'
        '    importlib.import_module("not_installed_plugin")\n'
    )
    facts = attempt(added=life52.c4.ADDED_TEST)
    assert facts.status is TaskStatus.DONE, facts.error
    assert facts.prompts == []
    behavior = facts.review["task_behavior_verification"]
    assert behavior["failures_before_task"]["tests"] == [
        "tests/test_tally.py::test_plugin"
    ]


# --- One repair for every failure ---------------------------------------------


def test_only_a_refused_verification_is_not_repaired():
    def envelope(**extra):
        return build_debug_feedback_envelope(
            task_execution_id=1,
            task_id=1,
            step_index=1,
            failure_phase="execution",
            stderr="replace_in_file old text not found in a.py",
            **extra,
        )

    assert envelope().failure_class == "unknown"
    assert envelope().eligible_for_debug_repair
    refused = envelope(verification_refusal={"refusal_class": "launcher_refused"})
    assert not refused.eligible_for_debug_repair
