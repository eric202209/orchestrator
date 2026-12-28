"""Planning requests wait for their own model server only, and only when needed."""

import asyncio
import multiprocessing
import os
import signal
import time
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.orchestration.planning import planner as planner_module
from app.services.orchestration.planning.planner import PlannerService

ONE = "http://one.example:8000/v1"
FORK = multiprocessing.get_context("fork")


@pytest.fixture(autouse=True)
def _own_lock_files(tmp_path, monkeypatch):
    monkeypatch.setattr(
        planner_module, "OPENCLAW_PLANNING_LOCK_PATH", tmp_path / "planning.lock"
    )
    monkeypatch.setattr(planner_module, "OPENCLAW_PLANNING_LOCK_POLL_SECONDS", 0.01)


def _allow(monkeypatch, number):
    monkeypatch.setattr(
        planner_module.settings, "PLANNING_MAX_PARALLEL_REQUESTS", number
    )


def _most_at_once(runtimes, seconds=0.1):
    active = most = 0

    async def request(runtime):
        nonlocal active, most
        async with PlannerService._openclaw_planning_lock_async(runtime):
            active += 1
            most = max(most, active)
            await asyncio.sleep(seconds)
            active -= 1

    async def together():
        await asyncio.gather(*(request(runtime) for runtime in runtimes))

    asyncio.run(together())
    return most


def _server(url):
    return SimpleNamespace(_base_url=url)


def test_a_server_of_unknown_capacity_gets_one_request_at_a_time():
    assert Settings.model_fields["PLANNING_MAX_PARALLEL_REQUESTS"].default == 1
    assert _most_at_once([_server(ONE)] * 3) == 1


@pytest.mark.parametrize("declared, expected", [(2, 2), (4, 3)])
def test_a_server_gets_as_many_requests_as_declared(monkeypatch, declared, expected):
    _allow(monkeypatch, declared)
    assert _most_at_once([_server(ONE)] * 3) == expected


def test_independent_servers_do_not_wait_for_each_other():
    assert _most_at_once([_server(ONE), _server("https://two.example/v1")]) == 2


def test_two_addresses_of_this_machine_are_one_server():
    assert (
        _most_at_once(
            [_server("http://localhost:11434"), _server("http://127.0.0.1:8001/v1")]
        )
        == 1
    )


def test_openclaw_and_unknown_runtimes_keep_the_one_shared_lock(monkeypatch):
    _allow(monkeypatch, 4)
    assert _most_at_once([SimpleNamespace(), _server(""), None]) == 1


@pytest.mark.parametrize("value", [0, -1, 65])
def test_a_senseless_number_is_refused(value):
    with pytest.raises(ValidationError):
        Settings(PLANNING_MAX_PARALLEL_REQUESTS=value)


def test_a_moving_queue_does_not_time_out_but_a_stuck_one_does(monkeypatch):
    monkeypatch.setattr(
        planner_module, "OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS", 0.5
    )
    # The last of five waits 1.2 s, never more than 0.3 s for one turn.
    assert _most_at_once([_server(ONE)] * 5, seconds=0.3) == 1
    with pytest.raises(TimeoutError, match="planning lock wait timed out") as raised:
        _most_at_once([_server(ONE)] * 2, seconds=1.0)
    diagnostics = raised.value.runtime_diagnostics
    assert diagnostics["timeout_boundary"] == "planning_lock_wait"


def _hold(ready, seconds):
    async def hold():
        async with PlannerService._openclaw_planning_lock_async(_server(ONE)):
            ready.set()
            await asyncio.sleep(seconds)

    asyncio.run(hold())


@pytest.mark.parametrize("ended_by", [signal.SIGTERM, signal.SIGKILL])
def test_an_ended_worker_leaves_no_place_taken(ended_by):
    ready = FORK.Event()
    worker = FORK.Process(target=_hold, args=(ready, 60))
    worker.start()
    try:
        assert ready.wait(20)
        waiting = FORK.Process(target=_hold, args=(FORK.Event(), 60))
        waiting.start()
        time.sleep(0.1)
        os.kill(waiting.pid, ended_by)
        waiting.join(20)
        assert waiting.exitcode == -ended_by
    finally:
        os.kill(worker.pid, ended_by)
        worker.join(20)
    started = time.monotonic()
    assert _most_at_once([_server(ONE)], seconds=0) == 1
    assert time.monotonic() - started < 5


def test_waiting_is_not_charged_to_the_correction_request(monkeypatch):
    """The correction may take 0.4 s; another Task plans for 0.8 s before it."""

    sent = []

    class Runtime:
        _base_url = ONE
        db = None

        async def invoke_prompt(self, prompt, **kwargs):
            sent.append(kwargs["timeout_seconds"])
            await asyncio.sleep(answer_seconds)
            return {"output": "[]"}

    monkeypatch.setattr(
        PlannerService,
        "_effective_planning_repair_timeout",
        staticmethod(lambda _timeout: 0.4),
    )
    ready = FORK.Event()
    other = FORK.Process(target=_hold, args=(ready, 0.8))
    other.start()
    try:
        assert ready.wait(20)
        answer_seconds = 0
        result = PlannerService.request_correction(
            runtime_service=Runtime(), prompt="fix", timeout_seconds=240
        )
        assert result["output"] == "[]"
        assert result["_planning_lock_diagnostics"]["planning_lock_wait_seconds"] > 0.4
    finally:
        other.join(20)
    # Its own time is still limited.
    answer_seconds = 5
    with pytest.raises(TimeoutError):
        PlannerService.request_correction(
            runtime_service=Runtime(), prompt="fix", timeout_seconds=240
        )
    assert sent == [0.4, 0.4]
