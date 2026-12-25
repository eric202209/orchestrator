import asyncio

from app.services.orchestration.phases.planning_flow import (
    _PlanningRetryState,
    _classify_planning_timeout_failure,
    _compress_project_context_for_planning,
)

from app.services.orchestration.planning.planner import PlannerService


def test_openclaw_session_lock_is_classified_distinctly():
    exc = TimeoutError(
        "OpenClaw planning failed: session file locked (timeout 10000ms): "
        "pid=123 /root/.openclaw/agents/main/sessions/sessions.json.lock"
    )

    assert (
        _classify_planning_timeout_failure(exc, _PlanningRetryState())
        == "planning_openclaw_lock_contention"
    )
    assert PlannerService.is_openclaw_lock_contention(
        {
            "error": (
                "Error: session file locked (timeout 10000ms): "
                "pid=123 /root/.openclaw/agents/main/sessions/sessions.json.lock"
            )
        }
    )


def test_planning_model_calls_use_interprocess_lock(tmp_path, monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}
    lock_path = tmp_path / "planning.lock"
    monkeypatch.setattr(
        planner_module,
        "OPENCLAW_PLANNING_LOCK_PATH",
        lock_path,
    )

    class Runtime:
        async def execute_task(self, prompt, **kwargs):
            captured["lock_exists_during_call"] = (
                planner_module.OPENCLAW_PLANNING_LOCK_PATH.exists()
            )
            captured["prompt"] = prompt
            captured["kwargs"] = kwargs
            return {"status": "completed", "output": "[]"}

    result = asyncio.run(
        PlannerService._execute_task_with_planning_lock(
            Runtime(),
            "[]",
            timeout_seconds=120,
            reuse_task_session=False,
        )
    )

    assert result["status"] == "completed"
    assert result["_planning_lock_diagnostics"]["planning_lock_path"] == str(lock_path)
    assert result["_planning_lock_diagnostics"]["planning_lock_wait_seconds"] >= 0
    assert captured["prompt"] == "[]"
    assert captured["kwargs"]["timeout_seconds"] == 120
    assert captured["lock_exists_during_call"] is True
    assert lock_path.exists()


def test_direct_planning_fallback_shares_openclaw_timeout_budget(monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "local_openclaw"}

        async def execute_task(self, prompt, **kwargs):
            captured["fallback_prompt"] = prompt
            captured["fallback_kwargs"] = kwargs
            return {"status": "completed", "output": "[]"}

    async def direct_timeout(
        cls, runtime_service, prompt, *, timeout_budget_seconds=None
    ):
        captured["direct_prompt"] = prompt
        captured["direct_timeout_budget_seconds"] = timeout_budget_seconds
        return None

    monotonic_values = iter([1000.0, 1090.0])

    def fake_monotonic():
        return next(monotonic_values, 1090.0)

    monkeypatch.setattr(PlannerService, "_monotonic", staticmethod(fake_monotonic))
    monkeypatch.setattr(
        PlannerService,
        "_invoke_direct_no_thinking_planning",
        classmethod(direct_timeout),
    )
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_ENABLED", True)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_BASE_URL",
        "http://localhost:8000/v1",
    )
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_MODEL", "qwen-local")

    result = asyncio.run(
        PlannerService._execute_task_with_planning_lock(
            Runtime(),
            "plan this",
            timeout_seconds=300,
            reuse_task_session=False,
        )
    )

    assert result["status"] == "completed"
    assert captured["direct_prompt"] == "plan this"
    assert captured["direct_timeout_budget_seconds"] == 300
    assert captured["fallback_prompt"] == "plan this"
    assert captured["fallback_kwargs"]["timeout_seconds"] == 210


