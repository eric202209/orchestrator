"""P48-BASELINE-01: the suite never reaches product checkpoint storage.

The nested runs name a synthetic product folder through ``CHECKPOINT_DIR``.
Without the suite's isolation that folder is written to and swept, so these
tests fail without ever involving the real one.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from app.config import BASE_DIR, settings
from app.models import Project
from app.models import Session as SessionModel
from app.services.workspace.checkpoint_service import CheckpointService

PRODUCT_ROOTS = (
    BASE_DIR / "checkpoints",
    Path("/root/.openclaw/workspace/vault/projects/orchestrator/checkpoints"),
)

PROBE = """
import os
import subprocess
import sys
from pathlib import Path

import pytest

from app.config import Settings, settings
from app.services.workspace.checkpoint_service import CheckpointService

PRODUCT = Path(os.environ["PROBE_PRODUCT_ROOT"])
AT_COLLECTION = settings.CHECKPOINT_DIR


@pytest.fixture(scope="module")
def at_module_scope():
    return settings.CHECKPOINT_DIR


def test_every_resolution_avoids_the_product_root(at_module_scope):
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "from app.config import settings; print(settings.CHECKPOINT_DIR)",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    resolved = {
        "collection": AT_COLLECTION,
        "module fixture": at_module_scope,
        "test": settings.CHECKPOINT_DIR,
        "new settings": Settings().CHECKPOINT_DIR,
        "child process": child,
    }
    assert {k: v for k, v in resolved.items() if Path(v) == PRODUCT} == {}
    Path(os.environ["PROBE_ROOT_OUT"]).write_text(AT_COLLECTION)


def test_write_lands_in_isolated_storage(db_session):
    service = CheckpointService(db_session)
    service.save_checkpoint(7, "autosave_latest", {"probe": True}, step_results=[])
    assert list(Path(settings.CHECKPOINT_DIR).glob("session_7_*.json"))
    assert service.load_checkpoint(7, "autosave_latest")


def test_another_tests_or_products_checkpoint_is_not_visible(db_session):
    assert CheckpointService(db_session).list_checkpoints(7) == []


def test_sweep_and_delete_reach_only_isolated_storage(db_session):
    service = CheckpointService(db_session)
    service.delete_all_checkpoints(7)
    service.cleanup_orphaned_checkpoints()
"""


def _seed_session(db) -> SessionModel:
    project = Project(name="p48-baseline01")
    db.add(project)
    db.flush()
    session = SessionModel(project_id=project.id, name="isolation")
    db.add(session)
    db.commit()
    return session


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    return {
        str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_default_run_ignores_and_preserves_a_configured_product_root(tmp_path):
    product = tmp_path / "product-checkpoints"
    (product / "session_900001").mkdir(parents=True)
    (product / "session_7_autosave_latest.json").write_text('{"product": true}')
    (product / "session_900001" / "kept.json").write_text('{"product": true}')
    before = _snapshot(product)
    probe = tmp_path / "test_probe.py"
    probe.write_text(PROBE)
    root_out = tmp_path / "isolated-root.txt"

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-c",
            str(BASE_DIR / "pytest.ini"),
            "-p",
            "app.tests.conftest",
            str(probe),
        ],
        cwd=tmp_path,
        env={
            **os.environ,
            "PYTHONPATH": str(BASE_DIR),
            "CHECKPOINT_DIR": str(product),
            "PROBE_PRODUCT_ROOT": str(product),
            "PROBE_ROOT_OUT": str(root_out),
        },
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert _snapshot(product) == before, completed.stdout
    assert completed.returncode == 0, completed.stdout + completed.stderr
    nested_root = Path(root_out.read_text())
    assert nested_root != Path(os.environ["CHECKPOINT_DIR"]), "processes share a root"
    assert not nested_root.exists(), "isolated storage outlives its run"


def test_this_process_resolves_no_product_root(db_session, tmp_path):
    service = CheckpointService(db_session)
    roots = {Path(p).resolve() for p in service._candidate_checkpoint_roots()}
    roots |= {
        Path(settings.CHECKPOINT_DIR).resolve(),
        Path(CheckpointService.LEGACY_CHECKPOINT_DIR).resolve(),
        Path(os.environ["CHECKPOINT_DIR"]).resolve(),
    }

    assert service.checkpoint_dir.is_relative_to(tmp_path.resolve())
    assert roots.isdisjoint(path.resolve() for path in PRODUCT_ROOTS)


def test_explicit_test_storage_still_wins(db_session, monkeypatch, tmp_path):
    session = _seed_session(db_session)
    explicit = tmp_path / "explicit"
    monkeypatch.setattr(settings, "CHECKPOINT_DIR", str(explicit))

    CheckpointService(db_session).save_checkpoint(
        session.id, "named", {"probe": True}, step_results=[]
    )

    assert (explicit / f"session_{session.id}_named.json").is_file()


def test_removing_the_environment_value_does_not_restore_the_product_root(
    db_session, monkeypatch, tmp_path
):
    monkeypatch.delenv("CHECKPOINT_DIR", raising=False)

    checkpoint_dir = CheckpointService(db_session).checkpoint_dir
    assert checkpoint_dir.is_relative_to(tmp_path.resolve())
