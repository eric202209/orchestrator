"""P46-MAINT-02: shipped configuration, role readiness and diagnostic keys."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest

from app.config import settings
from app.services.agents import agent_backends, agent_runtime
from app.services.agents.interfaces import UnsupportedCapabilityError
from app.services.agents.openclaw_service import OpenClawSessionError
from app.services.agents.runtime_configuration import BackendRole
from app.services.agents.runtime_invocation import RuntimeInvocationOptions
from scripts.maintenance import check_openai_compatible_endpoint as endpoint_check

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTEXT_SETTINGS = (
    "EXECUTION_CONTEXT_TOKENS",
    "PLANNING_REPAIR_CONTEXT_TOKENS",
    "DEBUG_REPAIR_CONTEXT_TOKENS",
)
CONTAINMENT_SETTINGS = (
    "WORKER_BRIDGE_MODE",
    "C2_NORMAL_PRODUCT_EXECUTION_ADMISSION",
    "SANDBOX_BRIDGE_SOCKET",
    "SANDBOX_BRIDGE_KEY_FILE",
)

# --- Shipped configuration template ------------------------------------------


@pytest.mark.parametrize("template", [".env.example", "config/env.reference.example"])
def test_copied_template_loads_without_declaring_context_or_containment(
    tmp_path, template
):
    shutil.copyfile(REPO_ROOT / template, tmp_path / ".env")
    names = [*CONTEXT_SETTINGS, "REPAIR_BACKEND"]
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from app.config import settings; "
            f"print(json.dumps({{n: getattr(settings, n) for n in {names!r}}}))",
        ],
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert completed.returncode == 0, completed.stderr[-2000:]
    loaded = json.loads(completed.stdout)
    # No capacity is invented: an unspecified context stays unverified.
    assert [loaded[name] for name in CONTEXT_SETTINGS] == [None, None, None]
    assert loaded["REPAIR_BACKEND"] == "openai_chat_completions"
    active = {
        line.split("=", 1)[0]
        for line in (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert active.isdisjoint(CONTAINMENT_SETTINGS)


# --- Role readiness ----------------------------------------------------------

ROLE_BACKEND_SETTINGS = {
    BackendRole.PLANNING: "PLANNING_BACKEND",
    BackendRole.EXECUTION: "EXECUTION_BACKEND",
    BackendRole.REPAIR: "REPAIR_BACKEND",
    BackendRole.DEBUG_REPAIR: "DEBUG_REPAIR_BACKEND",
    BackendRole.COMPLETION_REPAIR: "COMPLETION_REPAIR_BACKEND",
}
SUPPORTED_ROLES = {
    "openai_chat_completions": set(BackendRole),
    "direct_ollama": set(BackendRole) - {BackendRole.DEBUG_REPAIR},
    "openai_responses_api": {BackendRole.PLANNING, BackendRole.COMPLETION_REPAIR},
    "local_openclaw": {BackendRole.PLANNING},
}


@pytest.fixture
def configured_roles(monkeypatch):
    """Complete fake provider configuration; no request or process can escape."""

    base_url = "http://model.invalid/v1"
    for name, value in {
        "AGENT_MODEL": "m",
        "PLANNER_MODEL": "m",
        "EXECUTION_MODEL": "m",
        "PLANNING_REPAIR_MODEL": "m",
        "DEBUG_REPAIR_MODEL": "m",
        "COMPLETION_REPAIR_MODEL": "m",
        "OLLAMA_AGENT_MODEL": "m",
        "OLLAMA_BASE_URL": "http://model.invalid",
        "OPENAI_BASE_URL": base_url,
        "OPENAI_API_KEY": "fake-key",
        "OPENAI_CHAT_COMPLETIONS_BASE_URL": base_url,
        "PLANNING_DIRECT_BASE_URL": base_url,
        "PLANNING_REPAIR_BASE_URL": base_url,
        "DEBUG_REPAIR_BASE_URL": "",
        "EXECUTION_CONTEXT_TOKENS": 32768,
        "PLANNING_REPAIR_CONTEXT_TOKENS": 32768,
        "DEBUG_REPAIR_CONTEXT_TOKENS": None,
        "LOW_RESOURCE_SINGLE_MODEL": False,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(
        agent_backends,
        "_resolve_openclaw_command_candidates",
        lambda: [Path(sys.executable)],
    )
    monkeypatch.setattr(
        agent_runtime,
        "_read_openclaw_model_catalog",
        lambda: [{"key": "fake/m", "name": "m", "contextWindow": 65536}],
    )

    async def no_process(*_args, **_kwargs):
        raise AssertionError("a provider process was spawned")

    requests: list[str] = []

    async def fake_post(_client, url, **_kwargs):
        requests.append(url)
        return httpx.Response(
            200,
            json={
                "output_text": "ok",
                "message": {"content": "ok"},
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            },
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_process)
    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
    return requests


def _invoke_as_the_role_owner_does(db, role):
    """Use each production caller's call shape (options or plain execution)."""

    runtime = agent_runtime.create_agent_runtime(db, None, None, role=role)
    if role in {BackendRole.REPAIR, BackendRole.DEBUG_REPAIR}:
        return asyncio.run(
            runtime.invoke_prompt(
                "prompt",
                timeout_seconds=5,
                invocation_options=RuntimeInvocationOptions(
                    timeout_seconds=5,
                    max_output_tokens=16,
                    temperature=0.0,
                    reasoning_enabled=False,
                    stream=False,
                ),
            )
        )
    return asyncio.run(runtime.execute_task("prompt", timeout_seconds=5))


