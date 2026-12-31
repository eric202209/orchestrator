"""P52-MAINT-22: a known failure is neither published nor forgotten."""

# flake8: noqa: F811
from __future__ import annotations

import pytest

from app.config import settings
from app.models import TaskStatus
from app.services.orchestration.execution import baseline_comparison as bc
from app.services.orchestration.validation.candidate_checks import (
    earlier_failures_record,
)
from app.services.orchestration.validation.validator import _older_failures_together
from app.tests.test_p52_exec06_iterative_executor import (  # noqa: F401
    AREA,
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
from app.tests.test_p52_product21_shared_corrections import OLD_FAILURE, OLDER

ALL = call("run_tests", paths=["tests"])
HEAD = "from shapes.area import area\n\n\n"
SUM = "tests/test_sum.py"
SUM_ID = f"{SUM}::test_sum"
WORKS = f"{HEAD}def test_sum():\n    assert area(3, 4) == 12\n"
# Right for every test that Completion selects by itself, wrong for WORKS.
BAD = "round(width * height) + (width == 3)"
BRACKETS = edit(f"({BAD})", BAD)


@pytest.fixture(autouse=True)
def fresh_cache():
    bc._CACHE.clear()


@pytest.fixture
def project(lab):
    commit(lab, **{SUM: WORKS})
    return lab


def behavior(done):
    return done.review["task_behavior_verification"]


def published(lab):
    return (lab.workspace / "shapes/area.py").read_text() != AREA


# --- A known regression is not published --------------------------------------


@pytest.mark.parametrize("route", ["change-set/accept", "accept", "promote"])
def test_a_known_new_regression_is_refused_on_every_route(project, route):
    project.work(edit(BAD), ALL, DONE)
    done = latest(project)
    assert done.status is TaskStatus.DONE and done.review["held_for_review"]
    assert behavior(done)["new_failures"] == [SUM_ID]
    with project.factory() as db:
        from app.models import TaskExecution

        task_id = db.get(TaskExecution, done.id).task_id
    refused = project.client.post(
        f"/api/v1/tasks/{task_id}/{route}", json={"task_execution_id": done.id}
    )
    assert refused.status_code == 409, refused.text
    assert "publication_verification_unresolved" in refused.text
    assert SUM_ID in refused.text and "Request Changes" in refused.text
    assert not published(project)


def test_the_phone_is_refused_as_well(project, monkeypatch):
    monkeypatch.setattr(settings, "MOBILE_GATEWAY_API_KEY", "phone-key")
    project.work(edit(BAD), ALL, DONE)
    refused = project.client.post(
        f"/api/v1/mobile/tasks/{project.task_id}/review",
        json={"action": "promote", "task_execution_id": latest(project).id},
        headers={"X-OpenClaw-API-Key": "phone-key"},
    )
    assert refused.status_code == 409, refused.text
    assert SUM_ID in refused.text and not published(project)


def test_a_requested_change_of_behavior_is_accepted_with_its_test(project, monkeypatch):
    """The way out: the change includes the test, and the reviewer decides."""

    project.work(edit(BAD), ALL, DONE)
    assert accept(project, latest(project).id).status_code == 409
    _, second = send_back(
        project,
        monkeypatch,
        edit("== 13", "== 12", SUM),
        DONE,
        note="13 is what the Task asks for. Correct the test",
    )
    seen = behavior(second)
    assert "new_failures" not in seen
    assert seen["original_test_versions"]["status"] == "conflict"
    assert seen["earlier_failures"]["pass_now"] == [SUM_ID]
    assert second.review["held_for_review"]
    assert not second.review["publication_eligible"]
    assert accept(project, second.id).status_code == 200
    assert published(project)


def test_older_failures_do_not_prevent_acceptance(lab):
    commit(lab, **{"tests/test_old.py": OLD_FAILURE})
    lab.work(edit(), ALL, DONE)
    done = latest(lab)
    assert behavior(done)["failures_before_task"]["tests"] == [OLDER]
    assert accept(lab, done.id).status_code == 200


def test_a_module_the_sandbox_lacks_is_no_known_regression(project):
    """Whether the change works with it is open; the reviewer is told so."""

    commit(
        project,
        **{"tests/test_uses.py": "def test_uses():\n    import shapes.extra\n"},
    )
    commit(project, **{"shapes/extra.py": "VALUE = 1\n"})
    change = edit("import no_such_package\n", "VALUE = 1\n", "shapes/extra.py")
    project.work(edit(), change, ALL, DONE)
    done = latest(project)
    assert done.status is TaskStatus.DONE, done.error
    seen = behavior(done)
    assert "new_failures" not in seen
    assert seen["tests_without_module"] == {
        "tests": ["tests/test_uses.py::test_uses"],
        "missing": ["no_such_package"],
    }
    assert seen["status"] == "verification_failed"
    assert "the Sandbox does not have no_such_package" in seen["limitation"]
    assert accept(project, latest(project).id).status_code == 200


def test_a_module_the_change_removed_is_a_known_regression(project):
    commit(
        project,
        **{
            "shapes/extra.py": "VALUE = 1\n",
            "tests/test_other.py": "def test_other():\n    import shapes.extra\n",
        },
    )
    gone = edit("import shapes.no_such\n", "VALUE = 1\n", "shapes/extra.py")
    project.work(edit(), gone, ALL, DONE)
    done = latest(project)
    assert behavior(done)["new_failures"] == ["tests/test_other.py::test_other"]
    assert accept(project, done.id).status_code == 409


def test_a_test_that_no_longer_runs_is_shown_and_left_to_the_reviewer(project):
    """A value the Task removes takes its parametrized case along."""

    commit(
        project,
        **{
            "shapes/sizes.py": "SIZES = [1, 2]\n",
            "tests/test_table.py": "import pytest\n\nfrom shapes.sizes import SIZES\n\n\n"
            '@pytest.mark.parametrize("size", SIZES)\n'
            "def test_size(size):\n    assert size\n",
            "tests/test_old.py": OLD_FAILURE,
        },
    )
    project.work(edit(), edit("[1]", "[1, 2]", "shapes/sizes.py"), ALL, DONE)
    done = latest(project)
    assert behavior(done)["tests_no_longer_run"] == [
        "tests/test_table.py::test_size[2]"
    ]
    assert "new_failures" not in behavior(done)
    assert not done.review["publication_eligible"]
    assert accept(project, done.id).status_code == 200


# --- A failure seen earlier is not forgotten ----------------------------------


def test_a_failure_seen_before_a_later_edit_is_checked_again(project):
    project.work(edit(BAD), ALL, BRACKETS, DONE)
    done = latest(project)
    assert behavior(done)["new_failures"] == [SUM_ID]
    assert accept(project, done.id).status_code == 409


def test_a_failure_corrected_in_the_same_attempt_leaves_no_trace(project):
    project.work(edit(BAD), ALL, edit("width * height", BAD), DONE)
    done = latest(project)
    assert "new_failures" not in behavior(done)
    assert behavior(done)["status"] != "verification_failed"
    assert accept(project, done.id).status_code == 200


def test_a_continuation_runs_the_earlier_failures_again(project, monkeypatch):
    project.work(edit(BAD), ALL, DONE)
    first, second = send_back(project, monkeypatch, BRACKETS, DONE, note="Brackets")
    seen = behavior(second)
    assert seen["new_failures"] == [SUM_ID]
    assert seen["status"] == "verification_failed"
    record = seen["earlier_failures"]
    assert record["still_fail"] == [SUM_ID] and not record["not_known"]
    (source,) = record["attempts"]
    assert source["task_execution_id"] == first.id
    assert (
        source["candidate_identity"]
        == first.review["candidate_validation"]["candidate_identity"]
        != second.review["candidate_validation"]["candidate_identity"]
    )
    assert f"{SUM_ID} (attempt {first.id})" in seen["limitation"]
    assert accept(project, second.id).status_code == 409


def test_a_corrected_failure_is_reported_as_run_again(project, monkeypatch):
    project.work(edit(BAD), ALL, DONE)
    fix = edit("width * height", BAD)
    _, second = send_back(project, monkeypatch, fix, DONE, note="Exact")
    seen = behavior(second)
    assert seen["earlier_failures"]["pass_now"] == [SUM_ID]
    assert "new_failures" not in seen
    assert "earlier attempt" not in (seen["limitation"] or "")
    assert accept(project, second.id).status_code == 200


def test_an_earlier_failure_without_a_result_stays_open(project, monkeypatch):
    """Not run is neither passed nor failed: said, and not refused."""

    from app.services.orchestration.validation import candidate_checks

    project.work(edit(BAD), ALL, DONE)
    monkeypatch.setattr(
        candidate_checks,
        "_observe_earlier_failures",
        lambda _root, earlier, _run: (earlier_failures_record(earlier), {}),
    )
    first, second = send_back(project, monkeypatch, BRACKETS, DONE, note="Brackets")
    seen = behavior(second)
    assert seen["earlier_failures"]["not_known"] == [SUM_ID]
    assert "gave no result on this change" in seen["limitation"]
    assert second.review["verification_insufficient"] is True
    assert not second.review["publication_eligible"]


def test_an_exhausted_continuation_passes_the_failure_on(project, monkeypatch):
    """Attempt 2 ends early and never ran it; attempt 3 still knows it."""

    project.work(edit(BAD), ALL, DONE)
    first = latest(project)
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 1)
    _, second = send_back(project, monkeypatch, BRACKETS, note="Brackets")
    assert second.status is TaskStatus.FAILED
    assert behavior(second)["earlier_failures"]["not_known"] == [SUM_ID]
    monkeypatch.setattr(settings, "ITERATIVE_EXECUTOR_MAX_REQUESTS", 16)
    _, third = send_back(project, monkeypatch, DONE, note="Finish it as it is")
    assert third.status is TaskStatus.DONE, third.error
    seen = behavior(third)
    assert seen["new_failures"] == [SUM_ID]
    attempts = [
        item["task_execution_id"] for item in seen["earlier_failures"]["attempts"]
    ]
    assert attempts == [first.id]
    assert accept(project, third.id).status_code == 409


