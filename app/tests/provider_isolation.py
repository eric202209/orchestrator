"""P47-ARCH-20 fail-closed provider isolation for the regression suite.

Provider reachability is not authorization.  Unless the operator sets
``ORCHESTRATOR_LIVE_PROVIDER_TESTS=1`` the suite refuses, in-process, every
name resolution of and connection to an endpoint configured for a real model
provider.  Scripted and mocked providers are unaffected; so are local fake
servers on other ports.  Out-of-process clients (for example an ``openclaw``
CLI subprocess) are outside this guard.
"""

from __future__ import annotations

import os
import socket
from typing import Any, Iterable
from urllib.parse import urlsplit

LIVE_PROVIDER_TESTS_ENV = "ORCHESTRATOR_LIVE_PROVIDER_TESTS"
PROVIDER_ENDPOINT_SETTINGS = (
    "OLLAMA_BASE_URL",
    "OPENAI_BASE_URL",
    "OPENAI_CHAT_COMPLETIONS_BASE_URL",
    "PLANNING_DIRECT_BASE_URL",
    "PLANNING_REPAIR_BASE_URL",
    "DEBUG_REPAIR_BASE_URL",
    "OPENCLAW_GATEWAY_URL",
)
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class ProviderAccessRefused(AssertionError):
    """A provider-free test attempted to reach a configured provider."""


def live_provider_tests_enabled(environ: Any = os.environ) -> bool:
    return str(environ.get(LIVE_PROVIDER_TESTS_ENV, "")).strip() == "1"


def configured_provider_endpoints(source: Any) -> frozenset[tuple[str, int]]:
    """Return ``(host, port)`` pairs for every configured provider URL."""

    endpoints: set[tuple[str, int]] = set()
    for name in PROVIDER_ENDPOINT_SETTINGS:
        parts = urlsplit(str(getattr(source, name, "") or "").strip())
        if not parts.hostname:
            continue
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            continue
        host = parts.hostname.lower()
        hosts = _LOOPBACK_HOSTS if host in _LOOPBACK_HOSTS else {host}
        endpoints.update((item, port) for item in hosts)
    return frozenset(endpoints)


def _refused(endpoints: frozenset[tuple[str, int]], host: Any, port: Any) -> bool:
    try:
        return (str(host).lower(), int(port)) in endpoints
    except (TypeError, ValueError):
        return False


def install_provider_guard(
    monkeypatch: Any, endpoints: Iterable[tuple[str, int]]
) -> frozenset[tuple[str, int]]:
    """Refuse resolution of and connection to ``endpoints`` via ``monkeypatch``."""

    refused = frozenset(endpoints)
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_getaddrinfo = socket.getaddrinfo

    def _check(address: Any) -> None:
        if isinstance(address, tuple) and len(address) >= 2:
            if _refused(refused, address[0], address[1]):
                raise ProviderAccessRefused(
                    f"provider-free test attempted provider access: {address[:2]!r}; "
                    f"set {LIVE_PROVIDER_TESTS_ENV}=1 to authorize live tests"
                )

    def connect(sock: socket.socket, address: Any) -> Any:
        _check(address)
        return original_connect(sock, address)

    def connect_ex(sock: socket.socket, address: Any) -> Any:
        _check(address)
        return original_connect_ex(sock, address)

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        _check((host, port))
        return original_getaddrinfo(host, port, *args, **kwargs)

    connect.provider_endpoints = refused  # type: ignore[attr-defined]
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return refused