def test_planning_lock_skips_direct_after_phase_unavailable(monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "local_openclaw"}

        async def execute_task(self, prompt, **kwargs):
            captured["prompt"] = prompt
            captured["kwargs"] = kwargs
            return {"status": "completed", "output": "[]"}

    async def direct_should_not_run(*args, **kwargs):
        raise AssertionError("direct planning should be skipped")

    monkeypatch.setattr(
        PlannerService,
        "_invoke_direct_no_thinking_planning",
        direct_should_not_run,
    )
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_ENABLED", True)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_BASE_URL",
        "http://localhost:8000/v1",
    )
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_MODEL", "qwen-local")

    result = asyncio.run(
        PlannerService._execute_task_with_planning_lock(
            Runtime(),
            "plan this",
            timeout_seconds=300,
            reuse_task_session=False,
            direct_planning_state={"direct_unavailable": True},
        )
    )

    assert result["status"] == "completed"
    assert captured["prompt"] == "plan this"
    assert captured["kwargs"]["timeout_seconds"] == 300
    assert "direct_planning_state" not in captured["kwargs"]


def test_local_openclaw_direct_planning_can_skip_by_prompt_threshold(monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "local_openclaw"}

        async def execute_task(self, prompt, **kwargs):
            captured["fallback_prompt"] = prompt
            captured["fallback_kwargs"] = kwargs
            return {"status": "completed", "output": "[]"}

    async def direct_should_not_run(*args, **kwargs):
        raise AssertionError("direct planning should be skipped")

    monkeypatch.setattr(
        PlannerService,
        "_invoke_direct_no_thinking_planning",
        direct_should_not_run,
    )
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_ENABLED", True)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_BASE_URL",
        "http://localhost:8000/v1",
    )
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_MODEL", "qwen-local")
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_DIRECT_SKIP_PROMPT_CHAR_THRESHOLD",
        8,
    )

    result = asyncio.run(
        PlannerService._execute_task_with_planning_lock(
            Runtime(),
            "plan this",
            timeout_seconds=300,
            reuse_task_session=False,
        )
    )

    assert result["status"] == "completed"
    assert captured["fallback_prompt"] == "plan this"
    assert captured["fallback_kwargs"]["timeout_seconds"] == 300


def test_direct_ollama_direct_planning_ignores_local_openclaw_threshold(monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "direct_ollama", "model_family": "qwen3-coder:30b"}

        async def execute_task(self, prompt, **kwargs):
            raise AssertionError("fallback should not run when direct succeeds")

    async def direct_success(
        cls, runtime_service, prompt, *, timeout_budget_seconds=None
    ):
        captured["direct_prompt"] = prompt
        captured["direct_timeout_budget_seconds"] = timeout_budget_seconds
        return {"status": "completed", "output": "[]", "planning_direct": True}

    monkeypatch.setattr(
        PlannerService,
        "_invoke_direct_no_thinking_planning",
        classmethod(direct_success),
    )
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_ENABLED", True)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_BASE_URL",
        "http://localhost:11434/v1",
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_MODEL",
        "qwen3-coder:30b",
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_DIRECT_NO_THINKING_FOR_DIRECT_OLLAMA",
        True,
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_DIRECT_SKIP_PROMPT_CHAR_THRESHOLD",
        8,
    )

    result = asyncio.run(
        PlannerService._execute_task_with_planning_lock(
            Runtime(),
            "plan this",
            timeout_seconds=300,
            reuse_task_session=False,
        )
    )

    assert result["planning_direct"] is True
    assert captured["direct_prompt"] == "plan this"
    assert captured["direct_timeout_budget_seconds"] == 300