@pytest.mark.resource_enforcement_disabled
@pytest.mark.parametrize("role", list(BackendRole))
@pytest.mark.parametrize("backend", sorted(SUPPORTED_ROLES))
def test_role_readiness_matches_invocation(
    db_session, monkeypatch, configured_roles, backend, role
):
    monkeypatch.setattr(settings, ROLE_BACKEND_SETTINGS[role], backend)
    entry = agent_runtime.runtime_provider_role_matrix(db_session)[role.value]
    supported = role in SUPPORTED_ROLES[backend]

    assert entry.get("provider_ready", entry.get("ready")) is supported, entry
    # Readiness is configuration only and never contacts the provider.
    assert configured_roles == []

    if not supported:
        assert entry["error_code"] == "provider_endpoint_incompatible"
        assert backend in entry["error"]
        with pytest.raises(
            (
                agent_runtime.RuntimeCapabilityError,
                UnsupportedCapabilityError,
                OpenClawSessionError,
            )
        ):
            _invoke_as_the_role_owner_does(db_session, role)
        assert configured_roles == []
    elif backend != "local_openclaw":  # OpenClaw planning needs a real workspace.
        result = _invoke_as_the_role_owner_does(db_session, role)
        assert result["status"] == "completed"
        assert len(configured_roles) == 1


def test_openclaw_readiness_keeps_the_containment_refusal_reason(
    db_session, monkeypatch, configured_roles
):
    # An unrelated missing value must not hide the permanent refusal.
    monkeypatch.setattr(settings, "EXECUTION_CONTEXT_TOKENS", None)
    monkeypatch.setattr(settings, "EXECUTION_BACKEND", "local_openclaw")

    entry = agent_runtime.runtime_provider_role_matrix(db_session)["execution"]

    assert entry["error"].startswith("generated_code_containment_required:")


@pytest.mark.resource_enforcement_disabled
def test_responses_repair_registry_fallback_stays_available(
    db_session, monkeypatch, configured_roles
):
    """Readiness is stricter than dispatch: the option-free fallback still runs."""

    monkeypatch.setattr(settings, "REPAIR_BACKEND", "openai_responses_api")
    runtime = agent_runtime.create_agent_runtime(
        db_session, None, None, role=BackendRole.REPAIR
    )

    result = asyncio.run(runtime.invoke_prompt("prompt", timeout_seconds=5))

    assert result["status"] == "completed"
    assert configured_roles == ["http://model.invalid/v1/responses"]


