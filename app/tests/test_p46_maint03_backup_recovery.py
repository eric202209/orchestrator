"""P46-MAINT-03: the documented backup set recovers a held Change Set.

Disposable artifact recovery at the original paths, with an application-level
accept. Not a full deployment restore.
"""

from __future__ import annotations

import shutil
import sqlite3

import pytest

from app.tests.test_p46d04_canonical_lifecycle_reliability import (
    _accept,
    _launcher,
    world,  # noqa: F401 - pytest fixture
)
from scripts.maintenance.dogfood_backup import run_backup
from scripts.maintenance.dogfood_restore import restore_run

ACCEPTED = "def value():\n    return 2\n"


def _files(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("control_copied", [True, False])
def test_held_change_set_recovery_needs_the_control_directory(
    world,  # noqa: F811
    db_session_factory,
    isolated_runtime_root,
    tmp_path,
    monkeypatch,
    control_copied,
):
    """The helper saves the database; the operator copies the directories."""

    _launcher(monkeypatch)
    world.run()
    assert world.state()["review"]["held_for_review"] is True

    control_root = isolated_runtime_root / "control"
    originals = {
        "control": control_root,
        "workspace": world.workspace,
    }
    contents = {name: _files(path) for name, path in originals.items()}
    assert any(
        "/change-sets/" in name and name.endswith("files/calculator.py")
        for name in contents["control"]
    )
    assert any("/events/" in name for name in contents["control"])

    # Database: the real helper. Directories: plain copies, as documented.
    engine = db_session_factory.kw["bind"]
    live_db = tmp_path / "live.db"
    raw = engine.raw_connection()
    with sqlite3.connect(str(live_db)) as file_db:
        raw.driver_connection.backup(file_db)
    raw.close()
    backup = run_backup(
        db_path=live_db, backup_root=tmp_path / "backup", retention_days=14
    )
    assert backup.db_integrity_ok
    assert sorted(path.name for path in backup.backup_dir.iterdir()) == [
        "journals.tar.gz",
        "manifest.json",
        "orchestrator.db",
    ]
    copies = tmp_path / "copies"
    for name, path in originals.items():
        shutil.copytree(path, copies / name)

    # Lose everything, including the disposable runtime/tasks workspaces.
    shutil.rmtree(isolated_runtime_root)
    shutil.rmtree(world.workspace)
    with engine.begin() as connection:
        connection.exec_driver_sql("DELETE FROM task_execution_change_sets")

    restored = restore_run(
        backup_dir=backup.backup_dir, target_dir=tmp_path / "restored"
    )
    assert restored.ok
    raw = engine.raw_connection()
    with sqlite3.connect(str(restored.restored_db_path)) as file_db:
        file_db.backup(raw.driver_connection)
    raw.close()
    isolated_runtime_root.mkdir()
    for name, path in originals.items():
        if name == "control" and not control_copied:
            continue
        shutil.copytree(copies / name, path)
        assert _files(path) == contents[name]

    # The database alone still shows the candidate as held in both cases.
    assert world.state()["review"]["held_for_review"] is True
    target = world.workspace / "calculator.py"
    accepted = _accept(world)
    if control_copied:
        assert accepted.status_code == 200, accepted.text
        assert target.read_text() == ACCEPTED
        assert world.state()["disposition"] == "promoted"
    else:
        assert accepted.status_code >= 400
        assert target.read_text() != ACCEPTED
        assert world.state()["disposition"] != "promoted"