def test_planning_repair_uses_registry_no_thinking_chat_path(db_session, monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}
    monkeypatch.setattr(
        planner_module.settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 16_000
    )

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '[{"step_number":1,"description":"ok","commands":[],"verification":null,"rollback":null,"expected_files":[]}]'
                        }
                    }
                ]
            }

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, headers, json):
            captured["url"] = url
            captured["headers"] = headers
            captured["payload"] = json
            return Response()

    class Runtime:
        db = db_session

        def get_backend_metadata(self):
            return {"backend": "local_openclaw"}

        async def invoke_prompt(self, *args, **kwargs):
            raise AssertionError("OpenClaw fallback should not run on direct success")

    monkeypatch.setattr(planner_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_ENABLED",
        True,
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_BASE_URL",
        "http://localhost:8000/v1",
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_MODEL",
        "qwen-local",
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_DISABLE_THINKING",
        True,
    )

    result = asyncio.run(
        PlannerService._invoke_repair_prompt(
            Runtime(),
            "repair me",
            repair_timeout=60,
        )
    )

    assert result["backend"] == "openai_chat_completions"
    assert result["planning_repair_runtime_role"] == "repair"
    assert result["planning_repair_direct"] is False
    assert result["output"].startswith("[")
    assert captured["url"] == "http://localhost:8000/v1/chat/completions"
    assert captured["timeout"] == 60
    assert captured["payload"]["model"] == "qwen-local"
    assert captured["payload"]["messages"] == [{"role": "user", "content": "repair me"}]
    assert captured["payload"]["enable_thinking"] is False
    assert captured["payload"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured["payload"]["think"] is False


def test_direct_planning_uses_runtime_ollama_model_for_hyphen_alias(monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '[{"step_number":1,"description":"ok","commands":[],"verification":null,"rollback":null,"expected_files":[]}]'
                        }
                    }
                ]
            }

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json, headers):
            captured["url"] = url
            captured["payload"] = json
            captured["headers"] = headers
            return Response()

    class Runtime:
        def get_backend_metadata(self):
            return {
                "backend": "direct_ollama",
                "model_family": "qwen3:8b-hybrid",
            }

    monkeypatch.setattr(planner_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_BASE_URL",
        "http://localhost:11434/v1",
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_MODEL",
        "qwen3-8b-hybrid",
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_TIMEOUT_SECONDS",
        45,
    )

    result = asyncio.run(
        PlannerService._invoke_direct_no_thinking_planning(
            Runtime(),
            "plan me",
            timeout_budget_seconds=45,
        )
    )

    assert result["planning_direct"] is True
    diagnostics = result["runtime_diagnostics"]
    assert diagnostics["prompt_stage"] == "P6_PROVIDER_BOUND_PROMPT"
    assert diagnostics["provider_bound_prompt_chars"] == len("plan me")
    assert diagnostics["provider_invocation_started"] is True
    assert diagnostics["provider_response_received"] is True
    assert captured["url"] == "http://localhost:11434/v1/chat/completions"
    assert captured["payload"]["model"] == "qwen3:8b-hybrid"


def test_local_openclaw_direct_planning_timeout_override_is_config_gated(monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '[{"step_number":1,"description":"ok","commands":[],"verification":null,"rollback":null,"expected_files":[]}]'
                        }
                    }
                ]
            }

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json, headers):
            return Response()

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "local_openclaw"}

    monkeypatch.setattr(planner_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_TIMEOUT_SECONDS", 90)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_DIRECT_LOCAL_OPENCLAW_TIMEOUT_SECONDS",
        120,
    )

    result = asyncio.run(
        PlannerService._invoke_direct_no_thinking_planning(
            Runtime(),
            "plan me",
            timeout_budget_seconds=300,
        )
    )

    assert captured["timeout"] == 120
    assert result["direct_planning_timeout_seconds"] == 120


def test_default_direct_planning_timeout_remains_repair_timeout(monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '[{"step_number":1,"description":"ok","commands":[],"verification":null,"rollback":null,"expected_files":[]}]'
                        }
                    }
                ]
            }

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json, headers):
            return Response()

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "local_openclaw"}

    monkeypatch.setattr(planner_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_TIMEOUT_SECONDS", 90)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_DIRECT_LOCAL_OPENCLAW_TIMEOUT_SECONDS",
        0,
    )

    result = asyncio.run(
        PlannerService._invoke_direct_no_thinking_planning(
            Runtime(),
            "plan me",
            timeout_budget_seconds=300,
        )
    )

    assert captured["timeout"] == 90
    assert result["direct_planning_timeout_seconds"] == 90


