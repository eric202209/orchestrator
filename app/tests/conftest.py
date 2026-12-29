from __future__ import annotations

import os
import tempfile
from collections import Counter
from collections.abc import Generator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.router import api_router
from app.config import Settings, settings
from app.database import get_db
from app.dependencies import get_current_active_user, get_current_user
from app.models import Base, User
from app.services.auth.rate_limit import clear_auth_rate_limits
from app.tests.checkpoint_isolation import CheckpointIsolation, use_checkpoint_root
from app.tests.provider_isolation import (
    configured_provider_endpoints,
    install_provider_guard,
    live_provider_tests_enabled,
)


def repo_default_settings() -> Settings:
    """Repository-default Settings, bypassing any local `.env`.

    Phase 18H: flag-default assertions must verify what a fresh clone gets,
    not what this machine's local `.env` happens to set. Local `.env` may
    legitimately diverge from repo defaults for pilot validation (see
    `docs/roadmap/feature-flag-matrix.md`); tests asserting "repository
    default is False" must not depend on that divergence being absent.
    """
    return Settings(_env_file=None)


SEMANTIC_TEST_MODULES = {
    "test_decision_timeline_endpoint.py",
    "test_orchestration_event_journal.py",
    "test_orchestration_replay.py",
    "test_orchestration_replay_fixtures.py",
    "test_policy_simulation_regressions.py",
    "test_session_events_endpoint.py",
    "test_session_replay_endpoint.py",
}

SLOW_TEST_NODEIDS = {
    "test_admin_diagnostics.py::test_diagnostics_endpoint_returns_expected_shape",
    "test_admin_diagnostics.py::test_diagnostics_backends_list_includes_registered_providers",
    "test_admin_diagnostics.py::test_diagnostics_overall_status_is_valid_string",
    "test_admin_diagnostics.py::test_diagnostics_queue_shape",
    "test_admin_diagnostics.py::test_diagnostics_streaming_shape",
    "test_admin_diagnostics.py::test_diagnostics_streaming_recent_errors_are_reported",
    "test_admin_diagnostics.py::test_diagnostics_sessions_shape",
    "test_admin_diagnostics.py::test_diagnostics_recent_audit_events_only_returns_structured",
    "test_planning_knowledge_logging.py::test_malformed_planning_output_repair_timeout_does_not_leave_session_running",
    "test_planning_knowledge_logging.py::test_planning_repair_timeout_records_failure_knowledge",
    "test_planning_knowledge_logging.py::test_oversized_planning_repair_prompt_skips_repair_and_records_failure_knowledge",
}


def pytest_configure(config):
    # Marker definitions live in pytest.ini so CI, local pytest, and future
    # Codex sessions share one visible test-tier contract.
    # A Unix socket path holds at most 107 bytes and the tests add up to 80 to
    # the temporary directory, so a long TMPDIR would fail every socket test.
    if len(os.fsencode(tempfile.gettempdir())) > 25:
        os.environ["TMPDIR"] = tempfile.tempdir = "/tmp"
    # P48-BASELINE-01: before collection, so no import, wider-scoped fixture or
    # child process can reach the product's checkpoints. Not opt-out.
    config._checkpoint_isolation = CheckpointIsolation()
    # P47-ARCH-20: provider reachability never authorizes a live request; only
    # the explicit ORCHESTRATOR_LIVE_PROVIDER_TESTS=1 opt-in lifts this guard.
    if not live_provider_tests_enabled():
        guard = pytest.MonkeyPatch()
        install_provider_guard(guard, configured_provider_endpoints(settings))
        config._provider_isolation_guard = guard
    return None


def pytest_unconfigure(config):
    guard = getattr(config, "_provider_isolation_guard", None)
    if guard is not None:
        guard.undo()
    checkpoint_isolation = getattr(config, "_checkpoint_isolation", None)
    if checkpoint_isolation is not None:
        checkpoint_isolation.undo()


