"""P44-EVAL-01-R1 Package C: shared relay envelope and request accounting.

The real relay logic over loopback against a local stub upstream only; no
provider is contacted. Covers the selectable call ceiling, reservation-based
completion-token admission (remaining-budget rewrite, reconciliation, missing
usage, timeout, interruption, upstream error), concurrent reservation safety,
admission closure, durable forward evidence, unresolved-exchange reporting
and the unchanged historical defaults.
"""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from scripts.maintenance import p43_c2_provider_relay as relay_module

MODEL = "qwen-local"


class _Upstream:
    """Stub provider; ``mode`` and ``completion_tokens`` select the reply."""

    def __init__(self):
        self.bodies: list[dict] = []
        self.mode = "ok"
        self.completion_tokens: int | None = 10
        self.release = threading.Event()
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args):
                pass

            def _reply(self, status, body):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                upstream.bodies.append(json.loads(body))
                mode = upstream.mode
                if mode in {"ok", "no_usage"}:
                    answer = {
                        "model": MODEL,
                        "choices": [{"message": {"role": "assistant", "content": "x"}}],
                    }
                    if mode == "ok":
                        answer["usage"] = {
                            "prompt_tokens": 7,
                            "completion_tokens": upstream.completion_tokens,
                        }
                    return self._reply(200, json.dumps(answer).encode())
                if mode == "error":
                    return self._reply(500, b'{"error": "boom"}')
                if mode == "slow":
                    time.sleep(3)
                    return self._reply(200, b"{}")
                if mode == "hold":
                    upstream.release.wait(10)
                    return self._reply(500, b"{}")
                if mode == "disconnect":
                    self.connection.shutdown(socket.SHUT_RDWR)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


class _Harness:
    def __init__(self, tmp_path: Path, upstream: _Upstream, **policy):
        self.state = tmp_path / "relay-state"
        self.state.mkdir()
        self.ctl = tmp_path / "relay-ctl"
        self.ctl.mkdir()
        self.relay = relay_module.Relay(
            upstream=upstream.url,
            model=MODEL,
            state_dir=self.state,
            deadline_file=self.ctl / "deadline",
            **policy,
        )
        self.server = relay_module.build_server(self.relay, ("127.0.0.1", 0))
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def arm(self, seconds: int = 1800) -> None:
        (self.ctl / "deadline").write_text(f"{int(time.time()) + seconds}\n")

    def close_admission(self) -> None:
        (self.ctl / "deadline.closed").write_text("closed\n")

    def chat(self, **extra):
        body = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
        body.update(extra)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        connection.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, json.loads(data or b"{}")

    def events(self, name: str | None = None) -> list[dict]:
        lines = (self.state / "ledger.jsonl").read_text().splitlines()
        records = [json.loads(line) for line in lines]
        return [r for r in records if name is None or r["event"] == name]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


EVAL_POLICY = dict(
    max_completions=12, completion_token_budget=16384, max_output_tokens=2048
)


@pytest.fixture
def upstream():
    stub = _Upstream()
    yield stub
    stub.release.set()
    stub.server.shutdown()
    stub.server.server_close()


@pytest.fixture
def make(tmp_path, upstream):
    created: list[_Harness] = []

    def factory(**policy) -> _Harness:
        harness = _Harness(tmp_path, upstream, **policy)
        created.append(harness)
        return harness

    yield factory
    for harness in created:
        harness.close()


def test_historical_defaults_are_unchanged(make, upstream):
    harness = make()
    started = harness.events("relay_started")[0]
    assert started["max_completions"] == relay_module.MAX_COMPLETIONS == 6
    assert started["completion_token_budget"] is None
    assert started["policy"] == "historical"
    harness.arm()
    # No rewrite and no max_tokens validation without a token budget.
    assert harness.chat(max_tokens=99999)[0] == 200
    assert harness.chat()[0] == 200
    assert upstream.bodies[0]["max_tokens"] == 99999
    assert "max_tokens" not in upstream.bodies[1]
    assert harness.events("request_rewritten") == []
    assert harness.events("reservation_reconciled") == []
    for _ in range(4):
        harness.chat()
    status, body = harness.chat()
    assert status == 429 and body["error"]["code"] == "completion_budget_exhausted"


