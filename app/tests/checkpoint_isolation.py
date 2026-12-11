"""P48-BASELINE-01 default checkpoint isolation for the regression suite.

``CheckpointService`` writes, loads and deletes under ``settings.CHECKPOINT_DIR``
and also reads and deletes under ``LEGACY_CHECKPOINT_DIR``. Both name product
storage by default, and an orphan sweep deletes every checkpoint whose Session
is absent from the caller's database, which for a test database is nearly all
of them. The suite therefore replaces both roots and ignores any ambient
``CHECKPOINT_DIR``, which may name the product's own folder.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from app.config import settings
from app.services.workspace.checkpoint_service import CheckpointService


def use_checkpoint_root(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Point both checkpoint roots below ``root`` in this process."""

    monkeypatch.setattr(settings, "CHECKPOINT_DIR", str(root))
    monkeypatch.setattr(
        CheckpointService, "LEGACY_CHECKPOINT_DIR", str(root / "legacy-absent")
    )


class CheckpointIsolation:
    """Process-wide checkpoint storage, private to one pytest process."""

    def __init__(self) -> None:
        self._monkeypatch = pytest.MonkeyPatch()
        self.root = Path(tempfile.mkdtemp(prefix="orchestrator-test-checkpoints-"))
        use_checkpoint_root(self._monkeypatch, self.root)
        # Child processes and newly built Settings read the environment.
        self._monkeypatch.setenv("CHECKPOINT_DIR", str(self.root))

    def undo(self) -> None:
        self._monkeypatch.undo()
        shutil.rmtree(self.root, ignore_errors=True)
