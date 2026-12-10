"""P47-ARCH-20 provider-free isolation regressions.

No test here contacts a provider: refusal is proven against an owned loopback
listener, and the session guard is inspected or exercised before resolution.
"""

from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest

from app.config import settings
from app.tests.provider_isolation import (
    LIVE_PROVIDER_TESTS_ENV,
    ProviderAccessRefused,
    configured_provider_endpoints,
    install_provider_guard,
    live_provider_tests_enabled,
)

requires_guard = pytest.mark.skipif(
    live_provider_tests_enabled(),
    reason=f"{LIVE_PROVIDER_TESTS_ENV}=1 explicitly authorizes live providers",
)


def test_endpoints_cover_every_configured_provider_url_and_loopback_aliases():
    source = SimpleNamespace(
        OLLAMA_BASE_URL="http://host.docker.internal:11434",
        OPENAI_BASE_URL="https://api.example.invalid/v1",
        OPENAI_CHAT_COMPLETIONS_BASE_URL="",
        PLANNING_DIRECT_BASE_URL="http://ai-gateway:8000/v1",
        PLANNING_REPAIR_BASE_URL="not a url",
        DEBUG_REPAIR_BASE_URL=None,
        OPENCLAW_GATEWAY_URL="http://127.0.0.1:18789",
    )

    assert configured_provider_endpoints(source) == {
        ("host.docker.internal", 11434),
        ("api.example.invalid", 443),
        ("ai-gateway", 8000),
        ("127.0.0.1", 18789),
        ("localhost", 18789),
        ("::1", 18789),
    }


def test_guard_refuses_provider_endpoint_but_not_other_local_ports(monkeypatch):
    with socket.socket() as provider, socket.socket() as other:
        provider.bind(("127.0.0.1", 0))
        provider.listen(1)
        other.bind(("127.0.0.1", 0))
        other.listen(1)
        provider_port = provider.getsockname()[1]
        install_provider_guard(monkeypatch, {("127.0.0.1", provider_port)})

        with socket.socket() as client:
            with pytest.raises(ProviderAccessRefused):
                client.connect(("127.0.0.1", provider_port))
        with socket.socket() as client:
            with pytest.raises(ProviderAccessRefused):
                client.connect_ex(("127.0.0.1", provider_port))
        with pytest.raises(ProviderAccessRefused):
            socket.getaddrinfo("127.0.0.1", provider_port)
        with socket.socket() as client:
            client.connect(other.getsockname())


def test_live_opt_in_is_explicit_and_independent_of_reachability():
    assert live_provider_tests_enabled({}) is False
    assert live_provider_tests_enabled({LIVE_PROVIDER_TESTS_ENV: "true"}) is False
    assert live_provider_tests_enabled({LIVE_PROVIDER_TESTS_ENV: "1"}) is True


@requires_guard
def test_session_guard_covers_the_configured_providers():
    installed = getattr(socket.socket.connect, "provider_endpoints", frozenset())

    assert configured_provider_endpoints(settings) <= installed
    host, port = sorted(configured_provider_endpoints(settings))[0]
    with pytest.raises(ProviderAccessRefused):
        socket.getaddrinfo(host, port)