def test_policy_validation_is_bounded():
    validate = relay_module.validate_policy
    assert validate(12, 16384, 2048) == (12, 16384, 2048)
    assert validate(6, None, None) == (6, None, None)
    for bad in ((0, None, None), (33, None, None), (True, None, None)):
        with pytest.raises(relay_module.RelayConfigurationError):
            validate(*bad)
    with pytest.raises(relay_module.RelayConfigurationError, match="requires_max"):
        validate(12, 16384, None)
    with pytest.raises(relay_module.RelayConfigurationError, match="requires_token"):
        validate(12, None, 2048)
    with pytest.raises(relay_module.RelayConfigurationError):
        validate(12, 16384, 9000)


def test_selected_call_ceiling_counts_failures(make, upstream):
    harness = make(**EVAL_POLICY)
    harness.arm()
    upstream.mode = "error"
    for _ in range(12):
        assert harness.chat(max_tokens=1)[0] == 500
    status, body = harness.chat(max_tokens=1)
    assert status == 429 and body["error"]["code"] == "completion_budget_exhausted"
    assert len(upstream.bodies) == 12


def test_reservation_reconciles_against_reported_usage(make, upstream):
    harness = make(**EVAL_POLICY)
    harness.arm()
    upstream.completion_tokens = 300
    assert harness.chat(max_tokens=2048)[0] == 200
    admitted = harness.events("completion_admitted")[0]
    assert admitted["reserved_tokens"] == 2048
    assert admitted["available_tokens_before"] == 16384
    reconciled = harness.events("reservation_reconciled")[0]
    assert reconciled == {
        **reconciled,
        "reserved_tokens": 2048,
        "reported_completion_tokens": 300,
        "charged_tokens": 300,
        "released_tokens": 1748,
        "basis": "reported_usage",
        "usage_exceeded_reservation": False,
    }
    assert upstream.bodies[0]["max_tokens"] == 2048
    assert harness.events("request_rewritten") == []


def test_request_is_cut_to_the_remaining_budget_and_rewrite_recorded(make, upstream):
    harness = make(
        max_completions=12, completion_token_budget=3000, max_output_tokens=2048
    )
    harness.arm()
    upstream.completion_tokens = 2048
    assert harness.chat(max_tokens=2048)[0] == 200
    assert harness.chat(max_tokens=2048)[0] == 200
    assert upstream.bodies[1]["max_tokens"] == 952
    rewrite = harness.events("request_rewritten")[0]
    assert (rewrite["from"], rewrite["to"], rewrite["field"]) == (
        2048,
        952,
        "max_tokens",
    )
    assert (
        harness.state / "bodies" / f"{rewrite['sequence']:04d}.request.original.json"
    ).is_file()
    forwarded = json.loads(
        (
            harness.state / "bodies" / f"{rewrite['sequence']:04d}.request.json"
        ).read_text()
    )
    assert forwarded["max_tokens"] == 952
    # 2048 + 952 charged: nothing remains, the next request never forwards.
    status, body = harness.chat(max_tokens=10)
    assert (
        status == 429 and body["error"]["code"] == "completion_token_budget_exhausted"
    )
    assert len(upstream.bodies) == 2


def test_absent_max_tokens_gets_the_per_request_allowance(make, upstream):
    harness = make(**EVAL_POLICY)
    harness.arm()
    assert harness.chat()[0] == 200
    assert upstream.bodies[0]["max_tokens"] == 2048
    assert harness.events("request_rewritten")[0]["from"] is None


def test_oversized_or_invalid_output_allowance(make, upstream):
    harness = make(**EVAL_POLICY)
    harness.arm()
    assert harness.chat(max_tokens=9000)[0] == 200
    assert upstream.bodies[0]["max_tokens"] == 2048
    for extra, code in (
        ({"max_tokens": 0}, "max_tokens_invalid"),
        ({"max_tokens": "8"}, "max_tokens_invalid"),
        ({"max_completion_tokens": 8}, "max_completion_tokens_not_supported"),
    ):
        status, body = harness.chat(**extra)
        assert status == 400 and body["error"]["code"] == code
    # Refused before admission: no call consumed.
    assert len(harness.events("completion_admitted")) == 1


