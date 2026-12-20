from pathlib import Path

from app.services.orchestration.planning.planner import (
    PLANNING_REPAIR_PROMPT_MAX_CHARS,
    PlannerService,
)
from app.services.orchestration.phases.execution_loop import (
    _debug_ops_have_placeholder_content,
    _is_read_only_inspection_command,
)
from app.services.session.session_inspection_service import (
    _classify_test_scaffold_failure,
)


def test_phase10n_test_scaffold_guidance_is_in_planning_and_repair_prompts(
    tmp_path: Path,
):
    minimal = PlannerService.build_minimal_planning_prompt(
        "Add ReportService.generate_summary with tests",
        tmp_path,
        workspace_has_existing_files=True,
    )
    ultra = PlannerService.build_ultra_minimal_planning_prompt(
        "Add ReportService.generate_summary with tests",
        tmp_path,
        workspace_has_existing_files=True,
    )
    repair = PlannerService.build_planning_repair_prompt(
        "Add ReportService.generate_summary with tests",
        '[{"bad": true}]',
        tmp_path,
        rejection_reasons=["missing verification"],
    )
    compact = PlannerService.build_compact_planning_repair_prompt(
        '[{"bad": true}]',
        rejection_reasons=["missing verification"],
    )

    for prompt in (minimal, ultra, repair, compact):
        assert "Tests: inspect tests" in prompt
        assert "supported test mutation" in prompt
        assert "inspection, verification, or expected_files alone" in prompt
        assert "Never invent paths" in prompt
        assert "workspace-content assertion with a failure signal" in prompt
        assert "resolved execution capability contract" in prompt

    assert len(compact) < PLANNING_REPAIR_PROMPT_MAX_CHARS


def test_phase10n_minimal_planning_prompt_prefers_source_when_tests_exist(
    tmp_path: Path,
):
    source_file = tmp_path / "src" / "small_cli" / "cli.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "import argparse\n"
        "\n"
        "def build_parser() -> argparse.ArgumentParser:\n"
        "    parser = argparse.ArgumentParser(description='Print a message.')\n"
        "    parser.add_argument('message', help='Message to print')\n"
        "    return parser\n"
        "\n"
        "def main(argv=None):\n"
        "    args = build_parser().parse_args(argv)\n"
        "    print(args.message)\n"
        "    return 0\n",
        encoding="utf-8",
    )
    test_file = tmp_path / "tests" / "test_cli.py"
    test_file.parent.mkdir()
    test_file.write_text(
        "from small_cli.cli import build_parser, main\n"
        "\n"
        "def test_uppercase_option_prints_uppercase_message(capsys):\n"
        "    assert main(['--uppercase', 'hello']) == 0\n"
        "    assert capsys.readouterr().out.strip() == 'HELLO'\n",
        encoding="utf-8",
    )

    prompt = PlannerService.build_minimal_planning_prompt(
        "Add the --uppercase option to this small Python CLI.",
        tmp_path,
        workspace_has_existing_files=True,
    )

    assert "## TEST CONTRACT SUMMARY" in prompt
    assert "tests/test_cli.py" in prompt
    assert "main(['--uppercase', 'hello']) == 0" in prompt
    assert "src/small_cli/cli.py" in prompt
    assert "prefer editing the source they import" in prompt.lower()
    assert "Preserve them." in prompt
    assert len(prompt) < 12000


def test_minimal_planning_prompt_uses_test_imports_without_assuming_src_layout(
    tmp_path: Path,
):
    source = tmp_path / "stock" / "inventory.py"
    source.parent.mkdir()
    source.write_text("def low_stock_skus(items): return []\n", encoding="utf-8")
    test = tmp_path / "tests" / "test_inventory.py"
    test.parent.mkdir()
    test.write_text(
        "from stock.inventory import low_stock_skus\n"
        "def test_empty(): assert low_stock_skus([]) == []\n",
        encoding="utf-8",
    )

    prompt = PlannerService.build_minimal_planning_prompt(
        "Fix low_stock_skus", tmp_path, workspace_has_existing_files=True
    )

    assert "stock/inventory.py" in prompt
    assert "prefer editing the source they import" in prompt.lower()
    assert "prefer source edits under src/" not in prompt.lower()


def test_phase10n_test_scaffold_failure_classifier_uses_specific_buckets():
    assert (
        _classify_test_scaffold_failure(
            "pytest failed: AttributeError: 'dict' object has no attribute 'title'"
        )
        == "test_scaffold_type_mismatch"
    )
    assert (
        _classify_test_scaffold_failure(
            "NameError: name 'Task' is not defined while running test_report.py"
        )
        == "test_scaffold_import_error"
    )
    assert _classify_test_scaffold_failure("assert 2 == 3") is None