def test_unspecified_context_is_still_refused(
    db_session, monkeypatch, configured_roles
):
    for name in CONTEXT_SETTINGS:
        monkeypatch.setattr(settings, name, None)
    for name in ROLE_BACKEND_SETTINGS.values():
        monkeypatch.setattr(settings, name, "openai_chat_completions")

    matrix = agent_runtime.runtime_provider_role_matrix(db_session)

    assert matrix["planning"]["provider_ready"] is True
    for role in ("execution", "repair", "debug_repair", "completion_repair"):
        assert matrix[role]["error_code"] == "provider_context_insufficient"


# --- Endpoint diagnostic credentials -----------------------------------------

PUBLIC_KEY = "fake-public-openai-key"
OFFICIAL_URL = "https://api.openai.com/v1"
LOCAL_URL = "http://127.0.0.1:8001/v1"


@pytest.mark.parametrize(
    ("base_url", "environment", "arguments", "authorization"),
    [
        (OFFICIAL_URL, {"OPENAI_API_KEY": PUBLIC_KEY}, [], f"Bearer {PUBLIC_KEY}"),
        (LOCAL_URL, {}, [], None),
        (LOCAL_URL, {"OPENAI_API_KEY": PUBLIC_KEY}, [], None),
        (
            "https://api.openai.com.example.invalid/v1",
            {"OPENAI_API_KEY": PUBLIC_KEY},
            [],
            None,
        ),
        (
            LOCAL_URL,
            {"OPENAI_API_KEY": PUBLIC_KEY, "OPENAI_CHAT_COMPLETIONS_API_KEY": "own"},
            [],
            "Bearer own",
        ),
        (
            LOCAL_URL,
            {"OPENAI_API_KEY": PUBLIC_KEY},
            ["--api-key", "explicit"],
            "Bearer explicit",
        ),
    ],
)
def test_endpoint_check_key_selection(
    monkeypatch, capsys, base_url, environment, arguments, authorization
):
    for name in ("OPENAI_API_KEY", "OPENAI_CHAT_COMPLETIONS_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    sent = []

    class FakeResponse(SimpleNamespace):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def fake_urlopen(req, timeout):
        sent.append(req)
        body = {"choices": [{"message": {"content": "ok"}}], "output_text": "ok"}
        return FakeResponse(read=lambda: json.dumps(body).encode())

    monkeypatch.setattr(endpoint_check.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        sys,
        "argv",
        ["check", "--base-url", base_url, "--check-responses", *arguments],
    )

    assert endpoint_check.main() == 0
    assert [req.full_url for req in sent] == [
        f"{base_url}/chat/completions",
        f"{base_url}/responses",
    ]
    assert [req.get_header("Authorization") for req in sent] == [authorization] * 2
    # urllib copies ``headers`` to a redirect target, so the key is never there.
    assert all("Authorization" not in req.headers for req in sent)
    assert PUBLIC_KEY not in capsys.readouterr().out


# --- Startup messages --------------------------------------------------------


def test_start_help_describes_the_real_execution_default():
    completed = subprocess.run(
        ["bash", str(REPO_ROOT / "start.sh"), "--help"],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert completed.returncode == 0
    assert "execution-disabled control plane by default" not in completed.stdout
    assert "EXECUTION_ENABLED=false" in completed.stdout


def test_missing_dependency_errors_name_the_documented_commands(tmp_path):
    script = (
        f'source "{REPO_ROOT}/start.sh"; set +e; VENV_DIR="{tmp_path}/venv"; '
        f'FRONTEND_DIR="{tmp_path}/frontend"; require_runtime_dependencies; '
        f'mkdir -p "{tmp_path}/venv/bin"; ln -s /bin/true "{tmp_path}/venv/bin/python3"; '
        "require_runtime_dependencies"
    )
    completed = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )

    assert completed.returncode == 1
    assert "deployment installer" not in completed.stderr
    assert "pip install -r requirements.txt" in completed.stderr
    assert "pnpm install" in completed.stderr