INTEGRATION_TEST_MODULE_KEYWORDS = (
    "_api",
    "_endpoint",
    "_endpoints",
    "admin_diagnostics",
    "canonical_workspace",
    "context_budget",
    "execution_reliability",
    "github",
    "knowledge_service",
    "knowledge_usage",
    "langfuse",
    "operator_controls",
    "orchestration_without_langfuse",
    "phase6a_runtime",
    "planner_recovery",
    "planning_background",
    "planning_circuit_breaker",
    "planning_knowledge",
    "planning_sessions",
    "project_tasks",
    "replan_flow",
    "schema_migrations",
    "security",
    "session_auth",
    "session_execution_service",
    "session_lifecycle",
    "stopped_session",
    "stuck_sessions",
    "task_execution_transaction",
    "workspace_restore",
)

PRIMARY_CATEGORY_MARKERS = {
    "critical_regression",
    "product_contract",
    "api_contract",
    "integration_contract",
    "recovery",
    "deployment",
    "security",
    "compatibility",
    "live_validation",
    "evidence_historical",
}


def primary_test_category(item: pytest.Item) -> str:
    """Return the one ownership category for a collected backend test."""
    explicit_categories = [
        category
        for category in PRIMARY_CATEGORY_MARKERS
        if item.get_closest_marker(category)
    ]
    if explicit_categories:
        return explicit_categories[0]

    module_name = item.path.name.lower()

    if item.get_closest_marker("live"):
        return "live_validation"
    if any(word in module_name for word in ("evidence", "certification", "historical")):
        return "evidence_historical"
    if any(
        word in module_name
        for word in (
            "recovery",
            "orphan",
            "resume",
            "restore",
            "checkpoint",
            "rollback",
        )
    ):
        return "recovery"
    if any(
        word in module_name
        for word in (
            "deploy",
            "start_script",
            "celery",
            "docker",
            "runtime_identity",
            "readiness",
        )
    ):
        return "deployment"
    if any(
        word in module_name
        for word in (
            "auth",
            "permission",
            "isolation",
            "containment",
            "security",
            "delete",
        )
    ):
        return "security"
    if any(word in module_name for word in ("compat", "migration", "legacy")):
        return "compatibility"
    if any(
        word in module_name for word in ("api", "endpoint", "schema", "mobile", "sse")
    ):
        return "api_contract"
    if item.get_closest_marker("integration"):
        return "integration_contract"
    if any(
        word in module_name
        for word in (
            "session",
            "task",
            "project",
            "planner",
            "planning",
            "review",
            "github",
            "knowledge",
            "guidance",
            "dashboard",
        )
    ):
        return "product_contract"
    return "critical_regression"


def pytest_collection_modifyitems(config, items):
    for item in items:
        module_name = item.path.name
        module_nodeid = f"{module_name}::{item.name}"
        if module_nodeid in SLOW_TEST_NODEIDS:
            item.add_marker(pytest.mark.slow)
        if module_name in SEMANTIC_TEST_MODULES:
            item.add_marker(pytest.mark.semantic)
        elif any(
            keyword in module_name for keyword in INTEGRATION_TEST_MODULE_KEYWORDS
        ):
            item.add_marker(pytest.mark.integration)
        else:
            item.add_marker(pytest.mark.unit)
        item.add_marker(getattr(pytest.mark, primary_test_category(item)))

    _apply_ci_shard_markers(items)


def _apply_ci_shard_markers(items: list[pytest.Item]) -> None:
    """Assign the fast CI partition to deterministic, balanced file shards."""
    shard_count_text = os.environ.get("CI_TEST_SHARD_COUNT")
    shard_index_text = os.environ.get("CI_TEST_SHARD_INDEX")
    if shard_count_text is None and shard_index_text is None:
        return
    if shard_count_text is None or shard_index_text is None:
        raise pytest.UsageError(
            "CI_TEST_SHARD_COUNT and CI_TEST_SHARD_INDEX must be set together"
        )
    try:
        shard_count = int(shard_count_text)
        shard_index = int(shard_index_text)
    except ValueError as exc:
        raise pytest.UsageError("CI test shard values must be integers") from exc
    if shard_count != 2 or not 1 <= shard_index <= shard_count:
        raise pytest.UsageError(
            "CI test sharding requires CI_TEST_SHARD_COUNT=2 and an index 1..2"
        )

    eligible_items = [
        item
        for item in items
        if item.get_closest_marker("unit")
        and not item.get_closest_marker("semantic")
        and not item.get_closest_marker("slow")
        and not item.get_closest_marker("live")
    ]
    module_counts = Counter(item.path.as_posix() for item in eligible_items)
    loads = [0] * shard_count
    assignments: dict[str, int] = {}
    for module_path, count in sorted(
        module_counts.items(), key=lambda entry: (-entry[1], entry[0])
    ):
        target = min(range(shard_count), key=lambda index: (loads[index], index))
        assignments[module_path] = target + 1
        loads[target] += count

    marker_name = f"ci_shard_{shard_index}"
    for item in eligible_items:
        if assignments[item.path.as_posix()] == shard_index:
            item.add_marker(getattr(pytest.mark, marker_name))