def test_phase10n_read_only_inspection_allows_workspace_grep():
    assert _is_read_only_inspection_command(
        "grep -r 'Task' src/models/ src/services/ tests/unit/"
    )
    assert _is_read_only_inspection_command("rg 'Task\\(' tests/unit src/models")
    assert not _is_read_only_inspection_command("grep -r 'Task' src/ > report.txt")
    assert not _is_read_only_inspection_command("grep -r 'Task' /etc")


def test_phase10n_debug_ops_reject_placeholder_test_content():
    assert _debug_ops_have_placeholder_content(
        [
            {
                "op": "write_file",
                "path": "tests/unit/test_report_service.py",
                "content": "def test_report_service():\n    pass\n",
            }
        ]
    )
    assert not _debug_ops_have_placeholder_content(
        [
            {
                "op": "write_file",
                "path": "tests/unit/test_report_service.py",
                "content": "def test_report_service():\n    assert report.total == 3\n",
            }
        ]
    )


def test_phase10n_plan_flags_replace_ops_when_old_text_is_absent(tmp_path: Path):
    test_file = tmp_path / "tests" / "unit" / "test_report_service.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_existing():\n    assert True\n", encoding="utf-8")

    issues = PlannerService.find_immediate_repair_step_issues(
        [
            {
                "step_number": 2,
                "description": "Patch report service tests",
                "commands": [],
                "verification": "python -m py_compile tests/unit/test_report_service.py",
                "rollback": None,
                "expected_files": ["tests/unit/test_report_service.py"],
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": "tests/unit/test_report_service.py",
                        "old": "def test_missing():",
                        "new": "def test_missing():\n    assert True\n",
                    }
                ],
            }
        ],
        project_dir=tmp_path,
    )

    assert issues["stale_replace_ops_steps"] == [2]

    hints = PlannerService.stale_replace_repair_hints(
        [
            {
                "step_number": 2,
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": "tests/unit/test_report_service.py",
                        "old": "def test_missing():",
                        "new": "def test_missing():\n    assert True\n",
                    }
                ],
            }
        ],
        tmp_path,
    )

    assert "old text not found" in hints[0]
    assert "def test_existing" in hints[0]


def test_phase10n_stale_replace_hints_dedupe_current_file_excerpt_by_path(
    tmp_path: Path,
):
    source_file = tmp_path / "src" / "small_cli" / "cli.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "def build_parser():\n"
        "    parser = object()\n"
        "    return parser\n"
        "\n"
        "def main(argv=None):\n"
        "    return 0\n",
        encoding="utf-8",
    )

    hints = PlannerService.stale_replace_repair_hints(
        [
            {
                "step_number": 2,
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": "src/small_cli/cli.py",
                        "old": "parser.add_argument('--uppercase')",
                        "new": "parser.add_argument('--uppercase', action='store_true')",
                    }
                ],
            },
            {
                "step_number": 3,
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": "src/small_cli/cli.py",
                        "old": "print(args.message.upper())",
                        "new": "print(format_message(args.message))",
                    }
                ],
            },
        ],
        tmp_path,
    )

    assert len(hints) == 1
    assert hints[0].count("Current file excerpt:") == 1
    assert "src/small_cli/cli.py" in hints[0]


def test_phase10n_immediate_repair_flags_empty_replace_old_text(tmp_path: Path):
    source_file = tmp_path / "src" / "medium_cli" / "formatting.py"
    source_file.parent.mkdir(parents=True)
    source_file.write_text(
        "def format_summary(total, completed):\n" "    raise NotImplementedError\n",
        encoding="utf-8",
    )

    issues = PlannerService.find_immediate_repair_step_issues(
        [
            {
                "step_number": 2,
                "description": "Patch formatting",
                "commands": [],
                "verification": "python3 -m pytest -q",
                "rollback": None,
                "expected_files": ["src/medium_cli/formatting.py"],
                "ops": [
                    {
                        "op": "replace_in_file",
                        "path": "src/medium_cli/formatting.py",
                        "old": "",
                        "new": "def format_summary(total, completed):\n"
                        "    return f'{total} tasks, {completed} complete'\n",
                    }
                ],
            }
        ],
        project_dir=tmp_path,
    )

    assert issues["empty_replace_old_text_steps"] == [2]
