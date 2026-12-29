"""Requests wait for their own model server only, and only when needed."""

import asyncio
import multiprocessing
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.services.agents import request_places
from app.services.agents.providers.ollama_adapter import OllamaRuntime
from app.services.agents.providers.openai_adapter import OpenAIResponsesRuntime
from app.services.agents.providers.openai_chat_adapter import (
    OpenAIChatCompletionsRuntime,
)
from app.services.agents.request_places import blocking_request_place
from app.services.orchestration.planning.planner import PlannerService

ONE = "http://one.example:8000/v1"
FORK = multiprocessing.get_context("fork")


@pytest.fixture(autouse=True)
def _undeclared_capacity(monkeypatch):
    monkeypatch.setattr(request_places.settings, "PLANNING_MAX_PARALLEL_REQUESTS", 1)
    monkeypatch.setattr(request_places, "OPENCLAW_PLANNING_LOCK_POLL_SECONDS", 0.01)


def _allow(monkeypatch, number):
    monkeypatch.setattr(
        request_places.settings, "PLANNING_MAX_PARALLEL_REQUESTS", number
    )


def _most_at_once(runtimes, seconds=0.1):
    active = most = 0

    async def request(runtime):
        nonlocal active, most
        async with PlannerService._request_place(runtime):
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


def _default_places(tmp_path, code):
    return subprocess.run(
        [sys.executable, "-c", code],
        env={
            **{
                key: value
                for key, value in os.environ.items()
                if key != "ORCHESTRATOR_OPENCLAW_PLANNING_LOCK"
            },
            "TMPDIR": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )


TAKE_ONE_PLACE = (
    "import asyncio\n"
    "from app.services.agents.request_places import request_place\n"
    "async def take():\n"
    "    async with request_place('http://one.example/v1') as place:\n"
    "        print(place['planning_lock_path'])\n"
    "asyncio.run(take())\n"
)


def test_other_accounts_cannot_reach_the_lock_files(tmp_path):
    result = _default_places(tmp_path, TAKE_ONE_PLACE)

    assert result.returncode == 0, result.stderr
    directory = Path(result.stdout.strip()).parent
    assert directory == tmp_path / f"orchestrator-request-places-{os.getuid()}"
    assert directory.stat().st_mode & 0o777 == 0o700


def test_a_directory_open_to_other_accounts_is_refused(tmp_path):
    directory = tmp_path / f"orchestrator-request-places-{os.getuid()}"
    directory.mkdir()
    directory.chmod(0o777)

    result = _default_places(tmp_path, TAKE_ONE_PLACE)

    assert result.returncode != 0
    assert "ORCHESTRATOR_OPENCLAW_PLANNING_LOCK" in result.stderr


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
        request_places, "OPENCLAW_PLANNING_LOCK_ACQUIRE_TIMEOUT_SECONDS", 0.5
    )
    monkeypatch.setattr(
        request_places.settings, "WORKFLOW_BUDGET_MAX_DURATION_SECONDS", 60
    )
    # The last of five waits 1.2 s, never more than 0.3 s for one turn.
    assert _most_at_once([_server(ONE)] * 5, seconds=0.3) == 1
    with pytest.raises(TimeoutError, match="planning lock wait timed out") as raised:
        _most_at_once([_server(ONE)] * 2, seconds=1.0)
    diagnostics = raised.value.runtime_diagnostics
    assert diagnostics["timeout_boundary"] == "planning_lock_wait"


def _hold(ready, seconds):
    async def hold():
        async with PlannerService._request_place(_server(ONE)):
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


URL = f"{ONE}/chat/completions"


class _Provider:
    """Answers any adapter and counts the requests it has at the same time."""

    def __init__(self, monkeypatch, seconds=0.05):
        self.active = self.most = 0
        self.asked = []
        provider = self

        class Client:
            def __init__(self, *_args, **kwargs):
                self.timeout = kwargs.get("timeout")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

            async def post(self, url, **_kwargs):
                provider.asked.append(url)
                provider.active += 1
                provider.most = max(provider.most, provider.active)
                try:
                    await asyncio.sleep(seconds)
                finally:
                    provider.active -= 1
                body = {
                    "id": "1",
                    "output_text": "[]",
                    "choices": [
                        {"message": {"content": "[]"}, "finish_reason": "stop"}
                    ],
                }
                return httpx.Response(
                    200, json=body, request=httpx.Request("POST", url)
                )

        monkeypatch.setattr(httpx, "AsyncClient", Client)