@pytest.fixture(autouse=True)
def trusted_local_execution_for_controlled_fixtures(request):
    """P46B-01: provider-free fixtures are reviewed, controlled workspaces.

    Production refuses local execution of workspace code without a containment
    boundary. This suite's fixtures run their own trusted code, so the explicit
    in-process grant applies here; tests marked
    ``production_execution_boundary`` exercise the production default instead.
    Nothing outside this test process can obtain the grant.
    """

    if request.node.get_closest_marker("production_execution_boundary"):
        yield
        return
    from app.services.orchestration.execution.sandbox_gateway import (
        trusted_local_workspace_execution,
    )

    with trusted_local_workspace_execution():
        yield


@pytest.fixture(autouse=True)
def isolated_workspace_root(monkeypatch, tmp_path, db_session_factory):
    workspace_root = tmp_path / "workspace-root"
    monkeypatch.setenv("OPENCLAW_WORKSPACE", str(workspace_root))
    monkeypatch.setattr(
        "app.services.workspace.system_settings.get_db_session",
        db_session_factory,
    )
    return workspace_root


@pytest.fixture(autouse=True)
def isolated_runtime_root(monkeypatch, tmp_path):
    """Keep Orchestrator runtime state (control/, tasks/, planning/) in tmp_path.

    Durable control state now resolves through the runtime root, so without
    this a test that writes an event would land in the developer's real
    ``~/.orchestrator/runtime`` tree.
    """
    runtime_root = tmp_path / "runtime-root"
    monkeypatch.setattr(
        "app.services.workspace.system_settings.settings.RUNTIME_ROOT",
        str(runtime_root),
    )
    return runtime_root


@pytest.fixture(autouse=True)
def fresh_query_vectors():
    """Retrieval query vectors are process-wide; no test sees another's."""

    from app.services.knowledge.knowledge_service import _query_vectors

    _query_vectors.clear()


@pytest.fixture(autouse=True)
def isolated_request_places(monkeypatch, tmp_path):
    """No test waits for a request of the running services on this machine."""

    monkeypatch.setattr(
        "app.services.agents.request_places.OPENCLAW_PLANNING_LOCK_PATH",
        tmp_path / "planning.lock",
    )


@pytest.fixture(autouse=True)
def isolated_checkpoint_root(monkeypatch, tmp_path):
    """Give each test its own checkpoint storage.

    Every test database numbers its Sessions from 1, so a root shared between
    tests would let one test load or sweep another's checkpoints.
    """
    checkpoint_root = tmp_path / "checkpoint-root"
    use_checkpoint_root(monkeypatch, checkpoint_root)
    return checkpoint_root


@pytest.fixture(autouse=True)
def isolated_openclaw_binding_root(monkeypatch, tmp_path):
    """Keep ephemeral OpenClaw binding artifacts out of the real temp dir.

    Phase 37 Pre-B-F2B: most historical /tmp binding leftovers were created by
    test runs, two of them carrying copied credential files.
    """
    binding_root = tmp_path / "openclaw-bindings"
    monkeypatch.setenv("ORCHESTRATOR_OPENCLAW_BINDING_ROOT", str(binding_root))
    return binding_root