@pytest.mark.parametrize(
    ("mode", "outcome"),
    [
        ("no_usage", "completed"),
        ("error", "upstream_status_500"),
        ("disconnect", None),
    ],
)
def test_missing_usage_and_failures_keep_the_reservation_charged(
    make, upstream, mode, outcome
):
    harness = make(**EVAL_POLICY)
    harness.arm()
    upstream.mode = mode
    harness.chat(max_tokens=512)
    # The relay records the terminal ``completion`` before replying.
    deadline = time.monotonic() + 5
    while not harness.events("completion") and time.monotonic() < deadline:
        time.sleep(0.02)
    completion = harness.events("completion")[0]
    if outcome is not None:
        assert completion["outcome"] == outcome
    else:
        assert completion["outcome"] in {"upstream_interrupted", "upstream_error"}
    reconciled = harness.events("reservation_reconciled")[0]
    assert reconciled["charged_tokens"] == 512
    assert reconciled["basis"] == "reservation_retained"


def test_timeout_keeps_the_reservation_charged(make, upstream, monkeypatch):
    monkeypatch.setattr(relay_module, "MAX_UPSTREAM_SECONDS", 0.5)
    harness = make(**EVAL_POLICY)
    harness.arm()
    upstream.mode = "slow"
    status, body = harness.chat(max_tokens=700)
    assert status == 504 and body["error"]["code"] == "upstream_timeout"
    reconciled = harness.events("reservation_reconciled")[0]
    assert (reconciled["charged_tokens"], reconciled["basis"]) == (
        700,
        "reservation_retained",
    )


def test_usage_above_the_reservation_is_charged_and_flagged(make, upstream):
    harness = make(**EVAL_POLICY)
    harness.arm()
    upstream.completion_tokens = 900
    harness.chat(max_tokens=100)
    reconciled = harness.events("reservation_reconciled")[0]
    assert reconciled["charged_tokens"] == 900
    assert reconciled["usage_exceeded_reservation"] is True
    assert relay_module.summarize(harness.state)["usage_exceeded_reservation"] == 1