def test_older_failures_are_named_again_after_a_continuation(lab, monkeypatch):
    """PRODUCT-21: they were missing when the model ran no tests."""

    commit(lab, **{"tests/test_old.py": OLD_FAILURE})
    lab.work(edit(), ALL, DONE)
    _, second = send_back(
        lab, monkeypatch, edit("height * width", "width * height"), DONE, note="Swap"
    )
    seen = behavior(second)
    assert seen["failures_before_task"]["tests"] == [OLDER]
    assert seen["earlier_failures"]["still_fail"] == [OLDER]
    assert "new_failures" not in seen
    assert accept(lab, second.id).status_code == 200


def test_an_attempt_started_anew_continues_nothing(project, monkeypatch):
    """Its change does not come from the earlier one, nor do its results."""

    from app.services.agents.providers import openai_chat_adapter
    from app.tests.test_p52_exec06_iterative_executor import Model

    project.work(edit(BAD), ALL, DONE)
    first = latest(project)
    project.model = Model(edit(), DONE)
    client = project.model.client
    monkeypatch.setattr(openai_chat_adapter.httpx, "AsyncClient", client)
    started = project.client.post(
        f"/api/v1/tasks/{project.task_id}/retry",
        json={"session_id": project.session_id},
    )
    assert started.status_code == 200, started.text
    second = latest(project)
    assert second.id != first.id and second.status is TaskStatus.DONE, second.error
    assert "earlier_failures" not in behavior(second)


def test_a_narrower_comparison_does_not_hide_the_wider_one():
    wide = {"count": 30, "tests": ["a::1", "b::1", "b::2"], "missing": ["fixture f"]}
    narrow = {"count": 1, "tests": ["b::1"], "may_be_affected": ["b::1"]}
    assert _older_failures_together(wide, narrow, {"b::2"}) == {
        "count": 29,
        "tests": ["a::1", "b::1"],
        "missing": ["fixture f"],
        "may_be_affected": ["b::1"],
    }
    assert _older_failures_together(None, narrow, set()) is narrow


# --- An attempt keeps its workflow --------------------------------------------


def test_a_changed_preference_does_not_relabel_the_last_attempt(lab, monkeypatch):
    lab.work(edit(), DONE)
    url = f"/api/v1/tasks/{lab.task_id}"
    changed = lab.client.put(url, json={"coding_workflow": "plan"})
    assert changed.status_code == 200, changed.text
    shown = lab.client.get(url).json()
    assert shown["coding_workflow"] == "plan"
    assert shown["latest_attempt"]["coding_workflow"] == "iterative"
