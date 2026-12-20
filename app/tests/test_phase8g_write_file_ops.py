from pathlib import Path

import pytest

from app.services.orchestration.execution.executor import ExecutorService
from app.services.orchestration.execution.step_support import (
    coerce_execution_step_result,
    execution_step_invariant_violation,
)
from app.services.orchestration.phases.execution_loop import (
    _execute_simple_verification_step,
    _is_simple_verification_command,
)
from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.validation.validator import ValidatorService
from app.services.orchestration.operations.file_ops_contract import (
    normalize_replace_in_file_aliases,
    operation_has_file_op_path,
    validate_file_op_shape,
)
from app.services.orchestration.validation.placeholder_policy import (
    path_allows_placeholder_fixture_content,
)
from app.services.orchestration.validation.workspace_guard import (
    TaskOperationContractViolation,
    TaskWorkspaceViolationError,
    normalize_step,
)
from app.tests.phase33c4_test_helpers import executor_test_authority


def _ops_only_step(path: str = "src/main.ts") -> dict:
    return {
        "step_number": 1,
        "description": "Create a source file",
        "ops": [
            {
                "op": "write_file",
                "path": path,
                "content": "export const ok = true;\n",
            }
        ],
        "commands": [],
        "verification": (
            "node -e \"const fs=require('fs'); "
            "if(!fs.readFileSync('src/main.ts','utf8').includes('ok')) process.exit(1)\""
        ),
        "rollback": "rm -f src/main.ts",
        "expected_files": ["src/main.ts"],
    }


def test_plan_schema_accepts_ops_only_file_write_step():
    result = ValidatorService.validate_plan_schema([_ops_only_step()])

    assert result == {"valid": True, "errors": [], "details": {}}


