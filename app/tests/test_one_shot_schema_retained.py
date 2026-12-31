"""The retired one-shot tables: schema, migrations and guards stay verified.

P52-ARCH-12 removed the code that wrote them. Migrations 057 and 058 still run on
every database, and rows a deployment may have stay immutable evidence.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import shutil
import sqlite3
import uuid

import pytest
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateTable

from app.db_migrations import (
    MIGRATIONS,
    _SQL_TOKEN,
    _sql_tokens,
    _verify_058_exact_sqlite_schema,
    run_schema_migrations,
)
from app.models import (
    Base,
    ExecutorLaunchIntent,
    OneShotExecutionAuthorization,
    Project,
    Session as SessionModel,
    Task,
    TaskExecution,
    TaskStatus,
)

MIGRATION_057, MIGRATION_058 = (
    next(migration for migration in MIGRATIONS if migration.version == version)
    for version in (
        "057_one_shot_execution_authorization",
        "058_one_shot_atomic_claim",
    )
)
ONE_SHOT_TABLES = {
    "one_shot_execution_authorizations",
    "executor_launch_intents",
    "one_shot_authorization_claims",
}
DIGEST = "a" * 64


def _engine(path: Path, *, timeout: float = 5.0):
    """Mirror the production SQLite connection policy on a temporary file."""

    engine = create_engine(
        f"sqlite:///{path}",
        connect_args={"check_same_thread": False, "timeout": timeout},
    )

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_connection, _):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
        cursor.close()

    return engine


@pytest.fixture
def stored(tmp_path: Path):
    path = tmp_path / "stored.db"
    engine = _engine(path)
    Base.metadata.create_all(bind=engine)
    run_schema_migrations(engine, (MIGRATION_057, MIGRATION_058))
    db = sessionmaker(autoflush=False, bind=engine)()
    try:
        yield path, engine, db
    finally:
        db.close()
        engine.dispose()


def _issue(db):
    """One authorization and its intent, as the retired route stored them."""

    now = datetime.now(timezone.utc).replace(microsecond=0)
    project = Project(name="retained")
    db.add(project)
    db.flush()
    session = SessionModel(
        project_id=project.id, name="retained", status="pending", instance_id="one"
    )
    task = Task(project_id=project.id, title="retained", status=TaskStatus.PENDING)
    db.add_all([session, task])
    db.flush()
    execution = TaskExecution(
        session_id=session.id,
        task_id=task.id,
        attempt_number=1,
        status=TaskStatus.PENDING,
    )
    db.add(execution)
    db.flush()
    owner = {
        "project_id": project.id,
        "session_id": session.id,
        "session_instance_id": session.instance_id,
        "task_id": task.id,
        "task_execution_id": execution.id,
    }
    authorization = OneShotExecutionAuthorization(
        authorization_uuid=str(uuid.uuid4()),
        identity_schema_version="one-shot-authorization-identity/v1",
        policy_version="one-shot-authorization-policy/v1",
        **owner,
        source_revision_identity="git:9d5a1c0e",
        source_snapshot_digest=DIGEST,
        candidate_uuid=str(uuid.uuid4()),
        candidate_initial_digest=DIGEST,
        execution_profile_id="executor-contained-planning",
        execution_profile_version="v1",
        operation_scope_id="restricted-python-workspace",
        operation_scope_version="1",
        operation_scope_digest=DIGEST,
        operator_approval_id="approval",
        operator_identity="operator@example.test",
        operator_approval_decision="APPROVED",
        operator_approved_at=now - timedelta(seconds=1),
        issued_at=now,
        expires_at=now + timedelta(minutes=10),
        identity_sha256=DIGEST,
        state="AUTHORIZED",
        created_at=now,
    )
    db.add(authorization)
    db.flush()
    intent = ExecutorLaunchIntent(
        intent_uuid=str(uuid.uuid4()),
        authorization_uuid=authorization.authorization_uuid,
        **owner,
        attempt_idempotency_key=DIGEST,
        request_payload_sha256=DIGEST,
        state="NOT_DISPATCHABLE",
        created_at=now,
    )
    db.add(intent)
    db.commit()
    return authorization, intent


def _states(path: Path) -> tuple[str, str, int]:
    with sqlite3.connect(path) as raw:
        return raw.execute(
            "SELECT (SELECT state FROM one_shot_execution_authorizations), "
            "(SELECT state FROM executor_launch_intents), "
            "(SELECT COUNT(*) FROM one_shot_authorization_claims)"
        ).fetchone()


_CLAIM = """INSERT INTO one_shot_authorization_claims (claim_uuid,
    authorization_uuid, intent_uuid, task_execution_id, identity_sha256,
    attempt_idempotency_key, request_payload_sha256, claimed_at)
    SELECT 'receipt', authorization_uuid, intent_uuid, task_execution_id, ?,
    attempt_idempotency_key, request_payload_sha256, ?
    FROM executor_launch_intents WHERE authorization_uuid = ?"""


def _f1a_shaped_database(path: Path):
    """Create the exact F1a (057) intent CHECK and no 058 receipt table."""

    engine = _engine(path)
    Base.metadata.create_all(
        engine,
        tables=[
            table
            for table in Base.metadata.sorted_tables
            if table.name not in ONE_SHOT_TABLES
        ],
    )
    OneShotExecutionAuthorization.__table__.create(engine)
    intent_table = ExecutorLaunchIntent.__table__
    ddl = str(CreateTable(intent_table).compile(engine))
    widened = "CHECK (state IN ('NOT_DISPATCHABLE', 'READY'))"
    assert widened in ddl
    with engine.begin() as connection:
        connection.exec_driver_sql(
            ddl.replace(widened, "CHECK (state = 'NOT_DISPATCHABLE')")
        )
    for index in intent_table.indexes:
        index.create(engine)
    run_schema_migrations(engine, (MIGRATION_057,))
    return engine


def _intent_check_sql(engine) -> str:
    with engine.connect() as connection:
        return connection.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE name = 'executor_launch_intents'"
        ).scalar_one()


def test_existing_schema_migration_adds_new_tables(tmp_path: Path):
    engine = _engine(tmp_path / "existing-schema.db")
    new_tables = {
        "one_shot_execution_authorizations",
        "executor_launch_intents",
    }
    existing_tables = [
        table for table in Base.metadata.sorted_tables if table.name not in new_tables
    ]
    Base.metadata.create_all(engine, tables=existing_tables)
    try:
        run_schema_migrations(engine, (MIGRATION_057,))
        assert new_tables <= set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_partial_schema_is_rejected_without_recording_success(tmp_path: Path):
    engine = _engine(tmp_path / "partial-schema.db")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE one_shot_execution_authorizations "
            "(authorization_uuid VARCHAR(36) PRIMARY KEY)"
        )
    try:
        with pytest.raises((RuntimeError, SQLAlchemyError)):
            run_schema_migrations(engine, (MIGRATION_057,))
        with engine.begin() as connection:
            applied = connection.exec_driver_sql(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = ?",
                ("057_one_shot_execution_authorization",),
            ).scalar_one()
        assert applied == 0
    finally:
        engine.dispose()


def test_missing_check_constraint_is_rejected_without_recording_success(
    tmp_path: Path,
):
    engine = _engine(tmp_path / "missing-check.db")
    new_tables = {
        "one_shot_execution_authorizations",
        "executor_launch_intents",
    }
    existing_tables = [
        table for table in Base.metadata.sorted_tables if table.name not in new_tables
    ]
    Base.metadata.create_all(engine, tables=existing_tables)
    auth_table = OneShotExecutionAuthorization.__table__
    ddl = str(CreateTable(auth_table).compile(engine))
    ddl = re.sub(
        r"\s*CONSTRAINT ck_one_shot_auth_approved CHECK "
        r"\(operator_approval_decision = 'APPROVED'\),?",
        "",
        ddl,
    )
    ddl = re.sub(r",\s*,", ",", ddl)
    ddl = re.sub(r",\s*\)", "\n)", ddl)
    with engine.begin() as connection:
        connection.exec_driver_sql(ddl)
    for index in auth_table.indexes:
        index.create(engine, checkfirst=True)
    try:
        with pytest.raises(RuntimeError, match="missing checks"):
            run_schema_migrations(engine, (MIGRATION_057,))
        with engine.begin() as connection:
            applied = connection.exec_driver_sql(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = ?",
                ("057_one_shot_execution_authorization",),
            ).scalar_one()
        assert applied == 0
    finally:
        engine.dispose()


def test_migration_058_preserves_a_stored_intent(tmp_path):
    path = tmp_path / "f1a.db"
    engine = _f1a_shaped_database(path)
    db = sessionmaker(bind=engine)()
    try:
        _issue(db)
        assert "'READY'" not in _intent_check_sql(engine)
        run_schema_migrations(engine, (MIGRATION_057, MIGRATION_058))
        assert "'READY'" in _intent_check_sql(engine)
        assert _states(path) == ("AUTHORIZED", "NOT_DISPATCHABLE", 0)
    finally:
        db.close()
        engine.dispose()


def test_failed_058_upgrade_rolls_back_rebuild_without_recording(tmp_path, monkeypatch):
    import app.db_migrations as db_migrations

    path = tmp_path / "f1a-failed.db"
    engine = _f1a_shaped_database(path)
    db = sessionmaker(bind=engine)()
    try:
        _, intent = _issue(db)
        original = db_migrations._058_trigger_statements
        monkeypatch.setattr(
            db_migrations,
            "_058_trigger_statements",
            lambda: original() + ("SELECT * FROM no_such_table_058",),
        )
        with pytest.raises(SQLAlchemyError):
            run_schema_migrations(engine, (MIGRATION_057, MIGRATION_058))

        assert "'READY'" not in _intent_check_sql(engine)
        with engine.connect() as connection:
            tables = {
                row[0]
                for row in connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            recorded = connection.exec_driver_sql(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = ?",
                (MIGRATION_058.version,),
            ).scalar_one()
        assert "executor_launch_intents_058_staging" not in tables
        assert "one_shot_authorization_claims" not in tables
        assert recorded == 0
        with sqlite3.connect(path) as raw:
            assert raw.execute(
                "SELECT state, attempt_idempotency_key FROM executor_launch_intents"
            ).fetchall() == [("NOT_DISPATCHABLE", intent.attempt_idempotency_key)]
    finally:
        db.close()
        engine.dispose()


def test_failed_058_keeps_original_error_when_transaction_already_ended(
    tmp_path, monkeypatch
):
    import app.db_migrations as db_migrations

    engine = _f1a_shaped_database(tmp_path / "f1a-ended.db")
    original = db_migrations._058_trigger_statements
    monkeypatch.setattr(
        db_migrations,
        "_058_trigger_statements",
        lambda: original() + ("COMMIT", "SELECT * FROM no_such_table_058"),
    )
    try:
        with pytest.raises(SQLAlchemyError, match="no_such_table_058"):
            run_schema_migrations(engine, (MIGRATION_057, MIGRATION_058))
        with engine.connect() as connection:
            recorded = connection.exec_driver_sql(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = ?",
                (MIGRATION_058.version,),
            ).scalar_one()
        assert recorded == 0
    finally:
        engine.dispose()


def test_fresh_create_all_then_full_migration_chain_verifies(tmp_path):
    engine = _engine(tmp_path / "fresh.db")
    try:
        Base.metadata.create_all(bind=engine)
        run_schema_migrations(engine)
        with engine.connect() as connection:
            versions = {
                row[0]
                for row in connection.exec_driver_sql(
                    "SELECT version FROM schema_migrations"
                )
            }
        assert {MIGRATION_057.version, MIGRATION_058.version} <= versions
        assert "'READY'" in _intent_check_sql(engine)
    finally:
        engine.dispose()


def test_migration_replay_reverifies_and_rejects_a_missing_guard(stored):
    _, engine, _ = stored
    run_schema_migrations(engine, (MIGRATION_057, MIGRATION_058))
    run_schema_migrations(engine, (MIGRATION_057, MIGRATION_058))
    with engine.begin() as connection:
        recorded = connection.exec_driver_sql(
            "SELECT COUNT(*) FROM schema_migrations WHERE version = ?",
            (MIGRATION_058.version,),
        ).scalar_one()
        connection.exec_driver_sql("DROP TRIGGER trg_one_shot_claim_requires_ready")
    assert recorded == 1
    with pytest.raises(RuntimeError, match="058 one-shot claim trigger"):
        run_schema_migrations(engine, (MIGRATION_057, MIGRATION_058))


def test_sql_tokenizer_covers_unicode_and_preserves_literals_and_identifiers():
    sql = (
        "alpha \t\u00a0beta\n\u0085gamma\u2028delta "
        "'s\u00a0t' \"q\u0085r\" `b\u2028c` [br\u00a0acket]"
    )
    matches = list(_SQL_TOKEN.finditer(sql))
    cursor = 0
    for match in matches:
        assert set(sql[cursor : match.start()]) <= set(" \t\n\f\r")
        cursor = match.end()
    assert set(sql[cursor:]) <= set(" \t\n\f\r")
    assert _sql_tokens(sql) == [
        "alpha",
        "\u00a0",
        "beta",
        "\u0085",
        "gamma",
        "\u2028",
        "delta",
        "'s\u00a0t'",
        '"q\u0085r"',
        "`b\u2028c`",
        "[br\u00a0acket]",
    ]


def _init_db(engine, monkeypatch):
    """Run the real app.database.init_db() against a temporary engine."""

    import app.database as database

    monkeypatch.setattr(database, "engine", engine)
    database.init_db()


def _one_shot_master(engine):
    with engine.connect() as connection:
        return connection.exec_driver_sql(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE tbl_name IN (?, ?, ?) ORDER BY type, name",
            tuple(sorted(ONE_SHOT_TABLES)),
        ).fetchall()


def _one_shot_rows(path: Path):
    raw = sqlite3.connect(path)
    try:
        return {
            table: sorted(raw.execute(f"SELECT * FROM {table}").fetchall())
            for table in sorted(ONE_SHOT_TABLES)
        }
    finally:
        raw.close()


def _schema_shape(path: Path, monkeypatch, shape: str):
    """Build the fresh-create or the 057-rebuilt 058 schema through init_db().

    Both shapes hold one issued authorization; the migrated shape issues it
    before 058 runs, so the rebuild has a real intent row to preserve.
    """

    if shape == "fresh":
        engine = _engine(path)
        _init_db(engine, monkeypatch)
    else:
        engine = _f1a_shaped_database(path)
    db = sessionmaker(bind=engine)()
    try:
        _issue(db)
    finally:
        db.close()
    if shape == "migrated":
        _init_db(engine, monkeypatch)
    return engine


@pytest.mark.parametrize("shape", ["fresh", "migrated"])
def test_init_db_schema_verifies_exactly_and_replays_stably(
    tmp_path, monkeypatch, shape
):
    path = tmp_path / f"{shape}.db"
    engine = _schema_shape(path, monkeypatch, shape)
    try:
        _verify_058_exact_sqlite_schema(engine)
        schema, rows = _one_shot_master(engine), _one_shot_rows(path)
        assert len(rows["executor_launch_intents"]) == 1

        _init_db(engine, monkeypatch)

        assert _one_shot_master(engine) == schema
        assert _one_shot_rows(path) == rows
        with engine.connect() as connection:
            assert (
                connection.exec_driver_sql(
                    "SELECT COUNT(*) FROM schema_migrations WHERE version = ?",
                    (MIGRATION_058.version,),
                ).scalar_one()
                == 1
            )
    finally:
        engine.dispose()


def test_migrated_schema_differs_from_fresh_only_by_m1_02_forms(tmp_path, monkeypatch):
    fresh = _schema_shape(tmp_path / "fresh.db", monkeypatch, "fresh")
    migrated = _schema_shape(tmp_path / "migrated.db", monkeypatch, "migrated")
    try:
        f = {(row[0], row[1]): row for row in _one_shot_master(fresh)}
        m = {(row[0], row[1]): row for row in _one_shot_master(migrated)}
    finally:
        fresh.dispose()
        migrated.dispose()
    table = ("table", "executor_launch_intents")
    trigger = ("trigger", "trg_executor_launch_intent_no_delete")
    assert set(f) == set(m)
    assert {key for key in f if f[key] != m[key]} == {table, trigger}
    # SQLite quotes the name when 058 renames the staging table.
    assert f[table][3].startswith("CREATE TABLE executor_launch_intents (")
    assert m[table][3].startswith('CREATE TABLE "executor_launch_intents" (')
    assert f[table][3][len("CREATE TABLE executor_launch_intents") :] == (
        m[table][3][len('CREATE TABLE "executor_launch_intents"') :]
    )
    # 057's text survives a fresh build; the rebuild recreates 058's text.
    assert f[trigger][3] != m[trigger][3]
    assert f[trigger][3].split() == m[trigger][3].split()


def test_exact_verification_is_read_only(tmp_path, monkeypatch):
    path = tmp_path / "ro.db"
    _schema_shape(path, monkeypatch, "migrated").dispose()
    engine = create_engine(f"sqlite:///{path}")

    @event.listens_for(engine, "connect")
    def _query_only(dbapi_connection, _):
        dbapi_connection.execute("PRAGMA query_only=ON")

    try:
        MIGRATION_057.verify(engine)
        MIGRATION_058.verify(engine)
        with pytest.raises(OperationalError, match="readonly"):
            with engine.begin() as connection:
                connection.exec_driver_sql("CREATE TABLE f05_write_probe (x)")
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def one_shot_schema_templates(tmp_path_factory):
    """One disposable database per schema shape; each mutant copies one."""

    root = tmp_path_factory.mktemp("f05-templates")
    templates = {}
    with pytest.MonkeyPatch.context() as monkeypatch:
        for shape in ("fresh", "migrated"):
            path = root / f"{shape}.db"
            engine = _schema_shape(path, monkeypatch, shape)
            _verify_058_exact_sqlite_schema(engine)
            engine.dispose()
            assert not Path(f"{path}-wal").exists()
            templates[shape] = path
    return templates


_TRIGGER = "058 one-shot claim trigger is missing or invalid: "


_TABLE = "058 one-shot claim table is missing or invalid: "


_INDEX = "058 one-shot claim index is missing or invalid: "


_UNEXPECTED = "058 one-shot claim schema has an unexpected "


F05_MUTANTS = (
    (
        "when0-receipt-requires-ready",
        "trg_one_shot_claim_requires_ready",
        "WHEN NOT EXISTS",
        "WHEN 0 AND NOT EXISTS",
        _TRIGGER + "trg_one_shot_claim_requires_ready",
    ),
    (
        "when0-receipt-no-delete",
        "trg_one_shot_claim_no_delete",
        "BEGIN",
        "WHEN 0 BEGIN",
        _TRIGGER + "trg_one_shot_claim_no_delete",
    ),
    (
        "when0-057-authorization-no-delete",
        "trg_one_shot_auth_no_delete",
        "BEGIN",
        "WHEN 0 BEGIN",
        _TRIGGER + "trg_one_shot_auth_no_delete",
    ),
    (
        "trigger-removed",
        "trg_executor_launch_intent_no_delete",
        None,
        None,
        _TRIGGER + "trg_executor_launch_intent_no_delete",
    ),
    (
        "raise-removed",
        "trg_one_shot_claim_immutable",
        "SELECT RAISE(ABORT, 'one-shot claim receipt is immutable');",
        "SELECT 1;",
        _TRIGGER + "trg_one_shot_claim_immutable",
    ),
    (
        "raise-abort-to-ignore",
        "trg_executor_launch_intent_no_delete",
        "RAISE(ABORT, 'executor launch intent evidence is retained')",
        "RAISE(IGNORE)",
        _TRIGGER + "trg_executor_launch_intent_no_delete",
    ),
    (
        "protected-column-unguarded",
        "trg_executor_launch_intent_immutable",
        "NEW.task_execution_id IS NOT OLD.task_execution_id OR",
        "",
        _TRIGGER + "trg_executor_launch_intent_immutable",
    ),
    (
        "transition-guard-and-to-or",
        "trg_executor_launch_intent_immutable",
        "OLD.state = 'NOT_DISPATCHABLE' AND NEW.state = 'READY'",
        "OLD.state = 'NOT_DISPATCHABLE' OR NEW.state = 'READY'",
        _TRIGGER + "trg_executor_launch_intent_immutable",
    ),
    (
        # Keeps every substring the pre-F-05 verifier looked for.
        "expiry-guard-bypassed-substring-preserving",
        "trg_one_shot_auth_immutable_state_guard",
        "NEW.state_changed_at < OLD.expires_at",
        "NEW.state_changed_at < OLD.expires_at OR 1",
        _TRIGGER + "trg_one_shot_auth_immutable_state_guard",
    ),
    (
        "string-literal-to-quoted-identifier",
        "trg_one_shot_claim_requires_ready",
        "auth.state = 'CLAIMED'",
        'auth.state = "CLAIMED"',
        _TRIGGER + "trg_one_shot_claim_requires_ready",
    ),
    (
        # Equivalent SQL, but quoting is accepted only for the renamed table.
        "quoted-identifier-outside-allowance",
        "trg_one_shot_claim_immutable",
        "ON one_shot_authorization_claims",
        'ON "one_shot_authorization_claims"',
        _TRIGGER + "trg_one_shot_claim_immutable",
    ),
    (
        # Keeps the 'READY' substring the pre-F-05 verifier looked for.
        "intent-state-check-widened",
        "executor_launch_intents",
        "CHECK (state IN ('NOT_DISPATCHABLE', 'READY'))",
        "CHECK (state IN ('NOT_DISPATCHABLE', 'READY', 'DISPATCHED'))",
        _TABLE + "executor_launch_intents",
    ),
    (
        "receipt-digest-check-weakened",
        "one_shot_authorization_claims",
        "CHECK (length(identity_sha256) = 64 AND identity_sha256 = lower(identity_sha256))",
        "CHECK (length(identity_sha256) = 64)",
        _TABLE + "one_shot_authorization_claims",
    ),
    (
        "authorization-terminal-shape-weakened",
        "one_shot_execution_authorizations",
        "(state = 'CLAIMED' AND state_changed_at IS NOT NULL)",
        "(state = 'CLAIMED')",
        _TABLE + "one_shot_execution_authorizations",
    ),
    (
        "receipt-foreign-key-cascade",
        "one_shot_authorization_claims",
        "REFERENCES executor_launch_intents (intent_uuid) ON DELETE RESTRICT",
        "REFERENCES executor_launch_intents (intent_uuid) ON DELETE CASCADE",
        _TABLE + "one_shot_authorization_claims",
    ),
    (
        "intent-index-removed",
        "ix_executor_launch_intents_state_created",
        None,
        None,
        _INDEX + "ix_executor_launch_intents_state_created",
    ),
    (
        "authorization-index-removed",
        "ix_one_shot_auth_candidate",
        None,
        None,
        _INDEX + "ix_one_shot_auth_candidate",
    ),
    (
        "intent-index-column-order",
        "ix_executor_launch_intents_state_created",
        "(state, created_at)",
        "(created_at, state)",
        _INDEX + "ix_executor_launch_intents_state_created",
    ),
    (
        "intent-index-made-partial",
        "ix_executor_launch_intents_state_created",
        "(state, created_at)",
        "(state, created_at) WHERE state = 'READY'",
        _INDEX + "ix_executor_launch_intents_state_created",
    ),
    (
        # Would silently drop receipt inserts while the claim still commits.
        "unexpected-receipt-trigger",
        None,
        None,
        "CREATE TRIGGER trg_f05_extra BEFORE INSERT ON one_shot_authorization_claims "
        "BEGIN SELECT RAISE(IGNORE); END",
        _UNEXPECTED + "trigger: trg_f05_extra",
    ),
    (
        "unexpected-intent-index",
        None,
        None,
        "CREATE INDEX ix_f05_extra ON executor_launch_intents (created_at)",
        _UNEXPECTED + "index: ix_f05_extra",
    ),
    (
        "unicode-nbsp-inside-authorization-state-check",
        "one_shot_execution_authorizations",
        "state IN",
        "state\u00a0IN",
        _TABLE + "one_shot_execution_authorizations",
    ),
    (
        "unicode-nbsp-between-as-and-alias",
        "trg_one_shot_claim_requires_ready",
        "AS auth",
        "AS\u00a0auth",
        _TRIGGER + "trg_one_shot_claim_requires_ready",
    ),
    (
        "unicode-nel-inside-intent-state-check",
        "executor_launch_intents",
        "state IN",
        "state\u0085IN",
        _TABLE + "executor_launch_intents",
    ),
    (
        "unicode-line-separator-inside-authorization-state-check",
        "one_shot_execution_authorizations",
        "state IN",
        "state\u2028IN",
        _TABLE + "one_shot_execution_authorizations",
    ),
)


def _mutate_one_shot_schema(path: Path, name, old, new) -> None:
    raw = sqlite3.connect(path, isolation_level=None)
    try:
        if name is None:
            raw.execute(new)
            return
        kind, sql = raw.execute(
            "SELECT type, sql FROM sqlite_master WHERE name = ?", (name,)
        ).fetchone()
        if old is None:
            raw.execute(f"DROP {kind.upper()} {name}")
            return
        assert sql.count(old) == 1, (name, old)
        mutated = sql.replace(old, new)
        if kind == "table":
            raw.execute("PRAGMA writable_schema=ON")
            raw.execute(
                "UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = ?",
                (mutated, name),
            )
            raw.execute("PRAGMA writable_schema=OFF")
        else:
            raw.execute(f"DROP {kind.upper()} {name}")
            raw.execute(mutated)
    finally:
        raw.close()


@pytest.mark.parametrize("shape", ["fresh", "migrated"])
@pytest.mark.parametrize("mutant", F05_MUTANTS, ids=[m[0] for m in F05_MUTANTS])
def test_exact_verifier_rejects_weakened_one_shot_schema(
    one_shot_schema_templates, tmp_path, shape, mutant
):
    _, name, old, new, error = mutant
    path = tmp_path / "mutant.db"
    shutil.copyfile(one_shot_schema_templates[shape], path)
    before = _one_shot_master_raw(path)
    _mutate_one_shot_schema(path, name, old, new)
    assert _one_shot_master_raw(path) != before
    engine = _engine(path)
    try:
        with pytest.raises(RuntimeError) as rejected:
            _verify_058_exact_sqlite_schema(engine)
        assert str(rejected.value) == error
        # The startup replay path refuses it too (057 or 058 verification).
        with pytest.raises(RuntimeError, match=r"^05[78] one-shot"):
            run_schema_migrations(engine, (MIGRATION_057, MIGRATION_058))
    finally:
        engine.dispose()


def _one_shot_master_raw(path: Path):
    raw = sqlite3.connect(path)
    try:
        return raw.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    finally:
        raw.close()


def _raw_fails(path: Path, statement: str, parameters=()):
    with sqlite3.connect(path) as raw:
        raw.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.DatabaseError):
            raw.execute(statement, parameters)


def test_claimed_ready_and_receipt_rows_are_immutable(stored):
    path, _, db = stored
    authorization, _ = _issue(db)
    uuid_ = authorization.authorization_uuid
    on_time = authorization.issued_at.strftime("%Y-%m-%d %H:%M:%S.%f")
    with sqlite3.connect(path) as raw:
        raw.execute(
            "UPDATE one_shot_execution_authorizations SET state = 'CLAIMED', "
            "state_changed_at = ? WHERE authorization_uuid = ?",
            (on_time, uuid_),
        )
        raw.execute(
            "UPDATE executor_launch_intents SET state = 'READY' "
            "WHERE authorization_uuid = ?",
            (uuid_,),
        )
        raw.execute(_CLAIM, (DIGEST, on_time, uuid_))

    for statement in (
        "UPDATE one_shot_execution_authorizations SET state = 'AUTHORIZED', "
        "state_changed_at = NULL WHERE authorization_uuid = ?",
        "UPDATE one_shot_execution_authorizations SET state = 'REVOKED', "
        "revoked_by = 'x' WHERE authorization_uuid = ?",
        "UPDATE one_shot_execution_authorizations SET candidate_initial_digest = "
        "'" + "d" * 64 + "' WHERE authorization_uuid = ?",
        "UPDATE executor_launch_intents SET state = 'NOT_DISPATCHABLE' "
        "WHERE authorization_uuid = ?",
        "UPDATE executor_launch_intents SET attempt_idempotency_key = "
        "'" + "d" * 64 + "' WHERE authorization_uuid = ?",
        "UPDATE executor_launch_intents SET state = 'READY' "
        "WHERE authorization_uuid = ?",
        "DELETE FROM executor_launch_intents WHERE authorization_uuid = ?",
        "DELETE FROM one_shot_execution_authorizations WHERE authorization_uuid = ?",
        "UPDATE one_shot_authorization_claims SET claimed_at = claimed_at "
        "WHERE authorization_uuid = ?",
        "DELETE FROM one_shot_authorization_claims WHERE authorization_uuid = ?",
    ):
        _raw_fails(path, statement, (uuid_,))
    assert _states(path) == ("CLAIMED", "READY", 1)


def test_illegal_transitions_are_rejected_by_sqlite_guards(stored):
    path, _, db = stored
    identity, _ = _issue(db)
    uuid_ = identity.authorization_uuid
    late = (identity.expires_at + timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S.%f")
    on_time = identity.issued_at.strftime("%Y-%m-%d %H:%M:%S.%f")

    # READY before CLAIMED, CLAIMED after expiry or with a revoker, and a
    # receipt without CLAIMED/READY are all refused.
    _raw_fails(
        path,
        "UPDATE executor_launch_intents SET state = 'READY' "
        "WHERE authorization_uuid = ?",
        (uuid_,),
    )
    _raw_fails(
        path,
        "UPDATE one_shot_execution_authorizations SET state = 'CLAIMED', "
        "state_changed_at = ? WHERE authorization_uuid = ?",
        (late, uuid_),
    )
    _raw_fails(
        path,
        "UPDATE one_shot_execution_authorizations SET state = 'CLAIMED', "
        "state_changed_at = ?, revoked_by = 'x' WHERE authorization_uuid = ?",
        (on_time, uuid_),
    )
    _raw_fails(
        path,
        "UPDATE executor_launch_intents SET state = 'SENDING' "
        "WHERE authorization_uuid = ?",
        (uuid_,),
    )
    _raw_fails(path, _CLAIM, (DIGEST, on_time, uuid_))
    assert _states(path) == ("AUTHORIZED", "NOT_DISPATCHABLE", 0)


@pytest.mark.parametrize(
    ("profile", "context", "refused"),
    [
        ("executor-contained-planning/v1", None, True),
        ("full_lifecycle", {"one_shot_authorization_uuid": "anything"}, True),
        ("full_lifecycle", {"source": "queue"}, False),
        ("full_lifecycle", None, False),
    ],
)
def test_a_one_shot_delivery_never_reaches_normal_execution(
    stored, monkeypatch, profile, context, refused
):
    from app.tasks import worker

    _, engine, db = stored
    authorization, _ = _issue(db)
    task = db.get(Task, authorization.task_id)
    task.execution_profile = profile
    db.commit()
    monkeypatch.setattr(worker, "get_db_session", sessionmaker(bind=engine))

    result = worker._refuse_retired_one_shot(task.id, context)

    assert (result is not None) is refused
    if refused:
        assert result["one_shot"] == {"status": "REFUSED", "reason": "ROUTE_RETIRED"}


def test_an_unknown_task_profile_is_not_taken_for_a_normal_one(monkeypatch):
    from app.tasks import worker

    def unavailable():
        raise OperationalError("SELECT", {}, sqlite3.OperationalError("locked"))

    monkeypatch.setattr(worker, "get_db_session", unavailable)
    with pytest.raises(OperationalError):
        worker._refuse_retired_one_shot(1, None)
