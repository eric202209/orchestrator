"""P52-MAINT-23: a shortened or incomplete record of failures misleads nobody."""

# flake8: noqa: F811
from __future__ import annotations

import pytest

from app.models import TaskStatus
from app.services.orchestration.execution import baseline_comparison as bc
from app.tests.test_p52_exec06_iterative_executor import (  # noqa: F401
    DONE,
    call,
    db_session_factory,
    edit,
    lab,
    world,
)
from app.tests.test_p52_exec17_iterative_capabilities import (
    accept,
    commit,
    latest,
    send_back,
)
from app.tests.test_p52_maint22_product_integrity import (
    ALL,
    BAD,
    HEAD,
    SUM,
    WORKS,
    behavior,
    fresh_cache,
    published,
)

# Twenty-five failures sort before the one of ``SUM``, so a record of the first
# twenty does not name it.
MANY = "tests/test_many.py"
MANY_WORK = (
    f"import pytest\n{HEAD}@pytest.mark.parametrize('n', range(25))\n"
    "def test_many(n):\n    assert area(3, 4) == 12\n"
)


@pytest.fixture
def crowded(lab):
    commit(lab, **{MANY: MANY_WORK, SUM: WORKS})
    return lab


def test_the_whole_number_of_new_failures_is_told(crowded):
    crowded.work(edit(BAD), ALL, DONE)
    done = latest(crowded)
    seen = behavior(done)
    assert len(seen["new_failures"]) == 20 and seen["not_named"]["new_failures"] == 6
    refused = accept(crowded, done.id)
    assert refused.status_code == 409 and ": 26 test(s) fail" in refused.text


def test_a_failure_the_record_does_not_name_is_found_again(crowded, monkeypatch):
    """The named file is settled, the other one is not."""

    crowded.work(edit(BAD), ALL, DONE)
    assert SUM not in " ".join(behavior(latest(crowded))["new_failures"])
    _, second = send_back(
        crowded,
        monkeypatch,
        edit("== 13", "== 12", MANY),
        DONE,
        note="Correct the test of many",
    )
    seen = behavior(second)
    assert seen["new_failures"] == [f"{SUM}::test_sum"]
    assert seen["earlier_failures"]["unnamed"]["run_again"] is True
    assert accept(crowded, second.id).status_code == 409
    assert not published(crowded)


def test_a_complete_record_needs_no_note(lab):
    commit(lab, **{SUM: WORKS})
    lab.work(edit(BAD), ALL, DONE)
    seen = behavior(latest(lab))
    assert seen["new_failures"] == [f"{SUM}::test_sum"]
    assert not {"not_named", "failing_files", "incomplete_run"} & set(seen)


# --- A run on the change that has no result -----------------------------------

ENDS = "width * height + (width == 3 and __import__('os')._exit(3))"


def _stopped_by(monkeypatch, word):
    """The Launcher ends a run at its limit when a file holds ``word``."""

    from app.services.orchestration.execution import sandbox_gateway as gateway

    real = gateway.run_contained_tool

    def run(context, tool, args, place, seconds, **options):
        # Completion's own, narrower selection is fast enough.
        if "tests" in args and word in (place / "shapes/area.py").read_text():
            return None, (
                "=== FAILURES ===\n____ test_sum ____\n"
                "tests/test_sum.py:5: in test_sum\n"
            )
        return real(context, tool, args, place, seconds, **options)

    monkeypatch.setattr(gateway, "run_contained_tool", run)
    from app.services.orchestration.execution import iterative_executor

    monkeypatch.setattr(iterative_executor, "run_contained_tool", run)


def test_a_crash_is_no_named_regression_and_no_pass(lab):
    commit(lab, **{SUM: WORKS})
    lab.work(edit(ENDS), ALL, DONE)
    done = latest(lab)
    seen = behavior(done)
    assert done.status is TaskStatus.DONE and done.review["held_for_review"]
    assert done.review["verification_insufficient"]
    assert not done.review["publication_eligible"]
    assert seen["status"] == "verification_failed" and "new_failures" not in seen
    assert seen["incomplete_run"] == {
        "how": "ended",
        "running": "",
        "original_passes": True,
    }
    assert "Whether the change is the cause is not known" in seen["limitation"]


def test_a_time_limit_names_the_running_test_and_no_cause(lab, monkeypatch):
    commit(lab, **{SUM: WORKS})
    _stopped_by(monkeypatch, "round(width * height) +")
    lab.work(edit(BAD), ALL, DONE)
    done = latest(lab)
    seen = behavior(done)
    assert seen["incomplete_run"]["how"] == "time_limit"
    assert seen["incomplete_run"]["running"] == f"{SUM}::test_sum"
    assert "new_failures" not in seen and "own_failing_tests" not in seen
    assert not done.review["publication_eligible"]


def test_a_continuation_runs_what_had_no_result_again(lab, monkeypatch):
    """It runs no test itself, and the crash became a plain failure."""

    commit(lab, **{SUM: WORKS})
    lab.work(edit(ENDS), ALL, DONE)
    _, second = send_back(
        lab, monkeypatch, edit(BAD, ENDS), DONE, note="It ends the process"
    )
    seen = behavior(second)
    assert seen["new_failures"] == [f"{SUM}::test_sum"]
    assert seen["earlier_failures"]["unnamed"] == {
        "files": ["tests"],
        "run_again": True,
    }
    assert accept(lab, second.id).status_code == 409


def test_an_endless_original_says_nothing_about_the_change():
    record = bc.BaselineComparison("no_comparable_baseline").to_dict()
    assert "incomplete_run" not in bc.comparison_evidence(record)


def test_records_from_before_these_fields_stay_readable():
    old = {
        "relation": "changed_failures",
        "no_regression": False,
        "failure_count": 0,
        "failures": [],
        "new": [["tests/a.py", "test_a", ""]],
    }
    assert bc.comparison_evidence(old) == {"new_failures": ["tests/a.py::test_a"]}


# --- One refusal for every interface ------------------------------------------


def test_every_interface_shows_the_refusal_that_accept_gives(lab, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "MOBILE_GATEWAY_API_KEY", "phone-key")
    headers = {"X-OpenClaw-API-Key": "phone-key"}
    commit(lab, **{SUM: WORKS})

    def shown():
        with lab.factory() as db:
            from app.models import Project

            project = db.query(Project).one().id
        overview = lab.client.get(f"/api/v1/projects/{project}/workspace-overview")
        return {
            lab.client.get(url, headers=headers).json()["acceptance_refusal"]
            for url in (
                f"/api/v1/tasks/{lab.task_id}/change-set",
                f"/api/v1/mobile/tasks/{lab.task_id}/change-set",
            )
        } | {
            item["acceptance_refusal"]
            for item in overview.json()["pending_change_sets"]
        }

    lab.work(edit(BAD), ALL, DONE)
    (refusal,) = shown()
    refused = accept(lab, latest(lab).id)
    assert refused.status_code == 409 and refusal in refused.json()["detail"]
    _, second = send_back(
        lab, monkeypatch, edit("width * height", BAD), ALL, DONE, note="Correct it"
    )
    assert shown() == {None}
    assert accept(lab, second.id).status_code == 200
