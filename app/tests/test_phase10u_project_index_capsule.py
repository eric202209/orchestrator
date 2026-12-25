"""Phase 10U: ProjectIndex prompt capsule tests."""

from __future__ import annotations


from app.services.project.index_service import (
    PROJECT_STRUCTURE_CAPSULE_MAX_CHARS,
    build_project_index,
    render_project_structure_capsule,
)


def test_project_structure_capsule_has_deterministic_read_only_format(tmp_path):
    (tmp_path / "src" / "ledger_app").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "ledger_app" / "__init__.py").write_text("")
    (tmp_path / "src" / "ledger_app" / "calculator.py").write_text(
        "SECRET_IMPL = True\n"
    )
    (tmp_path / "tests" / "test_calculator.py").write_text("SECRET_TEST = True\n")
    (tmp_path / "pyproject.toml").write_text("[project]\nname='ledger'\n")

    capsule = render_project_structure_capsule(build_project_index(tmp_path))

    assert capsule.startswith("PROJECT STRUCTURE CAPSULE")
    assert "Use these paths as workspace facts." in capsule
    assert "Do not create files outside this structure" in capsule
    assert "Source files:\n" in capsule
    assert "- src/ledger_app/calculator.py" in capsule
    assert "Tests:\n- tests/test_calculator.py" in capsule
    assert "Entry points:\n- pyproject.toml" in capsule
    assert "Package roots:\n- src/ledger_app" in capsule
    assert "Ignored:\n" in capsule
    assert "SECRET_IMPL" not in capsule
    assert "SECRET_TEST" not in capsule
    assert len(capsule) <= PROJECT_STRUCTURE_CAPSULE_MAX_CHARS


def test_project_structure_capsule_truncates_with_counts(tmp_path):
    (tmp_path / "src").mkdir()
    for idx in range(8):
        (tmp_path / "src" / f"module_{idx}.py").write_text("")

    capsule = render_project_structure_capsule(
        build_project_index(tmp_path),
        max_source_files=3,
        max_test_files=2,
        max_entry_points=2,
        max_package_roots=2,
        max_ignored_dirs=2,
        max_chars=700,
    )

    assert "- src/module_0.py" in capsule
    assert "- src/module_2.py" in capsule
    assert "- src/module_3.py" not in capsule
    assert "- ... 5 more source files omitted" in capsule
    assert len(capsule) <= 700


def _make_medium_ledger_workspace(tmp_path):
    (tmp_path / "src" / "ledger_app").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "frontend" / "src").mkdir(parents=True)
    (tmp_path / "src" / "ledger_app" / "__init__.py").write_text("")
    (tmp_path / "src" / "ledger_app" / "calculator.py").write_text(
        "def calculate_totals(entries):\n    return {}\n"
    )
    (tmp_path / "tests" / "test_calculator.py").write_text(
        "def test_totals():\n    pass\n"
    )
    (tmp_path / "frontend" / "src" / "App.tsx").write_text("export default null;\n")
    (tmp_path / "frontend" / "package.json").write_text('{"scripts":{"build":"vite"}}')
    (tmp_path / "pyproject.toml").write_text("[project]\nname='ledger'\n")


def test_medium_project_capsule_covers_backend_and_frontend_paths(tmp_path):
    """Capsule for a medium fullstack ledger project includes both backend and frontend paths."""
    _make_medium_ledger_workspace(tmp_path)

    capsule = render_project_structure_capsule(build_project_index(tmp_path))

    # Backend paths present
    assert "src/ledger_app/calculator.py" in capsule
    assert "tests/test_calculator.py" in capsule
    assert "pyproject.toml" in capsule
    assert "src/ledger_app" in capsule
    # Frontend paths present
    assert "frontend/src/App.tsx" in capsule
    assert "frontend/package.json" in capsule
    # Read-only wording retained
    assert "Use these paths as workspace facts." in capsule
    assert "Do not create files outside this structure" in capsule
    # No static-site rewrite hint
    assert "src/index.js" not in capsule
    assert "index.html" not in capsule