@pytest.fixture(autouse=True)
def reset_runtime_flags():
    original_force_inline = settings.INLINE_PLANNING
    original_keypair_flag = settings.ALLOW_TEST_KEYPAIR_ENDPOINT
    original_rate_limit_window = settings.AUTH_RATE_LIMIT_WINDOW_SECONDS
    original_rate_limit_attempts = settings.AUTH_RATE_LIMIT_MAX_ATTEMPTS
    original_langfuse_enabled = settings.LANGFUSE_ENABLED
    original_langfuse_public_key = settings.LANGFUSE_PUBLIC_KEY
    original_langfuse_secret_key = settings.LANGFUSE_SECRET_KEY
    original_agent_backend = settings.AGENT_BACKEND
    original_agent_model = settings.AGENT_MODEL
    original_admin_emails = settings.ADMIN_EMAILS

    settings.INLINE_PLANNING = True
    settings.LANGFUSE_ENABLED = False
    settings.LANGFUSE_PUBLIC_KEY = ""
    settings.LANGFUSE_SECRET_KEY = ""
    settings.AGENT_BACKEND = "local_openclaw"
    settings.AGENT_MODEL = "local"
    settings.ADMIN_EMAILS = ""
    from app.services.observability import reset_for_tests

    reset_for_tests()
    clear_auth_rate_limits()

    try:
        yield
    finally:
        settings.INLINE_PLANNING = original_force_inline
        settings.ALLOW_TEST_KEYPAIR_ENDPOINT = original_keypair_flag
        settings.AUTH_RATE_LIMIT_WINDOW_SECONDS = original_rate_limit_window
        settings.AUTH_RATE_LIMIT_MAX_ATTEMPTS = original_rate_limit_attempts
        settings.LANGFUSE_ENABLED = original_langfuse_enabled
        settings.LANGFUSE_PUBLIC_KEY = original_langfuse_public_key
        settings.LANGFUSE_SECRET_KEY = original_langfuse_secret_key
        settings.AGENT_BACKEND = original_agent_backend
        settings.AGENT_MODEL = original_agent_model
        settings.ADMIN_EMAILS = original_admin_emails
        reset_for_tests()
        clear_auth_rate_limits()


@pytest.fixture(autouse=True)
def explicit_resource_enforcement_scope(request, monkeypatch):
    """Keep non-resource provider seams independent of the active ``.env``.

    Marked modules test routing/readiness and provide their own provider
    transports. They do not test workflow identity, budget admission,
    reservation, or settlement, so their intended disabled mode is explicit
    and local to those modules.
    """

    if request.node.get_closest_marker("resource_enforcement_disabled"):
        monkeypatch.setattr(settings, "WORKFLOW_BUDGET_ENFORCEMENT_ENABLED", False)


@pytest.fixture()
def qdrant_memory(monkeypatch):
    """Set QDRANT_URL to ':memory:' for tests that instantiate KnowledgeService via settings."""
    from app.config import settings

    monkeypatch.setattr(settings, "QDRANT_URL", ":memory:")
    monkeypatch.setattr(settings, "EMBEDDING_DIM", 1536)


@pytest.fixture
def db_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)
    try:
        yield TestingSessionLocal
    finally:
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture
def db_session(
    db_session_factory,
    isolated_workspace_root,
) -> Generator[Session, None, None]:
    db = db_session_factory()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def api_app(
    db_session_factory,
    isolated_workspace_root,
) -> Generator[FastAPI, None, None]:
    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")

    def override_get_db():
        db = db_session_factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield app
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def api_client(api_app) -> Generator[TestClient, None, None]:
    client = TestClient(api_app)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def authenticated_client(api_app) -> Generator[TestClient, None, None]:
    fake_user = User(
        id=1,
        email="regression@example.com",
        hashed_password="not-used",
        is_active=True,
    )

    def override_current_user():
        return fake_user

    api_app.dependency_overrides[get_current_user] = override_current_user
    api_app.dependency_overrides[get_current_active_user] = override_current_user

    client = TestClient(api_app)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture
def small_source_budget(monkeypatch):
    """Show Planning little source, so that a few kilobytes are already partial."""

    from app.services.orchestration.planning import source_materialization

    monkeypatch.setattr(source_materialization, "MAX_SOURCE_CONTENT_TOTAL_CHARS", 5000)