@pytest.fixture
def one_server(monkeypatch):
    for name in (
        "OLLAMA_BASE_URL",
        "OPENAI_BASE_URL",
        "OPENAI_CHAT_COMPLETIONS_BASE_URL",
        "PLANNING_DIRECT_BASE_URL",
        "PLANNING_REPAIR_BASE_URL",
        "DEBUG_REPAIR_BASE_URL",
    ):
        monkeypatch.setattr(request_places.settings, name, ONE)
    monkeypatch.setattr(request_places.settings, "OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(request_places.settings, "LOW_RESOURCE_SINGLE_MODEL", False)
    monkeypatch.setattr(
        request_places.settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False
    )


def _together(*requests):
    async def run():
        return await asyncio.gather(*requests)

    return asyncio.run(run())


@pytest.mark.parametrize(
    "adapter", [OpenAIChatCompletionsRuntime, OllamaRuntime, OpenAIResponsesRuntime]
)
@pytest.mark.parametrize("declared", [1, 2])
def test_every_adapter_request_beside_planning_takes_a_place(
    one_server, monkeypatch, db_session, adapter, declared
):
    """Debug Repair, the evaluator and the summary call the adapters directly."""
    _allow(monkeypatch, declared)
    provider = _Provider(monkeypatch)
    planning, repair = (adapter(db_session, session_id=None) for _ in range(2))
    _together(
        PlannerService._execute_task_with_planning_lock(
            planning, "plan" * 5000, timeout_seconds=30
        ),
        repair.invoke_prompt("repair", timeout_seconds=30),
        repair.invoke_prompt("summary", timeout_seconds=30),
    )
    assert len(provider.asked) == 3
    assert provider.most == declared


def test_waiting_is_not_charged_to_any_adapter_request(
    one_server, monkeypatch, db_session
):
    provider = _Provider(monkeypatch, seconds=0.7)
    runtime = OpenAIChatCompletionsRuntime(db_session, session_id=None)
    # Each may take one second; the third starts after 1.4 seconds.
    results = _together(
        *(runtime.invoke_prompt("fix", timeout_seconds=1) for _ in range(3))
    )
    assert [result["status"] for result in results] == ["completed"] * 3
    assert provider.most == 1


def test_an_adapter_waits_for_the_server_it_really_asks(
    one_server, monkeypatch, db_session
):
    """Ollama's own address differs from the one of a configured repair server."""
    from app.services.agents.runtime_invocation import RuntimeInvocationOptions

    monkeypatch.setattr(
        request_places.settings, "OLLAMA_BASE_URL", "http://two.example:11434"
    )
    provider = _Provider(monkeypatch)
    repair = OllamaRuntime(db_session, session_id=None)
    repair.backend_role = "debug_repair"
    planning = OpenAIChatCompletionsRuntime(db_session, session_id=None)
    _together(
        repair.invoke_prompt(
            "fix", invocation_options=RuntimeInvocationOptions(timeout_seconds=30)
        ),
        planning.invoke_prompt("plan", timeout_seconds=30),
    )
    assert provider.asked == [URL, URL]
    assert provider.most == 1


def test_a_correction_waits_for_no_server_that_it_does_not_ask(
    one_server, monkeypatch, db_session
):
    """Ollama's own server is busy; the correction goes to the repair server."""
    monkeypatch.setattr(
        request_places.settings, "OLLAMA_BASE_URL", "http://two.example:11434"
    )
    monkeypatch.setattr(request_places.settings, "REPAIR_BACKEND", "direct_ollama")
    monkeypatch.setattr(request_places.settings, "OLLAMA_AGENT_MODEL", "model")
    monkeypatch.setattr(request_places.settings, "PLANNING_REPAIR_MODEL", "model")
    monkeypatch.setattr(
        request_places.settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 32_768
    )
    monkeypatch.setattr(request_places.settings, "OLLAMA_NUM_CTX", 32_768)
    monkeypatch.setattr(
        PlannerService,
        "_effective_planning_repair_timeout",
        staticmethod(lambda _timeout: 5),
    )
    provider = _Provider(monkeypatch)
    busy = request_places._Turn("two.example", None)
    assert busy.wait_seconds() is None
    try:
        result = PlannerService.request_correction(
            runtime_service=SimpleNamespace(db=db_session),
            prompt="fix",
            timeout_seconds=5,
        )
    finally:
        busy.release()
    assert result["output"] == "[]"
    assert provider.asked == [URL]


def test_the_direct_planning_route_takes_a_place(one_server, monkeypatch, db_session):
    provider = _Provider(monkeypatch)
    monkeypatch.setattr(request_places.settings, "PLANNING_REPAIR_ENABLED", True)
    monkeypatch.setattr(request_places.settings, "PLANNING_REPAIR_MODEL", "model")
    runtime = SimpleNamespace(
        db=db_session, get_backend_metadata=lambda: {"backend": "local_openclaw"}
    )
    other = OpenAIChatCompletionsRuntime(db_session, session_id=None)
    planned, _ = _together(
        PlannerService._execute_task_with_planning_lock(
            runtime, "plan", timeout_seconds=30
        ),
        other.invoke_prompt("repair", timeout_seconds=30),
    )
    assert planned["planning_direct"] is True
    assert provider.asked == [URL, URL]
    assert provider.most == 1


def test_a_failed_or_cancelled_request_frees_its_place(monkeypatch):
    async def run():
        async def request(seconds=0.0, error=None):
            async with request_places.request_place(ONE):
                await asyncio.sleep(seconds)
                if error:
                    raise error

        with pytest.raises(ValueError):
            await request(error=ValueError("provider failed"))
        holding = asyncio.create_task(request(60))
        await asyncio.sleep(0.05)
        waiting = asyncio.create_task(request(60))
        await asyncio.sleep(0.05)
        for task in (waiting, holding):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.wait_for(request(), 5)

    asyncio.run(run())


def test_a_moving_queue_does_not_hide_a_starved_request(monkeypatch):
    """Others get their turn all the time; this one never does."""
    monkeypatch.setattr(
        request_places.settings, "WORKFLOW_BUDGET_MAX_DURATION_SECONDS", 1
    )
    ready = FORK.Event()
    holder = FORK.Process(target=_hold, args=(ready, 60))
    holder.start()
    try:
        assert ready.wait(20)
        lock = request_places._paths("one.example")[0]

        async def starve():
            async def others_get_their_turn():
                while True:
                    os.utime(lock)
                    await asyncio.sleep(0.02)

            others = asyncio.create_task(others_get_their_turn())
            try:
                async with request_places.request_place(ONE):
                    pass
            finally:
                others.cancel()

        started = time.monotonic()
        with pytest.raises(TimeoutError) as raised:
            asyncio.run(starve())
        assert 0.9 < time.monotonic() - started < 5
        diagnostics = raised.value.runtime_diagnostics
        assert diagnostics["timeout_boundary"] == "planning_lock_wait"
        assert diagnostics["planning_lock_acquire_timeout_seconds"] == 1
    finally:
        holder.kill()
        holder.join(20)


def test_a_synchronous_client_waits_too_and_can_be_cancelled(monkeypatch):
    ready = FORK.Event()
    other = FORK.Process(target=_hold, args=(ready, 0.5))
    other.start()
    try:
        assert ready.wait(20)

        def cancelled():
            raise RuntimeError("cancelled")

        with pytest.raises(RuntimeError, match="cancelled"):
            with blocking_request_place(ONE, still_wanted=cancelled):
                pytest.fail("the place was taken")
        with blocking_request_place(ONE, still_wanted=lambda: None) as place:
            assert place["planning_lock_wait_seconds"] > 0.2
            # A request made on behalf of the holder does not wait for it.
            assert _most_at_once([_server(ONE)], seconds=0) == 1
    finally:
        other.join(20)
