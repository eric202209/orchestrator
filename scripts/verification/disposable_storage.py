"""Own storage for a check that runs real Orchestrator code outside pytest.

The defaults of DATABASE_URL, RUNTIME_ROOT and CHECKPOINT_DIR are folders of the
checkout, and ``.env`` can name others. A check that sets only some of them
writes into the storage of the live installation. Call this before any import
from ``app``; it stops the check unless every root is inside the new folder:

    from scripts.verification.disposable_storage import use_disposable_storage
    use_disposable_storage(folder)

A shell script that prepares the folder needs ``set -euo pipefail``.
"""

import os
import sys
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[2]


class DisposableStorageError(RuntimeError):
    pass


def use_disposable_storage(folder: str | Path) -> Path:
    """Point all storage into an existing empty folder outside the checkout."""
    if any(name == "app" or name.startswith("app.") for name in sys.modules):
        raise DisposableStorageError("Call this before importing from app")
    root = Path(folder).resolve()
    if not root.is_dir() or any(root.iterdir()):
        raise DisposableStorageError(f"Not an existing empty folder: {root}")
    if root == CHECKOUT or CHECKOUT in root.parents:
        raise DisposableStorageError(f"Inside the checkout: {root}")

    workspace = str(root / "projects")
    os.environ.update(
        DATABASE_URL=f"sqlite:///{root / 'app.sqlite3'}",
        RUNTIME_ROOT=str(root / "runtime"),
        CHECKPOINT_DIR=str(root / "checkpoints"),
        HOST_WORKSPACE_ROOT=workspace,
        WORKSPACE_ROOT=workspace,
    )

    from app.config import settings
    from app.services.workspace.checkpoint_service import CheckpointService
    from app.services.workspace.system_settings import (
        get_effective_runtime_root,
        get_effective_workspace_root,
    )

    CheckpointService.LEGACY_CHECKPOINT_DIR = str(root / "legacy-checkpoints")
    used = {
        "database": Path(settings.DATABASE_URL.removeprefix("sqlite:///")),
        "runtime": get_effective_runtime_root(),
        "checkpoints": Path(settings.CHECKPOINT_DIR),
        "projects": get_effective_workspace_root(),
    }
    outside = {name: str(p) for name, p in used.items() if root not in p.parents}
    if outside:
        raise DisposableStorageError(f"Outside {root}: {outside}")
    return root