def test_direct_ollama_ignores_local_openclaw_direct_timeout_override(monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '[{"step_number":1,"description":"ok","commands":[],"verification":null,"rollback":null,"expected_files":[]}]'
                        }
                    }
                ]
            }

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json, headers):
            return Response()

    class Runtime:
        def get_backend_metadata(self):
            return {"backend": "direct_ollama", "model_family": "qwen3-coder:30b"}

    monkeypatch.setattr(planner_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_TIMEOUT_SECONDS", 90)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_DIRECT_LOCAL_OPENCLAW_TIMEOUT_SECONDS",
        120,
    )

    result = asyncio.run(
        PlannerService._invoke_direct_no_thinking_planning(
            Runtime(),
            "plan me",
            timeout_budget_seconds=300,
        )
    )

    assert captured["timeout"] == 90
    assert result["direct_planning_timeout_seconds"] == 90


def test_registry_repair_uses_role_model_for_hyphen_alias(db_session, monkeypatch):
    from app.services.orchestration.planning import planner as planner_module

    captured = {}
    monkeypatch.setattr(
        planner_module.settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 16_000
    )

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [
                    {
                        "message": {
                            "content": '[{"step_number":1,"description":"ok","commands":[],"verification":null,"rollback":null,"expected_files":[]}]'
                        }
                    }
                ]
            }

    class Client:
        def __init__(self, timeout):
            captured["timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, headers, json):
            captured["url"] = url
            captured["payload"] = json
            captured["headers"] = headers
            return Response()

    class Runtime:
        db = db_session

        def get_backend_metadata(self):
            return {
                "backend": "direct_ollama",
                "model_family": "qwen3:8b-hybrid",
            }

    monkeypatch.setattr(planner_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(planner_module.settings, "PLANNING_REPAIR_ENABLED", True)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_BASE_URL",
        "http://localhost:11434/v1",
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_MODEL",
        "qwen3-8b-hybrid",
    )
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_DISABLE_THINKING",
        True,
    )

    result = asyncio.run(
        PlannerService._invoke_repair_prompt(
            Runtime(),
            "repair me",
            repair_timeout=45,
        )
    )

    assert result["backend"] == "openai_chat_completions"
    assert captured["payload"]["model"] == "qwen3-8b-hybrid"


def test_planning_repair_registry_failure_preserves_fallback_behavior(
    monkeypatch, db_session
):
    from app.services.orchestration.planning import planner as planner_module

    settings = planner_module.settings
    monkeypatch.setattr(settings, "PLANNING_REPAIR_CONTEXT_TOKENS", 16_000)
    monkeypatch.setattr(settings, "PLANNING_REPAIR_BASE_URL", "http://repair.test/v1")
    monkeypatch.setattr(settings, "PLANNING_REPAIR_MODEL", "repair-model")

    captured = {}

    class Client:
        def __init__(self, timeout):
            captured["direct_timeout"] = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, *args, **kwargs):
            raise RuntimeError("direct unavailable")

    class Runtime:
        db = db_session

        def get_backend_metadata(self):
            return {"backend": "local_openclaw"}

        async def invoke_prompt(self, prompt, **kwargs):
            captured["fallback_prompt"] = prompt
            captured["fallback_kwargs"] = kwargs
            return {"status": "completed", "output": "[]"}

    monkeypatch.setattr(planner_module.httpx, "AsyncClient", Client)
    monkeypatch.setattr(
        planner_module.settings,
        "PLANNING_REPAIR_ENABLED",
        True,
    )

    result = asyncio.run(
        PlannerService._invoke_repair_prompt(
            Runtime(),
            "repair me",
            repair_timeout=60,
        )
    )
    assert result["output"] == "[]"
    assert result["diagnostics"]["planning_repair_registry_fallback"] is True
    assert (
        "direct unavailable" in result["diagnostics"]["planning_repair_primary_error"]
    )
    assert captured["direct_timeout"] == 60
    assert captured["fallback_prompt"] == "repair me"


def test_large_planning_context_is_compressed_before_first_attempt():
    state = type("State", (), {})()
    state.project_context = "Very long planning context " * 600
    state.plan = []
    state.current_step_index = 0
    state.completed_steps = []
    state.failed_steps = []
    state.debug_attempts = []
    state.changed_files = []

    compressed = _compress_project_context_for_planning(state)

    assert len(compressed) < len(state.project_context)
    assert "Very long planning context" in compressed