def test_concurrent_reservations_never_exceed_the_budget(tmp_path, upstream):
    harness = _Harness(
        tmp_path,
        upstream,
        max_completions=32,
        completion_token_budget=5000,
        max_output_tokens=2048,
    )
    try:
        harness.arm()
        reserved: list[int] = []
        refused: list[str] = []
        lock = threading.Lock()

        def admit(sequence):
            try:
                harness.relay.admit_completion(sequence, 2048)
                with lock:
                    reserved.append(harness.relay.reservation(sequence))
            except relay_module.Refused as error:
                with lock:
                    refused.append(error.reason)

        threads = [threading.Thread(target=admit, args=(n,)) for n in range(1, 21)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sum(reserved) == 5000
        assert sorted(reserved) == [904, 2048, 2048]
        assert set(refused) == {"completion_token_budget_exhausted"}
    finally:
        harness.close()


def test_closed_admission_refuses_without_forwarding(make, upstream):
    harness = make(**EVAL_POLICY)
    harness.arm()
    assert harness.chat(max_tokens=5)[0] == 200
    harness.close_admission()
    status, body = harness.chat(max_tokens=5)
    assert status == 503 and body["error"]["code"] == "evaluation_admission_closed"
    assert len(upstream.bodies) == 1
    refused = harness.events("refused")[-1]
    assert refused["reason"] == "evaluation_admission_closed"


def test_deadline_exhaustion_refuses_without_forwarding(make, upstream):
    harness = make(**EVAL_POLICY)
    (harness.ctl / "deadline").write_text(f"{int(time.time()) - 1}\n")
    status, body = harness.chat(max_tokens=5)
    assert status == 503 and body["error"]["code"] == "evaluation_deadline_exhausted"
    assert upstream.bodies == []


def test_every_completion_has_distinct_durable_events_in_order(make, upstream):
    harness = make(**EVAL_POLICY)
    harness.arm()
    harness.chat(max_tokens=64)
    names = [
        r["event"] for r in harness.events() if r["event"] not in {"relay_started"}
    ]
    assert names == [
        "completion_attempted",
        "completion_admitted",
        "forward_started",
        "reservation_reconciled",
        "completion",
    ]
    started = harness.events("forward_started")[0]
    body_file = harness.state / "bodies" / f"{started['sequence']:04d}.request.json"
    assert body_file.is_file()
    assert started["request_sha256"] == relay_module._sha256(body_file.read_bytes())


def test_no_hidden_upstream_calls(make, upstream):
    harness = make(**EVAL_POLICY)
    harness.arm()
    harness.chat(max_tokens=5)
    harness.chat(model="other-model")
    harness.chat(stream=True)
    summary = relay_module.summarize(harness.state)
    assert len(upstream.bodies) == summary["forwards_started"] == 1
    assert summary["completions_attempted"] == 3
    assert summary["refused"] == {
        "model_not_approved": 1,
        "streaming_not_supported": 1,
    }


def test_unresolved_exchange_is_reported_until_it_ends(make, upstream):
    harness = make(**EVAL_POLICY)
    harness.arm()
    upstream.mode = "hold"
    worker = threading.Thread(target=harness.chat, kwargs={"max_tokens": 5})
    worker.start()
    deadline = time.monotonic() + 5
    while not harness.events("forward_started") and time.monotonic() < deadline:
        time.sleep(0.02)
    in_flight = relay_module.summarize(harness.state)
    assert in_flight["unresolved"] == [
        {
            "sequence": harness.events("forward_started")[0]["sequence"],
            "state": "forward_started",
        }
    ]
    assert (
        relay_module.main({}, ["--summarize", str(harness.state)])
        == relay_module.UNRESOLVED_EXIT
    )
    upstream.release.set()
    worker.join(10)
    assert relay_module.summarize(harness.state)["unresolved"] == []
    assert relay_module.main({}, ["--summarize", str(harness.state)]) == 0


def test_terminal_exchange_is_durable_before_client_observes_response(
    make, upstream, monkeypatch
):
    harness = make(**EVAL_POLICY)
    harness.arm()
    upstream.mode = "hold"
    response_sent = threading.Event()
    release_handler = threading.Event()
    original_send = relay_module.Handler._send

    def send_then_hold(self, status, data):
        delivered = original_send(self, status, data)
        response_sent.set()
        release_handler.wait(5)
        return delivered

    monkeypatch.setattr(relay_module.Handler, "_send", send_then_hold)
    worker = threading.Thread(target=harness.chat, kwargs={"max_tokens": 5})
    worker.start()
    deadline = time.monotonic() + 5
    while not harness.events("forward_started") and time.monotonic() < deadline:
        time.sleep(0.02)
    upstream.release.set()
    try:
        assert response_sent.wait(5)
        worker.join(5)
        assert not worker.is_alive()
        assert relay_module.summarize(harness.state)["unresolved"] == []
    finally:
        release_handler.set()
        worker.join(10)


def test_main_reads_the_evaluation_policy_from_the_environment(
    tmp_path, upstream, monkeypatch
):
    seen = {}

    class _Server:
        def serve_forever(self):
            return None

    def build(relay, address):
        seen["relay"] = relay
        return _Server()

    monkeypatch.setattr(relay_module, "build_server", build)
    state = tmp_path / "state"
    state.mkdir()
    environ = {
        "P43_RELAY_UPSTREAM": upstream.url,
        "P43_RELAY_MODEL": MODEL,
        "P43_RELAY_STATE_DIR": str(state),
        "P43_RELAY_DEADLINE_FILE": str(tmp_path / "deadline"),
        "P43_RELAY_BIND": "127.0.0.1",
        "P43_RELAY_MAX_COMPLETIONS": "12",
        "P43_RELAY_COMPLETION_TOKEN_BUDGET": "16384",
        "P43_RELAY_MAX_OUTPUT_TOKENS": "2048",
    }
    assert relay_module.main(environ, []) == 0
    relay = seen["relay"]
    assert (relay.max_completions, relay.token_budget, relay.max_output_tokens) == (
        12,
        16384,
        2048,
    )
    bad = dict(environ, P43_RELAY_STATE_DIR=str(tmp_path / "state2"))
    (tmp_path / "state2").mkdir()
    bad["P43_RELAY_MAX_COMPLETIONS"] = "12x"
    assert relay_module.main(bad, []) == 78