def test_validate_plan_allows_empty_commands_when_write_file_ops_present(tmp_path):
    result = ValidatorService.validate_plan(
        [_ops_only_step()],
        output_text="[]",
        task_prompt="Create a source file",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert result.accepted
    assert "missing_commands_steps" not in result.details


def test_validate_step_success_rejects_undefined_python_test_names(tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_cli.py").write_text(
        "def test_uppercase():\n"
        "    result = runner.invoke(cli, ['--uppercase'])\n"
        "    assert result.exit_code == 0\n",
        encoding="utf-8",
    )

    verdict = ValidatorService.validate_step_success(
        project_dir=tmp_path,
        step={
            "step_number": 1,
            "description": "Append CLI regression test",
            "expected_files": ["tests/test_cli.py"],
            "verification": (
                "python -c \"assert 'test_uppercase' in "
                "open('tests/test_cli.py').read()\""
            ),
        },
        step_output="ok",
        missing_expected_files=[],
        tool_failures=[],
        validation_profile="implementation",
        reported_changed_files=["tests/test_cli.py"],
    )

    assert verdict.accepted is False
    assert "test_integrity_findings" in verdict.details
    assert {
        finding["code"] for finding in verdict.details["test_integrity_findings"]
    } == {"undefined_test_name"}
    assert any("runner" in reason for reason in verdict.reasons)
    assert any("cli" in reason for reason in verdict.reasons)


def test_validate_plan_rejects_append_test_with_undefined_python_names(tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_cli.py").write_text(
        "from small_cli.cli import main\n\n"
        "def test_existing(capsys):\n"
        "    assert main(['hello']) == 0\n",
        encoding="utf-8",
    )

    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Append uppercase regression test",
                "commands": [
                    "python -c \"assert 'test_uppercase' in "
                    "open('tests/test_cli.py').read()\""
                ],
                "verification": (
                    "python -c \"assert 'test_uppercase' in "
                    "open('tests/test_cli.py').read()\""
                ),
                "expected_files": ["tests/test_cli.py"],
                "ops": [
                    {
                        "op": "append_file",
                        "path": "tests/test_cli.py",
                        "content": (
                            "\ndef test_uppercase():\n"
                            "    result = runner.invoke(cli, ['--uppercase'])\n"
                            "    assert result.exit_code == 0\n"
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement --uppercase for the small_cli CLI",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert verdict.details["undefined_python_test_name_materializations"] == [
        "tests/test_cli.py"
    ]


def test_validate_plan_rejects_undefined_python_test_names_without_project_dir():
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Write uppercase regression test",
                "commands": [
                    "python -m pytest tests/test_cli.py -q",
                ],
                "verification": "python -m pytest tests/test_cli.py -q",
                "expected_files": ["tests/test_cli.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "tests/test_cli.py",
                        "content": (
                            "def test_uppercase():\n"
                            "    result = runner.invoke(cli, ['--uppercase'])\n"
                            "    assert result.exit_code == 0\n"
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement --uppercase for the small_cli CLI",
        execution_profile="implementation",
        project_dir=None,
    )

    assert verdict.accepted is False
    assert verdict.details["undefined_python_test_name_materializations"] == [
        "tests/test_cli.py"
    ]


def test_validate_plan_rejects_physical_src_import_in_src_layout(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")

    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Write test",
                "commands": ["python3 -m pytest -q"],
                "verification": "python3 -m pytest -q",
                "rollback": "rm -f tests/test_pkg.py",
                "expected_files": ["tests/test_pkg.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "tests/test_pkg.py",
                        "content": (
                            "from src.pkg import value\n\n"
                            "def test_value():\n"
                            "    assert value == 1\n"
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Add package test",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert "use the package import" in " ".join(verdict.reasons)
    assert verdict.details["physical_src_import_materializations"] == [
        "tests/test_pkg.py"
    ]
    assert verdict.details["physical_src_import_details"] == [
        {
            "path": "tests/test_pkg.py",
            "invalid_imports": ["from src.pkg import value"],
        }
    ]


def test_validate_plan_accepts_package_import_in_src_layout(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src"]\n',
        encoding="utf-8",
    )
    (tmp_path / "src" / "pkg").mkdir(parents=True)
    (tmp_path / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")

    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Write test",
                "commands": ["python3 -m pytest -q"],
                "verification": "python3 -m pytest -q",
                "rollback": "rm -f tests/test_pkg.py",
                "expected_files": ["tests/test_pkg.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "tests/test_pkg.py",
                        "content": (
                            "from pkg import value\n\n"
                            "def test_value():\n"
                            "    assert value == 1\n"
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Add package test",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is True
    assert "physical_src_import_materializations" not in verdict.details


def test_validate_plan_rejects_missing_expected_src_file_without_materializing_op(
    tmp_path,
):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Declare missing operations module",
                "commands": ["python3 -m pytest -q"],
                "verification": "python3 -m pytest -q",
                "rollback": None,
                "expected_files": ["src/math_tools/operations.py"],
                "ops": [],
            }
        ],
        output_text="[]",
        task_prompt="Fix missing math_tools.operations import",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert verdict.details["expected_source_file_not_materialized"] == [
        "src/math_tools/operations.py"
    ]
    assert "expected_source_file_not_materialized" in " ".join(verdict.reasons)


def test_validate_plan_allows_missing_expected_src_file_with_write_op(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Create operations module",
                "commands": ["python3 -m py_compile src/math_tools/operations.py"],
                "verification": "python3 -m py_compile src/math_tools/operations.py",
                "rollback": "rm -f src/math_tools/operations.py",
                "expected_files": ["src/math_tools/operations.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "src/math_tools/operations.py",
                        "content": "def add(a, b):\n    return a + b\n",
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Fix missing math_tools.operations import",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert "expected_source_file_not_materialized" not in verdict.details


def test_validate_plan_rejects_python_write_file_unterminated_triple_quote(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Write CLI source",
                "commands": ["python3 -m py_compile src/medium_cli/cli.py"],
                "verification": "python3 -m py_compile src/medium_cli/cli.py",
                "rollback": None,
                "expected_files": ["src/medium_cli/cli.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "src/medium_cli/cli.py",
                        "content": (
                            '"""Task-list CLI used by the eval fixture."\n'
                            "\n"
                            "def main(argv=None):\n"
                            "    return 0\n"
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement the medium_cli CLI",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    issue = verdict.details["python_source_syntax_invalid"][0]
    assert issue["path"] == "src/medium_cli/cli.py"
    assert issue["candidate_content"].startswith(
        '"""Task-list CLI used by the eval fixture."'
    )
    assert "\n\ndef main(argv=None):\n" in issue["candidate_content"]
    assert issue["candidate_content_truncated"] is False
    assert "python_source_syntax_invalid" in verdict.details["semantic_violation_codes"]
    assert "python_source_syntax_invalid" in " ".join(verdict.reasons)


def test_validate_plan_rejects_python_write_file_literal_backslash_n_syntax_error(
    tmp_path,
):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Write summary source",
                "commands": ["python3 -m py_compile src/medium_cli/cli.py"],
                "verification": "python3 -m py_compile src/medium_cli/cli.py",
                "rollback": None,
                "expected_files": ["src/medium_cli/cli.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "src/medium_cli/cli.py",
                        "content": (
                            'def summary():\\n    print("Summary command executed")\n'
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement the medium_cli summary command",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    issue = verdict.details["python_source_syntax_invalid"][0]
    assert issue["path"] == "src/medium_cli/cli.py"
    assert issue["line"] == 1


def test_validate_plan_rejects_python_append_file_resulting_syntax_error(tmp_path):
    source_path = tmp_path / "src" / "medium_cli" / "cli.py"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("def main(argv=None):\n    return 0\n", encoding="utf-8")

    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Append invalid source",
                "commands": ["python3 -m py_compile src/medium_cli/cli.py"],
                "verification": "python3 -m py_compile src/medium_cli/cli.py",
                "rollback": None,
                "expected_files": ["src/medium_cli/cli.py"],
                "ops": [
                    {
                        "op": "append_file",
                        "path": "src/medium_cli/cli.py",
                        "content": "\ndef broken(:\n    return 1\n",
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement the medium_cli CLI",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert verdict.details["python_source_syntax_invalid"][0]["path"] == (
        "src/medium_cli/cli.py"
    )


def test_validate_plan_rejects_python_replace_in_file_resulting_syntax_error(
    tmp_path,
):
    source_path = tmp_path / "src" / "medium_cli" / "cli.py"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("def main(argv=None):\n    return 0\n", encoding="utf-8")

    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Patch invalid source",
                "commands": ["python3 -m py_compile src/medium_cli/cli.py"],
                "verification": "python3 -m py_compile src/medium_cli/cli.py",
                "rollback": None,
                "expected_files": ["src/medium_cli/cli.py"],
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": "src/medium_cli/cli.py",
                        "old": "def main(argv=None):\n    return 0\n",
                        "new": "def main(argv=None):\n    if True\n        return 0\n",
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement the medium_cli CLI",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert verdict.details["python_source_syntax_invalid"][0]["path"] == (
        "src/medium_cli/cli.py"
    )


def test_validate_plan_accepts_valid_python_write_file(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Write valid source",
                "commands": ["python3 -m py_compile src/medium_cli/cli.py"],
                "verification": "python3 -m py_compile src/medium_cli/cli.py",
                "rollback": None,
                "expected_files": ["src/medium_cli/cli.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "src/medium_cli/cli.py",
                        "content": "def main(argv=None):\n    return 0\n",
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement the medium_cli CLI",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert "python_source_syntax_invalid" not in verdict.details


def test_validate_plan_non_python_write_file_syntax_unchanged(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Write notes",
                "commands": [
                    "python3 -c \"from pathlib import Path; assert Path('notes.txt').exists()\""
                ],
                "verification": "python3 -c \"from pathlib import Path; assert Path('notes.txt').exists()\"",
                "rollback": None,
                "expected_files": ["notes.txt"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "notes.txt",
                        "content": "def broken(:\n",
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Create notes",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert "python_source_syntax_invalid" not in verdict.details


def test_validate_plan_allows_existing_expected_src_file_without_write_op(tmp_path):
    source_path = tmp_path / "src" / "math_tools" / "operations.py"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Verify existing operations module",
                "commands": ["python3 -m py_compile src/math_tools/operations.py"],
                "verification": "python3 -m py_compile src/math_tools/operations.py",
                "rollback": None,
                "expected_files": ["src/math_tools/operations.py"],
                "ops": [],
            }
        ],
        output_text="[]",
        task_prompt="Verify math_tools.operations import",
        execution_profile="verification",
        project_dir=tmp_path,
    )

    assert "expected_source_file_not_materialized" not in verdict.details


def test_validate_plan_non_source_expected_file_behavior_unchanged(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Declare report file",
                "commands": ["python3 -c \"print('ok')\""],
                "verification": "python3 -c \"print('ok')\"",
                "rollback": None,
                "expected_files": ["docs/report.txt"],
                "ops": [],
            }
        ],
        output_text="[]",
        task_prompt="Create a report",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert "expected_source_file_not_materialized" not in verdict.details
    assert verdict.details["unmaterialized_expected_files"] == ["docs/report.txt"]


def test_validate_plan_allows_src_import_outside_src_layout(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Write script",
                "commands": ["python3 script.py"],
                "verification": "python3 script.py",
                "rollback": "rm -f script.py",
                "expected_files": ["script.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "script.py",
                        "content": "from src.pkg import value\nprint(value)\n",
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Write a script",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is True
    assert "physical_src_import_materializations" not in verdict.details


def test_validate_plan_rejects_append_source_with_undefined_decorator_root(tmp_path):
    src_dir = tmp_path / "src" / "small_cli"
    src_dir.mkdir(parents=True)
    (src_dir / "cli.py").write_text(
        "import argparse\n\n"
        "def main(argv=None):\n"
        "    parser = argparse.ArgumentParser()\n"
        "    return 0\n",
        encoding="utf-8",
    )

    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Append uppercase command",
                "commands": [
                    'python -c "import src.small_cli.cli"',
                ],
                "verification": 'python -c "import src.small_cli.cli"',
                "expected_files": ["src/small_cli/cli.py"],
                "ops": [
                    {
                        "op": "append_file",
                        "path": "src/small_cli/cli.py",
                        "content": (
                            "\n@cli.command()\n"
                            "def uppercase(message: str):\n"
                            "    print(message.upper())\n"
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement --uppercase for the small_cli CLI",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert verdict.details["undefined_python_decorator_materializations"] == [
        "src/small_cli/cli.py"
    ]


def test_validate_plan_rejects_undefined_python_decorator_without_project_dir():
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Write CLI command",
                "commands": ['python -c "import src.small_cli.cli"'],
                "verification": 'python -c "import src.small_cli.cli"',
                "expected_files": ["src/small_cli/cli.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "src/small_cli/cli.py",
                        "content": (
                            "@cli.command()\n"
                            "def uppercase(message: str):\n"
                            "    print(message.upper())\n"
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement --uppercase for the small_cli CLI",
        execution_profile="implementation",
        project_dir=None,
    )

    assert verdict.accepted is False
    assert verdict.details["undefined_python_decorator_materializations"] == [
        "src/small_cli/cli.py"
    ]


def test_validate_plan_rejects_python_parse_args_at_import_time(tmp_path):
    src_dir = tmp_path / "src" / "small_cli"
    src_dir.mkdir(parents=True)
    (src_dir / "cli.py").write_text(
        "import argparse\n\n"
        "def build_parser():\n"
        "    return argparse.ArgumentParser()\n",
        encoding="utf-8",
    )

    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Append uppercase CLI parsing",
                "commands": ['python -c "import src.small_cli.cli"'],
                "verification": 'python -c "import src.small_cli.cli"',
                "expected_files": ["src/small_cli/cli.py"],
                "ops": [
                    {
                        "op": "append_file",
                        "path": "src/small_cli/cli.py",
                        "content": (
                            "\nparser = argparse.ArgumentParser()\n"
                            "parser.add_argument('--uppercase', action='store_true')\n"
                            "args = parser.parse_args()\n"
                            "if args.uppercase:\n"
                            "    print('UPPERCASE MODE')\n"
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Implement --uppercase for the small_cli CLI",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert verdict.details["import_time_parse_args_materializations"] == [
        "src/small_cli/cli.py"
    ]


def test_validate_plan_allows_parse_args_inside_main_function_without_project_dir():
    files = ValidatorService._plan_writes_import_time_python_parse_args(
        [
            {
                "step_number": 1,
                "ops": [
                    {
                        "op": "write_file",
                        "path": "src/small_cli/cli.py",
                        "content": (
                            "import argparse\n\n"
                            "def build_parser():\n"
                            "    parser = argparse.ArgumentParser()\n"
                            "    parser.add_argument('message')\n"
                            "    return parser\n\n"
                            "def main(argv=None):\n"
                            "    parser = build_parser()\n"
                            "    args = parser.parse_args(argv)\n"
                            "    print(args.message)\n"
                            "    return 0\n\n"
                            "if __name__ == '__main__':\n"
                            "    raise SystemExit(main())\n"
                        ),
                    }
                ],
            }
        ],
        project_dir=None,
    )

    assert files == []


def test_validate_plan_rejects_python_append_file_indented_elif_fragment(tmp_path):
    (tmp_path / "src" / "medium_cli").mkdir(parents=True)
    (tmp_path / "src" / "medium_cli" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "medium_cli" / "cli.py").write_text(
        "def main(command):\n"
        "    if command == 'list':\n"
        "        return 0\n"
        "    return 2\n"
        "\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main('list'))\n",
        encoding="utf-8",
    )

    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Add summary branch",
                "commands": ["python -m py_compile src/medium_cli/cli.py"],
                "verification": "python -m py_compile src/medium_cli/cli.py",
                "rollback": None,
                "expected_files": ["src/medium_cli/cli.py"],
                "ops": [
                    {
                        "op": "append_file",
                        "path": "src/medium_cli/cli.py",
                        "content": (
                            "\n    elif command == 'summary':\n" "        return 0\n"
                        ),
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Add a summary command to the medium_cli CLI",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert verdict.details["unsafe_python_append_fragments"] == [
        "src/medium_cli/cli.py"
    ]
    reasons = " ".join(verdict.reasons)
    assert "contextual Python control-flow fragments" in reasons
    assert "replace_in_file" in reasons
    assert "write_file" in reasons


@pytest.mark.parametrize(
    "content",
    [
        "\nelse:\n    return 0\n",
        "\n    except ValueError:\n        return 1\n",
        "\n    finally:\n        cleanup()\n",
        "\n    case 'summary':\n        return 0\n",
    ],
)
def test_validate_plan_rejects_python_append_file_orphan_block_continuations(
    tmp_path, content
):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Append branch",
                "commands": ["python -m py_compile src/app.py"],
                "verification": "python -m py_compile src/app.py",
                "rollback": None,
                "expected_files": ["src/app.py"],
                "ops": [
                    {
                        "op": "append_file",
                        "path": "src/app.py",
                        "content": content,
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Update app behavior",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert verdict.details["unsafe_python_append_fragments"] == ["src/app.py"]


@pytest.mark.parametrize(
    "content",
    [
        "\n    return result\n",
        "\n    break\n",
        "\n    continue\n",
    ],
)
def test_validate_plan_rejects_python_append_file_indented_flow_exits(
    tmp_path, content
):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Append control-flow exit",
                "commands": ["python -m py_compile src/app.py"],
                "verification": "python -m py_compile src/app.py",
                "rollback": None,
                "expected_files": ["src/app.py"],
                "ops": [
                    {
                        "op": "append_file",
                        "path": "src/app.py",
                        "content": content,
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Update app behavior",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert verdict.accepted is False
    assert verdict.details["unsafe_python_append_fragments"] == ["src/app.py"]


@pytest.mark.parametrize(
    "content",
    [
        "\n\ndef summarize(items):\n    return len(items)\n",
        "\n\nclass Summary:\n    pass\n",
        "\n\nimport json\n",
        "\n\n# Summary command notes\n",
    ],
)
def test_validate_plan_allows_safe_top_level_python_append_file(tmp_path, content):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Append safe top-level Python",
                "commands": ["python -m py_compile src/app.py"],
                "verification": "python -m py_compile src/app.py",
                "rollback": None,
                "expected_files": ["src/app.py"],
                "ops": [
                    {
                        "op": "append_file",
                        "path": "src/app.py",
                        "content": content,
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Update app behavior",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert "unsafe_python_append_fragments" not in verdict.details
    assert not any(
        "contextual Python control-flow fragments" in reason
        for reason in verdict.reasons
    )


def test_validate_plan_allows_control_flow_append_to_text_files(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Append release notes",
                "commands": [
                    "python -c \"from pathlib import Path; assert Path('notes.txt').exists()\""
                ],
                "verification": "python -c \"from pathlib import Path; assert Path('notes.txt').exists()\"",
                "rollback": None,
                "expected_files": ["notes.txt"],
                "ops": [
                    {
                        "op": "append_file",
                        "path": "notes.txt",
                        "content": "\n    elif command == 'summary':\n        return 0\n",
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Update release notes",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert "unsafe_python_append_fragments" not in verdict.details


def test_verification_plan_allows_expected_file_created_by_write_op(tmp_path):
    (tmp_path / "index.html").write_text(
        '<link rel="stylesheet" href="css/style.css">', encoding="utf-8"
    )
    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "style.css").write_text("body {}", encoding="utf-8")
    plan = [
        {
            "step_number": 1,
            "description": "Create content-aware verification script",
            "commands": [],
            "ops": [
                {
                    "op": "write_file",
                    "path": "verify.js",
                    "content": (
                        "const fs=require('fs');"
                        "if(!fs.existsSync('index.html')) process.exit(1);"
                    ),
                }
            ],
            "verification": "node verify.js",
            "rollback": "rm -f verify.js",
            "expected_files": ["verify.js"],
        }
    ]

    result = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Improve static site verification commands",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert result.accepted
    assert "missing_workspace_expected_files" not in result.details


def test_verification_plan_rejects_missing_source_reads_in_commands(tmp_path):
    (tmp_path / "index.html").write_text(
        '<link rel="stylesheet" href="css/style.css">', encoding="utf-8"
    )
    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "style.css").write_text("body {}", encoding="utf-8")
    plan = [
        {
            "step_number": 1,
            "description": "Verify static site assets",
            "commands": [
                "cat styles.css 2>/dev/null || echo missing",
                (
                    "node -e \"const fs=require('fs');"
                    "fs.readFileSync('styles.css','utf8')\""
                ),
            ],
            "verification": (
                "node -e \"const fs=require('fs');"
                "fs.readFileSync('styles.css','utf8')\""
            ),
            "rollback": None,
            "expected_files": [],
        }
    ]

    result = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Improve static site verification commands",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert result.repairable
    assert result.details["missing_workspace_expected_files"] == ["styles.css"]


def test_verification_plan_rejects_new_app_assets_created_to_satisfy_checks(tmp_path):
    (tmp_path / "index.html").write_text(
        '<link rel="stylesheet" href="css/style.css">', encoding="utf-8"
    )
    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "style.css").write_text("body {}", encoding="utf-8")
    plan = [
        {
            "step_number": 1,
            "description": "Create a conventional stylesheet for verification",
            "commands": [],
            "ops": [
                {
                    "op": "write_file",
                    "path": "styles.css",
                    "content": "body { background: white; }",
                }
            ],
            "verification": (
                "node -e \"const fs=require('fs');"
                "fs.readFileSync('styles.css','utf8')\""
            ),
            "rollback": "rm -f styles.css",
            "expected_files": ["styles.css"],
        }
    ]

    result = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Improve static site verification commands",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert result.repairable
    assert result.details["verification_profile_created_source_assets"] == [
        "styles.css"
    ]


def test_verification_plan_rejects_mutating_existing_app_assets(tmp_path):
    (tmp_path / "index.html").write_text(
        '<link rel="stylesheet" href="css/style.css">', encoding="utf-8"
    )
    (tmp_path / "css").mkdir()
    (tmp_path / "css" / "style.css").write_text("body {}", encoding="utf-8")
    plan = [
        {
            "step_number": 1,
            "description": "Rewrite app assets before checking them",
            "commands": [],
            "ops": [
                {
                    "op": "write_file",
                    "path": "index.html",
                    "content": "<!doctype html><link rel='stylesheet' href='css/style.css'>",
                },
                {
                    "op": "replace_in_file",
                    "path": "css/style.css",
                    "old": "body {}",
                    "new": "body { background: white; }",
                },
            ],
            "verification": (
                "node -e \"const fs=require('fs');"
                "fs.readFileSync('css/style.css','utf8')\""
            ),
            "rollback": None,
            "expected_files": ["index.html", "css/style.css"],
        }
    ]

    result = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Upgrade landing page verification commands",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert result.repairable
    assert result.details["verification_profile_mutated_source_assets"] == [
        "index.html",
        "css/style.css",
    ]


def test_validate_plan_rejects_write_file_ops_outside_workspace(tmp_path):
    result = ValidatorService.validate_plan(
        [_ops_only_step("../outside.ts")],
        output_text="[]",
        task_prompt="Create a source file",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert result.rejected
    assert result.details["invalid_ops_path_steps"] == [1]
    assert any(
        "write_file operations must stay inside" in reason for reason in result.reasons
    )


def test_validate_plan_requires_replace_in_file_target_to_exist(tmp_path):
    (tmp_path / "index.html").write_text("<main>Microsite</main>", encoding="utf-8")
    plan = [
        {
            "step_number": 1,
            "description": "Patch stale React files",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/App.jsx",
                    "old": "Board Game Cafe",
                    "new": "Board Game Cafe - Updated",
                }
            ],
            "commands": [],
            "verification": "node -e \"console.log('checked')\"",
            "rollback": None,
            "expected_files": ["src/App.jsx"],
        }
    ]

    result = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Update the existing static page",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert result.repairable
    assert result.details["missing_replace_in_file_targets"] == {1: ["src/App.jsx"]}


def test_validate_plan_rejects_empty_replace_old_text_as_repairable(tmp_path):
    source = tmp_path / "src" / "medium_cli" / "formatting.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        "def format_summary(total, completed):\n" "    raise NotImplementedError\n",
        encoding="utf-8",
    )
    plan = [
        {
            "step_number": 1,
            "description": "Patch formatting",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/medium_cli/formatting.py",
                    "old": "",
                    "new": "def format_summary(total, completed):\n"
                    "    return f'{total} tasks, {completed} complete'\n",
                }
            ],
            "commands": [],
            "verification": "python3 -m pytest -q",
            "rollback": None,
            "expected_files": ["src/medium_cli/formatting.py"],
        }
    ]

    result = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Implement a Python CLI summary feature",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert result.repairable
    assert not result.accepted
    assert result.details["empty_replace_old_text_steps"] == {
        1: ["src/medium_cli/formatting.py"]
    }
    assert "empty_replace_old_text" in result.details["semantic_violation_codes"]
    assert "empty_replace_old_text_steps" in " ".join(result.reasons)


def test_validate_plan_rejects_empty_camelcase_replace_old_text_as_repairable(
    tmp_path,
):
    source = tmp_path / "src" / "medium_cli" / "formatting.py"
    source.parent.mkdir(parents=True)
    source.write_text(
        "def format_summary(total, completed):\n" "    raise NotImplementedError\n",
        encoding="utf-8",
    )
    plan = [
        {
            "step_number": 1,
            "description": "Patch formatting",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/medium_cli/formatting.py",
                    "oldText": "",
                    "newText": "",
                }
            ],
            "commands": [],
            "verification": "python3 -m pytest -q",
            "rollback": None,
            "expected_files": ["src/medium_cli/formatting.py"],
        }
    ]

    result = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Implement a Python CLI summary feature",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert result.repairable
    assert not result.accepted
    assert result.details["empty_replace_old_text_steps"] == {
        1: ["src/medium_cli/formatting.py"]
    }
    assert "invalid_ops_steps" not in result.details["plan_schema"]["details"]


def test_validate_plan_rejects_missing_replace_old_text_as_repairable(tmp_path):
    source = tmp_path / "src" / "medium_cli" / "cli.py"
    source.parent.mkdir(parents=True)
    source.write_text("def main(argv=None):\n    return 0\n", encoding="utf-8")
    plan = [
        {
            "step_number": 1,
            "description": "Patch CLI",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/medium_cli/cli.py",
                    "new": "def main(argv=None):\n    return 0\n",
                }
            ],
            "commands": [],
            "verification": "python3 -m pytest -q",
            "rollback": None,
            "expected_files": ["src/medium_cli/cli.py"],
        }
    ]

    result = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Implement a Python CLI summary feature",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert result.repairable
    assert result.details["empty_replace_old_text_steps"] == {
        1: ["src/medium_cli/cli.py"]
    }
    assert "invalid_ops_steps" not in result.details["plan_schema"]["details"]


def test_validate_plan_allows_replace_target_created_by_prior_step(tmp_path):
    plan = [
        {
            "step_number": 1,
            "description": "Create file",
            "ops": [
                {
                    "op": "write_file",
                    "path": "src/App.jsx",
                    "content": "export default function App(){return null}\\n",
                }
            ],
            "commands": [],
            "verification": "node -e \"console.log('created')\"",
            "rollback": None,
            "expected_files": ["src/App.jsx"],
        },
        {
            "step_number": 2,
            "description": "Patch file",
            "ops": [
                {
                    "op": "replace_in_file",
                    "path": "src/App.jsx",
                    "old": "null",
                    "new": "'ok'",
                }
            ],
            "commands": [],
            "verification": "node -e \"console.log('patched')\"",
            "rollback": None,
            "expected_files": ["src/App.jsx"],
        },
    ]

    result = ValidatorService.validate_plan(
        plan,
        output_text="[]",
        task_prompt="Create a React file",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert "missing_replace_in_file_targets" not in result.details


def test_normalize_step_normalizes_write_file_ops_and_rejects_escape(tmp_path):
    normalized = normalize_step(_ops_only_step("./src/main.ts"), tmp_path, None, 1)

    assert normalized["ops"] == [
        {
            "op": "write_file",
            "path": "src/main.ts",
            "content": "export const ok = true;\n",
        }
    ]

    with pytest.raises(TaskWorkspaceViolationError):
        normalize_step(_ops_only_step("../outside.ts"), tmp_path, None, 1)


def test_planning_sanitizer_normalizes_nested_write_file_op():
    plan = [
        {
            "step_number": 1,
            "description": "Write Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [{"write_file": {"path": "src/x.py", "content": "print('ok')\n"}}],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)

    assert sanitized[0]["ops"] == [
        {"op": "write_file", "path": "src/x.py", "content": "print('ok')\n"}
    ]


def test_planning_sanitizer_normalizes_nested_append_file_op():
    plan = [
        {
            "step_number": 1,
            "description": "Append Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [
                {"append_file": {"path": "src/x.py", "content": "\nprint('ok')\n"}}
            ],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)

    assert sanitized[0]["ops"] == [
        {"op": "append_file", "path": "src/x.py", "content": "\nprint('ok')\n"}
    ]


def test_planning_sanitizer_normalizes_nested_replace_in_file_op():
    plan = [
        {
            "step_number": 1,
            "description": "Patch Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [
                {
                    "replace_in_file": {
                        "path": "src/x.py",
                        "old": "return 0",
                        "new": "return 1",
                    }
                }
            ],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)

    assert sanitized[0]["ops"] == [
        {
            "op": "replace_in_file",
            "path": "src/x.py",
            "old": "return 0",
            "new": "return 1",
        }
    ]


def test_validate_plan_rejects_nested_write_file_missing_required_fields():
    plan = [
        {
            "step_number": 1,
            "description": "Write Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [{"write_file": {"path": "src/x.py"}}],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)
    result = ValidatorService.validate_plan(
        sanitized,
        output_text="[]",
        task_prompt="Implement x.",
        execution_profile="implementation",
    )

    assert result.rejected
    assert "invalid_nested_file_ops" in result.details["plan_schema"]["details"]
    assert any("invalid_nested_file_op" in reason for reason in result.reasons)


def test_validate_plan_rejects_nested_replace_in_file_missing_old_new():
    plan = [
        {
            "step_number": 1,
            "description": "Patch Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [{"replace_in_file": {"path": "src/x.py", "old": "a"}}],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)
    result = ValidatorService.validate_plan(
        sanitized,
        output_text="[]",
        task_prompt="Implement x.",
        execution_profile="implementation",
    )

    assert result.rejected
    assert "invalid_nested_file_ops" in result.details["plan_schema"]["details"]


def test_validate_plan_rejects_multi_key_nested_file_op():
    plan = [
        {
            "step_number": 1,
            "description": "Write Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [
                {
                    "write_file": {"path": "src/x.py", "content": "print('ok')\n"},
                    "append_file": {"path": "src/x.py", "content": "print('more')\n"},
                }
            ],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)
    result = ValidatorService.validate_plan(
        sanitized,
        output_text="[]",
        task_prompt="Implement x.",
        execution_profile="implementation",
    )

    assert result.rejected
    details = result.details["plan_schema"]["details"]["invalid_nested_file_ops"]
    assert "ambiguous nested file op" in details[1][0]


def test_normalized_nested_python_write_file_still_validates_syntax(tmp_path):
    plan = [
        {
            "step_number": 1,
            "description": "Write invalid Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [
                {
                    "write_file": {
                        "path": "src/x.py",
                        "content": "def broken(:\n    pass\n",
                    }
                }
            ],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)
    result = ValidatorService.validate_plan(
        sanitized,
        output_text="[]",
        task_prompt="Implement x.",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert result.repairable
    assert "python_source_syntax_invalid" in result.details
    assert any("python_source_syntax_invalid" in reason for reason in result.reasons)


def test_planning_sanitizer_normalizes_o_alias_write_file_op():
    plan = [
        {
            "step_number": 1,
            "description": "Write Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [
                {"o": "write_file", "path": "src/x.py", "content": "print('ok')\n"}
            ],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)

    assert sanitized[0]["ops"] == [
        {"op": "write_file", "path": "src/x.py", "content": "print('ok')\n"}
    ]


def test_planning_sanitizer_normalizes_o_alias_append_file_op():
    plan = [
        {
            "step_number": 1,
            "description": "Append Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [
                {"o": "append_file", "path": "src/x.py", "content": "\nprint('ok')\n"}
            ],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)

    assert sanitized[0]["ops"] == [
        {"op": "append_file", "path": "src/x.py", "content": "\nprint('ok')\n"}
    ]


def test_planning_sanitizer_normalizes_o_alias_replace_in_file_op():
    plan = [
        {
            "step_number": 1,
            "description": "Patch Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [
                {
                    "o": "replace_in_file",
                    "path": "src/x.py",
                    "old": "return 0",
                    "new": "return 1",
                }
            ],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)

    assert sanitized[0]["ops"] == [
        {
            "op": "replace_in_file",
            "path": "src/x.py",
            "old": "return 0",
            "new": "return 1",
        }
    ]


def test_validate_plan_rejects_o_alias_write_file_missing_required_fields():
    plan = [
        {
            "step_number": 1,
            "description": "Write Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [{"o": "write_file"}],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)
    result = ValidatorService.validate_plan(
        sanitized,
        output_text="[]",
        task_prompt="Implement x.",
        execution_profile="implementation",
    )

    assert result.rejected
    assert "invalid_file_op_alias" in result.details["plan_schema"]["details"]
    assert any("invalid_file_op_alias" in reason for reason in result.reasons)


def test_validate_plan_rejects_unknown_o_alias_file_op():
    plan = [
        {
            "step_number": 1,
            "description": "Delete file",
            "commands": [],
            "verification": "python3 -m pytest -q",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [{"o": "delete_file", "path": "src/x.py"}],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)
    result = ValidatorService.validate_plan(
        sanitized,
        output_text="[]",
        task_prompt="Implement x.",
        execution_profile="implementation",
    )

    assert result.rejected
    details = result.details["plan_schema"]["details"]["invalid_file_op_alias"]
    assert "unsupported file op alias" in details[1][0]


def test_validate_plan_rejects_conflicting_o_alias_file_op():
    plan = [
        {
            "step_number": 1,
            "description": "Append Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [
                {
                    "op": "append_file",
                    "o": "write_file",
                    "path": "src/x.py",
                    "content": "print('ok')\n",
                }
            ],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)
    result = ValidatorService.validate_plan(
        sanitized,
        output_text="[]",
        task_prompt="Implement x.",
        execution_profile="implementation",
    )

    assert result.rejected
    details = result.details["plan_schema"]["details"]["invalid_file_op_alias"]
    assert "conflicting op alias values" in details[1][0]


def test_normalized_o_alias_python_write_file_still_validates_syntax(tmp_path):
    plan = [
        {
            "step_number": 1,
            "description": "Write invalid Python source",
            "commands": [],
            "verification": "python3 -m py_compile src/x.py",
            "rollback": None,
            "expected_files": ["src/x.py"],
            "ops": [
                {
                    "o": "write_file",
                    "path": "src/x.py",
                    "content": "def broken(:\n    pass\n",
                }
            ],
        }
    ]

    sanitized = PlannerService.sanitize_common_plan_issues(plan)
    result = ValidatorService.validate_plan(
        sanitized,
        output_text="[]",
        task_prompt="Implement x.",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert result.repairable
    assert "python_source_syntax_invalid" in result.details
    assert any("python_source_syntax_invalid" in reason for reason in result.reasons)


def test_executor_write_file_ops_create_parent_directory(tmp_path):
    ops = [
        {
            "op": "write_file",
            "path": "src/main.ts",
            "content": "export const ok = true;\n",
        }
    ]
    result = ExecutorService.execute_file_ops(
        Path(tmp_path),
        ops,
        accepted_path_authority=executor_test_authority(tmp_path, ops),
    )

    assert result["success"] is True
    assert result["files_changed"] == ["src/main.ts"]
    assert (tmp_path / "src" / "main.ts").read_text(encoding="utf-8") == (
        "export const ok = true;\n"
    )


def test_executor_write_file_ops_create_shared_workspace_permissions(tmp_path):
    ops = [
        {
            "op": "write_file",
            "path": "src/nested/main.ts",
            "content": "export const ok = true;\n",
        }
    ]
    result = ExecutorService.execute_file_ops(
        Path(tmp_path),
        ops,
        accepted_path_authority=executor_test_authority(tmp_path, ops),
    )

    assert result["success"] is True
    assert ((tmp_path / "src").stat().st_mode & 0o777) == 0o777
    assert ((tmp_path / "src" / "nested").stat().st_mode & 0o777) == 0o777
    assert ((tmp_path / "src" / "nested" / "main.ts").stat().st_mode & 0o666) == 0o666


def test_phase8k_plan_schema_accepts_expanded_file_ops():
    step = _ops_only_step()
    step["ops"] = [
        {"op": "mkdir", "path": "src"},
        {"op": "append_file", "path": "README.md", "content": "\nUsage\n"},
        {"op": "replace_in_file", "path": "README.md", "old": "Usage", "new": "API"},
        {"op": "delete_file", "path": "tmp/output.txt"},
    ]

    result = ValidatorService.validate_plan_schema([step])

    assert result == {"valid": True, "errors": [], "details": {}}


def test_phase8m_plan_schema_allows_unknown_op_metadata():
    step = _ops_only_step()
    step["ops"] = [
        {"op": "mkdir", "path": "src", "content": "unexpected"},
    ]

    result = ValidatorService.validate_plan_schema([step])

    assert result == {"valid": True, "errors": [], "details": {}}


def test_phase8l_file_op_contract_strips_extra_keys():
    assert validate_file_op_shape({"op": "mkdir", "path": "src"}) is True
    assert (
        validate_file_op_shape({"op": "mkdir", "path": "src", "content": "unexpected"})
        is True
    )
    assert operation_has_file_op_path({"op": "delete_file", "path": "tmp/out.txt"})


def test_phase8m_replace_in_file_aliases_normalize_to_contract():
    assert normalize_replace_in_file_aliases(
        {
            "op": "replace_in_file",
            "path": "README.md",
            "target": "draft",
            "content": "ready",
        }
    ) == {
        "op": "replace_in_file",
        "path": "README.md",
        "old": "draft",
        "new": "ready",
    }
    assert normalize_replace_in_file_aliases(
        {
            "op": "replace_in_file",
            "path": "README.md",
            "search": "draft",
            "replace": "ready",
            "comment": "model metadata",
        }
    ) == {
        "op": "replace_in_file",
        "path": "README.md",
        "old": "draft",
        "new": "ready",
    }
    assert normalize_replace_in_file_aliases(
        {
            "op": "replace_in_file",
            "path": "README.md",
            "match": "draft",
            "replace": "ready",
        }
    ) == {
        "op": "replace_in_file",
        "path": "README.md",
        "old": "draft",
        "new": "ready",
    }
    assert normalize_replace_in_file_aliases(
        {
            "op": "replace_in_file",
            "path": "README.md",
            "pattern": "draft",
            "replacement": "ready",
        }
    ) == {
        "op": "replace_in_file",
        "path": "README.md",
        "old": "draft",
        "new": "ready",
    }
    assert normalize_replace_in_file_aliases(
        {
            "op": "replace_in_file",
            "path": "README.md",
            "old_string": "draft",
            "new_string": "ready",
        }
    ) == {
        "op": "replace_in_file",
        "path": "README.md",
        "old": "draft",
        "new": "ready",
    }
    assert normalize_replace_in_file_aliases(
        {
            "op": "replace_in_file",
            "path": "README.md",
            "old_str": "draft",
            "new_str": "ready",
        }
    ) == {
        "op": "replace_in_file",
        "path": "README.md",
        "old": "draft",
        "new": "ready",
    }
    assert normalize_replace_in_file_aliases(
        {
            "op": "replace_in_file",
            "path": "README.md",
            "oldText": "draft",
            "newText": "ready",
        }
    ) == {
        "op": "replace_in_file",
        "path": "README.md",
        "old": "draft",
        "new": "ready",
    }


def test_phase8m_replace_in_file_conflicting_aliases_do_not_normalize():
    assert (
        validate_file_op_shape(
            {
                "op": "replace_in_file",
                "path": "README.md",
                "old": "draft",
                "search": "alpha",
                "new": "ready",
            }
        )
        is False
    )


def test_validate_step_success_counts_absent_delete_file_target_as_materialized(
    tmp_path,
):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_config.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    step = {
        "step_number": 1,
        "description": "Delete scratch file",
        "ops": [{"op": "delete_file", "path": "scratch/remove-me.txt"}],
        "commands": ["python -m pytest tests/test_config.py -v"],
        "verification": "python -m pytest tests/test_config.py -v",
        "expected_files": ["tests/test_config.py"],
    }

    verdict = ValidatorService.validate_step_success(
        project_dir=tmp_path,
        step=step,
        step_output="delete_file scratch/remove-me.txt\n2 passed",
        missing_expected_files=[],
        tool_failures=[],
        validation_profile="implementation",
        reported_changed_files=["scratch/remove-me.txt"],
    )

    assert not any("none materialized" in reason for reason in verdict.reasons)


def test_validate_step_success_still_flags_absent_non_delete_reported_file(
    tmp_path,
):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_config.py").write_text(
        "def test_ok():\n    assert True\n",
        encoding="utf-8",
    )
    step = {
        "step_number": 1,
        "description": "Report a missing source file",
        "ops": [],
        "commands": ["python -m pytest tests/test_config.py -v"],
        "verification": "python -m pytest tests/test_config.py -v",
        "expected_files": ["tests/test_config.py"],
    }

    verdict = ValidatorService.validate_step_success(
        project_dir=tmp_path,
        step=step,
        step_output="reported source change",
        missing_expected_files=[],
        tool_failures=[],
        validation_profile="implementation",
        reported_changed_files=["src/app.py"],
    )

    assert any("none materialized" in reason for reason in verdict.reasons)


def test_phase8l_placeholder_fixture_policy_is_shared():
    assert path_allows_placeholder_fixture_content("fixtures/sample.md") is True
    assert path_allows_placeholder_fixture_content("src/app.py") is False


def test_phase8k_validate_plan_rejects_expanded_ops_outside_workspace(tmp_path):
    step = _ops_only_step()
    step["ops"] = [{"op": "mkdir", "path": "../outside"}]

    result = ValidatorService.validate_plan(
        [step],
        output_text="[]",
        task_prompt="Create a source directory",
        execution_profile="implementation",
        project_dir=tmp_path,
    )

    assert result.rejected
    assert result.details["invalid_ops_path_steps"] == [1]
    assert any(
        "file operations must stay inside" in reason for reason in result.reasons
    )


def test_phase8k_normalize_step_preserves_expanded_ops(tmp_path):
    step = _ops_only_step()
    step["ops"] = [
        {"op": "mkdir", "path": "./src"},
        {"op": "append_file", "path": "./README.md", "content": "\nUsage\n"},
        {"op": "replace_in_file", "path": "./README.md", "old": "Usage", "new": "API"},
        {"op": "delete_file", "path": "./tmp/output.txt"},
    ]

    normalized = normalize_step(step, tmp_path, None, 1)

    assert normalized["ops"] == [
        {"op": "mkdir", "path": "src"},
        {"op": "append_file", "path": "README.md", "content": "\nUsage\n"},
        {"op": "replace_in_file", "path": "README.md", "old": "Usage", "new": "API"},
        {"op": "delete_file", "path": "tmp/output.txt"},
    ]


def test_phase8m_normalize_step_accepts_replace_aliases_and_strips_metadata(tmp_path):
    step = _ops_only_step()
    step["ops"] = [
        {
            "op": "replace_in_file",
            "path": "./README.md",
            "search": "draft",
            "replace": "ready",
            "comment": "extra model note",
        },
    ]

    normalized = normalize_step(step, tmp_path, None, 1)

    assert normalized["ops"] == [
        {"op": "replace_in_file", "path": "README.md", "old": "draft", "new": "ready"}
    ]


def test_phase8m_plan_sanitizer_preserves_replace_target_content_aliases(tmp_path):
    step = _ops_only_step()
    step["ops"] = [
        {
            "op": "replace_in_file",
            "path": "./README.md",
            "target": "This project verifies smoke testing.",
            "content": "This project verifies smoke testing.\n\n## Status\n- [Ready]",
        },
    ]

    sanitized = PlannerService.sanitize_common_plan_issues([step])
    normalized = normalize_step(sanitized[0], tmp_path, None, 1)

    assert normalized["ops"] == [
        {
            "op": "replace_in_file",
            "path": "README.md",
            "old": "This project verifies smoke testing.",
            "new": "This project verifies smoke testing.\n\n## Status\n- [Ready]",
        }
    ]


def test_phase8m_normalize_step_rejects_conflicting_replace_aliases(tmp_path):
    step = _ops_only_step()
    step["ops"] = [
        {
            "op": "replace_in_file",
            "path": "./README.md",
            "old": "draft",
            "search": "alpha",
            "new": "ready",
        },
    ]

    with pytest.raises(TaskOperationContractViolation):
        normalize_step(step, tmp_path, None, 1)


def test_phase8o_contract_violation_reports_raw_op_keys(tmp_path):
    step = _ops_only_step()
    step["ops"] = [
        {
            "op": "replace_in_file",
            "path": "./README.md",
            "from_text": "draft",
            "to_text": "ready",
        },
    ]

    with pytest.raises(TaskOperationContractViolation) as exc_info:
        normalize_step(step, tmp_path, None, 1)

    message = str(exc_info.value)
    assert "must contain keys" in message
    assert "got raw keys" in message
    assert "from_text" in message
    assert "to_text" in message


def test_phase8k_executor_runs_file_ops_in_order_and_reports_changed_files(tmp_path):
    (tmp_path / "README.md").write_text("Title\n", encoding="utf-8")
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    (tmp_dir / "output.txt").write_text("stale\n", encoding="utf-8")

    ops = [
        {"op": "mkdir", "path": "src"},
        {"op": "append_file", "path": "README.md", "content": "\nUsage\n"},
        {
            "op": "replace_in_file",
            "path": "README.md",
            "old": "Usage",
            "new": "API",
        },
        {"op": "write_file", "path": "src/main.py", "content": "print('ok')\n"},
        {"op": "delete_file", "path": "tmp/output.txt"},
    ]
    result = ExecutorService.execute_file_ops(
        Path(tmp_path),
        ops,
        accepted_path_authority=executor_test_authority(tmp_path, ops),
    )

    assert result["success"] is True
    assert result["files_changed"] == [
        "README.md",
        "README.md",
        "src/main.py",
        "tmp/output.txt",
    ]
    assert (tmp_path / "src").is_dir()
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "Title\n\nAPI\n"
    assert (tmp_path / "src" / "main.py").read_text(encoding="utf-8") == "print('ok')\n"
    assert not (tmp_path / "tmp" / "output.txt").exists()


def test_phase8k_append_file_requires_existing_parent_directory(tmp_path):
    ops = [{"op": "append_file", "path": "missing/README.md", "content": "Usage\n"}]
    result = ExecutorService.execute_file_ops(
        Path(tmp_path),
        ops,
        accepted_path_authority=executor_test_authority(tmp_path, ops),
    )

    assert result["success"] is False
    assert result["files_changed"] == []
    assert "parent directory does not exist" in result["output"]


def test_phase8o_delete_file_accepts_missing_and_rejects_directory_targets(tmp_path):
    missing_ops = [{"op": "delete_file", "path": "missing.txt"}]
    missing = ExecutorService.execute_file_ops(
        Path(tmp_path),
        missing_ops,
        accepted_path_authority=executor_test_authority(tmp_path, missing_ops),
    )
    assert missing["success"] is True
    assert missing["files_changed"] == []
    assert "already absent" in missing["output"]

    (tmp_path / "src").mkdir()
    directory_ops = [{"op": "delete_file", "path": "src"}]
    directory = ExecutorService.execute_file_ops(
        Path(tmp_path),
        directory_ops,
        accepted_path_authority=executor_test_authority(tmp_path, directory_ops),
    )
    assert directory["success"] is False
    assert "target is not a file" in directory["output"]


def test_phase8o_delete_file_is_idempotent_when_already_absent(tmp_path):
    target = tmp_path / "scratch" / "remove-me.txt"
    target.parent.mkdir()
    target.write_text("remove me\n", encoding="utf-8")
    operation = {"op": "delete_file", "path": "scratch/remove-me.txt"}

    authority = executor_test_authority(tmp_path, [operation])
    first = ExecutorService.execute_file_ops(
        Path(tmp_path), [operation], accepted_path_authority=authority
    )
    second = ExecutorService.execute_file_ops(
        Path(tmp_path), [operation], accepted_path_authority=authority
    )

    assert first["success"] is True
    assert first["files_changed"] == ["scratch/remove-me.txt"]
    assert second["success"] is True
    assert second["files_changed"] == []
    assert "already absent" in second["output"]
    assert not target.exists()


def test_phase8k_replace_in_file_requires_exactly_one_old_text(tmp_path):
    target = tmp_path / "README.md"
    target.write_text("same\nsame\n", encoding="utf-8")

    ambiguous_ops = [
        {"op": "replace_in_file", "path": "README.md", "old": "same", "new": "done"}
    ]
    ambiguous = ExecutorService.execute_file_ops(
        Path(tmp_path),
        ambiguous_ops,
        accepted_path_authority=executor_test_authority(tmp_path, ambiguous_ops),
    )
    assert ambiguous["success"] is False
    assert "ambiguous" in ambiguous["output"]
    assert target.read_text(encoding="utf-8") == "same\nsame\n"

    target.write_text("before\n", encoding="utf-8")
    missing_ops = [
        {
            "op": "replace_in_file",
            "path": "README.md",
            "old": "absent",
            "new": "done",
        }
    ]
    missing = ExecutorService.execute_file_ops(
        Path(tmp_path),
        missing_ops,
        accepted_path_authority=executor_test_authority(tmp_path, missing_ops),
    )
    assert missing["success"] is False
    assert "not found" in missing["output"]


def test_phase8o_replace_in_file_is_idempotent_when_already_applied(tmp_path):
    target = tmp_path / "app_config.py"
    target.write_text("DEBUG = False\n", encoding="utf-8")
    operation = {
        "op": "replace_in_file",
        "path": "app_config.py",
        "old": "DEBUG = False",
        "new": "DEBUG = True",
    }

    authority = executor_test_authority(tmp_path, [operation])
    first = ExecutorService.execute_file_ops(
        Path(tmp_path), [operation], accepted_path_authority=authority
    )
    second = ExecutorService.execute_file_ops(
        Path(tmp_path), [operation], accepted_path_authority=authority
    )

    assert first["success"] is True
    assert first["files_changed"] == ["app_config.py"]
    assert second["success"] is True
    assert second["files_changed"] == []
    assert "already applied" in second["output"]
    assert target.read_text(encoding="utf-8") == "DEBUG = True\n"


def test_phase8o_replace_in_file_still_fails_when_target_state_is_unproven(tmp_path):
    target = tmp_path / "app_config.py"
    target.write_text("DEBUG = None\n", encoding="utf-8")

    missing_new_ops = [
        {
            "op": "replace_in_file",
            "path": "app_config.py",
            "old": "DEBUG = False",
            "new": "DEBUG = True",
        }
    ]
    missing_new = ExecutorService.execute_file_ops(
        Path(tmp_path),
        missing_new_ops,
        accepted_path_authority=executor_test_authority(tmp_path, missing_new_ops),
    )
    assert missing_new["success"] is False
    assert "old text not found" in missing_new["output"]


def test_phase8u_replace_in_file_uses_regex_fallback_for_pattern_alias(tmp_path):
    target = tmp_path / "app_config.py"
    target.write_text("FEATURE_FLAG = False\n", encoding="utf-8")

    ops = [
        {
            "op": "replace_in_file",
            "path": "app_config.py",
            "old": r"FEATURE_FLAG\s*=\s*False",
            "new": "FEATURE_FLAG = True",
        }
    ]
    result = ExecutorService.execute_file_ops(
        Path(tmp_path),
        ops,
        accepted_path_authority=executor_test_authority(tmp_path, ops),
    )

    assert result["success"] is True
    assert result["files_changed"] == ["app_config.py"]
    assert "regex replacement" in result["output"]
    assert target.read_text(encoding="utf-8") == "FEATURE_FLAG = True\n"


def test_phase8u_replace_in_file_regex_fallback_rejects_ambiguous_matches(tmp_path):
    target = tmp_path / "app_config.py"
    target.write_text("FEATURE_FLAG = False\nFEATURE_FLAG=False\n", encoding="utf-8")

    ops = [
        {
            "op": "replace_in_file",
            "path": "app_config.py",
            "old": r"FEATURE_FLAG\s*=\s*False",
            "new": "FEATURE_FLAG = True",
        }
    ]
    result = ExecutorService.execute_file_ops(
        Path(tmp_path),
        ops,
        accepted_path_authority=executor_test_authority(tmp_path, ops),
    )

    assert result["success"] is False
    assert "regex old text is ambiguous" in result["output"]

    target.write_text("DEBUG = True\nOTHER_DEBUG = True\n", encoding="utf-8")
    ambiguous_new_ops = [
        {
            "op": "replace_in_file",
            "path": "app_config.py",
            "old": "DEBUG = False",
            "new": "DEBUG = True",
        }
    ]
    ambiguous_new = ExecutorService.execute_file_ops(
        Path(tmp_path),
        ambiguous_new_ops,
        accepted_path_authority=executor_test_authority(tmp_path, ambiguous_new_ops),
    )
    assert ambiguous_new["success"] is False
    assert "new text is ambiguous" in ambiguous_new["output"]


def test_phase8k_executor_rejects_unsupported_op(tmp_path):
    result = ExecutorService.execute_file_ops(
        Path(tmp_path),
        [{"op": "run_command", "path": "src", "command": "echo no"}],
    )

    assert result["success"] is False
    assert "unsupported op" in result["output"]


def test_ops_only_step_has_no_execution_invariant_violation():
    assert execution_step_invariant_violation(_ops_only_step()) is None


def test_plan_sanitizer_preserves_write_file_ops():
    sanitized = PlannerService.sanitize_common_plan_issues([_ops_only_step()])

    assert sanitized[0]["commands"] == []
    assert sanitized[0]["ops"] == _ops_only_step()["ops"]


def test_ops_only_step_with_null_verification_does_not_trigger_weak_repair():
    step = _ops_only_step()
    step["verification"] = None

    issues = PlannerService.find_immediate_repair_step_issues([step])

    assert "weak_verification_steps" not in issues


def test_write_file_step_result_bypasses_model_output_json_recovery():
    result = {
        "status": "completed",
        "output": "write_file csv_summary.py (1420 chars)",
        "verification_output": "",
        "files_changed": ["csv_summary.py"],
    }

    coerced = coerce_execution_step_result(
        result,
        expected_files=["csv_summary.py"],
        extract_structured_text=str,
    )

    assert coerced == result


def test_python_c_pathlib_content_assertion_is_simple_local_verification():
    command = (
        'python -c "import pathlib,sys; sys.exit(0 if '
        "'Phase 10G Fresh Smoke: Ready' in pathlib.Path('README.md').read_text() "
        'else 1)"'
    )

    assert _is_simple_verification_command(command) is True


def test_python_c_open_read_content_assertion_is_simple_local_verification(tmp_path):
    (tmp_path / "src" / "small_cli").mkdir(parents=True)
    (tmp_path / "src" / "small_cli" / "cli.py").write_text(
        "import argparse\n", encoding="utf-8"
    )
    command = (
        "python -c \"import sys; sys.exit(0 if 'import argparse' in "
        "open('src/small_cli/cli.py').read() else 1)\""
    )

    assert _is_simple_verification_command(command, project_dir=tmp_path) is True


def test_python_c_open_read_absolute_path_is_not_simple_local_verification(tmp_path):
    command = (
        "python -c \"import sys; sys.exit(0 if 'secret' in "
        "open('/etc/passwd').read() else 1)\""
    )

    assert _is_simple_verification_command(command, project_dir=tmp_path) is False


def test_python_c_open_read_traversal_is_not_simple_local_verification(tmp_path):
    command = (
        "python -c \"import sys; sys.exit(0 if 'secret' in "
        "open('../outside.txt').read() else 1)\""
    )

    assert _is_simple_verification_command(command, project_dir=tmp_path) is False


def test_python_c_open_write_mode_is_not_simple_local_verification(tmp_path):
    command = (
        "python -c \"import sys; sys.exit(0 if 'x' in "
        "open('src/small_cli/cli.py', 'w').read() else 1)\""
    )

    assert _is_simple_verification_command(command, project_dir=tmp_path) is False


def test_python_c_open_read_with_dangerous_calls_is_not_simple_verification(tmp_path):
    commands = [
        "python -c \"import os; os.system('true')\"",
        "python -c \"import subprocess; subprocess.run(['true'])\"",
        "python -c \"eval('1 + 1')\"",
        "python -c \"exec('print(1)')\"",
    ]

    assert all(
        _is_simple_verification_command(command, project_dir=tmp_path) is False
        for command in commands
    )


def test_python_c_mutating_pathlib_script_is_not_simple_local_verification():
    command = (
        'python -c "import pathlib; '
        "pathlib.Path('README.md').write_text('changed')\""
    )

    assert _is_simple_verification_command(command) is False


def test_compileall_files_command_is_simple_local_verification(tmp_path):
    pkg_dir = tmp_path / "src" / "pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "a.py").write_text("A = 1\n", encoding="utf-8")
    (pkg_dir / "b.py").write_text("B = 2\n", encoding="utf-8")

    command = "python -m compileall src/pkg/a.py src/pkg/b.py"

    assert _is_simple_verification_command(command, project_dir=tmp_path) is True


def test_compileall_package_dir_command_is_simple_local_verification(tmp_path):
    pkg_dir = tmp_path / "src" / "pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")

    command = "python3 -m compileall src/pkg"

    assert _is_simple_verification_command(command, project_dir=tmp_path) is True


def test_compileall_rejects_absolute_paths(tmp_path):
    command = "python -m compileall /tmp/outside.py"

    assert _is_simple_verification_command(command, project_dir=tmp_path) is False


def test_compileall_rejects_traversal(tmp_path):
    command = "python -m compileall ../outside.py"

    assert _is_simple_verification_command(command, project_dir=tmp_path) is False


def test_compileall_rejects_shell_operators(tmp_path):
    pkg_dir = tmp_path / "src" / "pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "a.py").write_text("A = 1\n", encoding="utf-8")

    commands = [
        "python -m compileall src/pkg/a.py; echo unsafe",
        "python -m compileall src/pkg/a.py && echo unsafe",
        "python -m compileall src/pkg/a.py | cat",
        "python -m compileall src/pkg/a.py > out.txt",
    ]

    assert all(
        _is_simple_verification_command(command, project_dir=tmp_path) is False
        for command in commands
    )


def test_compileall_verification_runs_locally(tmp_path):
    pkg_dir = tmp_path / "src" / "pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "a.py").write_text("A = 1\n", encoding="utf-8")
    (pkg_dir / "b.py").write_text("B = 2\n", encoding="utf-8")

    result = _execute_simple_verification_step(
        project_dir=tmp_path,
        commands=["python -m compileall src/pkg/a.py src/pkg/b.py"],
        verification_command="python -m compileall src/pkg/a.py src/pkg/b.py",
    )

    assert result is not None
    assert result["status"] == "completed"


def test_unittest_command_with_pathlib_verification_runs_locally(tmp_path):
    scripts_dir = tmp_path / "scripts"
    tests_dir = tmp_path / "tests"
    scripts_dir.mkdir()
    tests_dir.mkdir()
    (scripts_dir / "smoke_status.py").write_text(
        'print("Phase 10G Fresh Smoke: Ready")\n', encoding="utf-8"
    )
    (tests_dir / "test_smoke_status.py").write_text(
        "\n".join(
            [
                "import subprocess",
                "import sys",
                "import unittest",
                "",
                "class TestSmokeStatus(unittest.TestCase):",
                "    def test_smoke_status(self):",
                "        result = subprocess.run(",
                "            [sys.executable, 'scripts/smoke_status.py'],",
                "            capture_output=True,",
                "            text=True,",
                "            check=True,",
                "        )",
                "        self.assertEqual(",
                "            result.stdout.strip(),",
                "            'Phase 10G Fresh Smoke: Ready',",
                "        )",
            ]
        ),
        encoding="utf-8",
    )

    result = _execute_simple_verification_step(
        project_dir=tmp_path,
        commands=["python -m unittest tests.test_smoke_status"],
        verification_command=(
            'python -c "import pathlib,sys; sys.exit(0 if '
            "'Phase 10G Fresh Smoke: Ready' in "
            "pathlib.Path('tests/test_smoke_status.py').read_text() else 1)\""
        ),
    )

    assert result is not None
    assert result["status"] == "completed"
