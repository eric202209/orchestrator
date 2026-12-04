from pathlib import Path
import shlex
import subprocess

from app.config import BASE_DIR, Settings
from scripts import dev_runtime


def test_repository_defaults_keep_database_and_runtime_inside_checkout() -> None:
    settings = Settings(_env_file=None)

    database_path = Path(settings.DATABASE_URL.removeprefix("sqlite:///"))

    assert database_path.resolve() == (BASE_DIR / "orchestrator.db").resolve()
    assert (
        Path(settings.RUNTIME_ROOT).expanduser().resolve()
        == (BASE_DIR / "runtime").resolve()
    )


def test_development_runtime_root_stays_inside_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "checkout"
    repo.mkdir()

    config = dev_runtime.RuntimeConfig.for_repo(repo)

    assert config.root == (repo / ".dev-runtime" / "phase40b-r1").resolve()
    assert repo.resolve() in config.root.parents
    assert config.root.resolve() not in repo.resolve().parents
    dev_runtime._require_runtime_root(config)


def test_startup_validates_the_configured_deployment_contract(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            "bash",
            "-c",
            "source ./start.sh; load_env; "
            f"DATABASE_URL=sqlite:///{tmp_path / 'orchestrator.db'}; "
            f"WORKSPACE_ROOT={tmp_path / 'projects'}; "
            f"RUNTIME_ROOT={tmp_path / 'runtime'}; "
            "validate_canonical_deployment_config",
        ],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr

    rejected = subprocess.run(
        [
            "bash",
            "-c",
            "source ./start.sh; load_env; "
            f"WORKSPACE_ROOT={tmp_path / 'projects'}; "
            f"RUNTIME_ROOT={tmp_path / 'projects' / 'runtime'}; "
            "validate_canonical_deployment_config",
        ],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )

    assert rejected.returncode == 78
    assert "must not overlap" in rejected.stderr


def test_startup_load_env_supplies_defaults_without_env_file(tmp_path: Path) -> None:
    command = (
        "source {start}; PROJECT_ROOT={root}; unset DATABASE_URL WORKSPACE_ROOT "
        "RUNTIME_ROOT EXECUTION_ENABLED; load_env; "
        "validate_canonical_deployment_config"
    ).format(
        start=shlex.quote(str(BASE_DIR / "start.sh")),
        root=shlex.quote(str(tmp_path)),
    )

    result = subprocess.run(
        ["bash", "-c", command],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_startup_defaults_to_normal_product_when_execution_is_unset(
    tmp_path: Path,
) -> None:
    command = (
        "source {start}; PROJECT_ROOT={root}; unset EXECUTION_ENABLED; "
        "load_env; if execution_enabled; then echo enabled; else echo disabled; fi"
    ).format(
        start=shlex.quote(str(BASE_DIR / "start.sh")),
        root=shlex.quote(str(tmp_path)),
    )

    defaulted = subprocess.run(
        ["bash", "-c", command],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )

    assert defaulted.returncode == 0
    assert defaulted.stdout.strip().endswith("enabled")

    (tmp_path / ".env").write_text("EXECUTION_ENABLED=true\n", encoding="utf-8")
    explicit = subprocess.run(
        ["bash", "-c", command],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        check=False,
    )

    assert explicit.returncode == 0
    assert explicit.stdout.strip().endswith("enabled")
