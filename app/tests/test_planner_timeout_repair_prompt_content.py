import json


from app.services.orchestration.validation.validator import ValidatorService


def test_validator_rejects_brittle_python_c_with_nested_quotes(tmp_path):
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Check Python version",
                "commands": [
                    "python3 -c \"import sys; print(f'Python {sys.version}')\"",
                ],
                "verification": "test -n ok",
                "rollback": None,
                "expected_files": [],
            }
        ],
        output_text="[]",
        task_prompt="Check runtime",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert verdict.repairable is True
    assert "brittle" in " ".join(verdict.reasons).lower()


def test_validator_rejects_python_c_stdin_read_without_input_pipe(tmp_path):
    command = (
        'python -c "import sys; sys.exit(0 if sys.stdin.read().strip() '
        "== 'Phase 10G Windows Smoke: Ready' else 1)\""
    )
    verdict = ValidatorService.validate_plan(
        [
            {
                "step_number": 1,
                "description": "Create smoke status script",
                "commands": [command],
                "verification": command,
                "rollback": None,
                "expected_files": ["scripts/smoke_status.py"],
                "ops": [
                    {
                        "op": "write_file",
                        "path": "scripts/smoke_status.py",
                        "content": 'print("Phase 10G Windows Smoke: Ready")\n',
                    }
                ],
            }
        ],
        output_text="[]",
        task_prompt="Create scripts/smoke_status.py",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert verdict.repairable is True
    assert "brittle_inline_python" in verdict.details["brittle_command_subcodes"]
    assert 1 in verdict.details["brittle_command_step_details"]


def test_validator_notes_negative_existing_file_precondition_on_retry(tmp_path):
    script = tmp_path / "scripts" / "smoke_status.py"
    script.parent.mkdir()
    script.write_text('print("Phase 10G Windows Smoke: Ready")\n', encoding="utf-8")
    plan = [
        {
            "step_number": 1,
            "description": "Reproduce the bug by verifying script absence",
            "commands": ["test ! -f scripts/smoke_status.py"],
            "verification": "test ! -f scripts/smoke_status.py",
            "rollback": None,
            "expected_files": [],
        },
        {
            "step_number": 2,
            "description": "Create script",
            "commands": ["python scripts/smoke_status.py"],
            "verification": "python scripts/smoke_status.py",
            "rollback": None,
            "expected_files": ["scripts/smoke_status.py"],
            "ops": [
                {
                    "op": "write_file",
                    "path": "scripts/smoke_status.py",
                    "content": 'print("Phase 10G Windows Smoke: Ready")\n',
                }
            ],
        },
    ]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Create scripts/smoke_status.py",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert verdict.accepted is True
    assert verdict.details["negative_existing_file_checks"] == {
        1: ["scripts/smoke_status.py"]
    }


def test_validator_allows_python_c_pathlib_content_assertions_from_ops_plan(tmp_path):
    plan = [
        {
            "step_number": 1,
            "description": "Create README",
            "commands": [
                "python -c \"import pathlib,sys; sys.exit(0 if 'Reliability Smoke 2' in pathlib.Path('README.md').read_text() and 'Ready' in pathlib.Path('README.md').read_text() else 1)\""
            ],
            "ops": [
                {
                    "op": "write_file",
                    "path": "README.md",
                    "content": "# Reliability Smoke 2\n\n## Status\n\nReady\n",
                }
            ],
            "verification": "python -c \"import pathlib,sys; sys.exit(0 if 'Reliability Smoke 2' in pathlib.Path('README.md').read_text() and 'Ready' in pathlib.Path('README.md').read_text() else 1)\"",
            "rollback": "rm -f README.md",
            "expected_files": ["README.md"],
        },
        {
            "step_number": 2,
            "description": "Verify README exists",
            "commands": ["ls -l README.md"],
            "verification": "python -c \"import pathlib,sys; sys.exit(0 if pathlib.Path('README.md').exists() else 1)\"",
            "rollback": None,
            "expected_files": ["README.md"],
        },
    ]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Create README",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert "brittle_inline_python" not in verdict.details.get(
        "brittle_command_subcodes", []
    )
    assert "Plan contains brittle heredoc-heavy or malformed commands" not in (
        verdict.reasons
    )


def test_validator_allows_python_c_print_content_assertions_from_ops_plan(tmp_path):
    plan = [
        {
            "step_number": 1,
            "description": "Create README",
            "commands": [],
            "ops": [
                {
                    "op": "write_file",
                    "path": "README.md",
                    "content": "# Reliability Smoke 2\n\n## Status\nReady\n",
                }
            ],
            "verification": "python -c \"import pathlib; print('OK' if 'Reliability Smoke 2' in pathlib.Path('README.md').read_text() and 'Ready' in pathlib.Path('README.md').read_text() else 'FAIL')\"",
            "rollback": "rm -f README.md",
            "expected_files": ["README.md"],
        },
        {
            "step_number": 2,
            "description": "Verify README",
            "commands": [],
            "verification": "python -c \"import pathlib; print('OK' if 'Reliability Smoke 2' in pathlib.Path('README.md').read_text() and 'Ready' in pathlib.Path('README.md').read_text() else 'FAIL')\"",
            "rollback": None,
            "expected_files": ["README.md"],
        },
    ]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Create README",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert "brittle_inline_python" not in verdict.details.get(
        "brittle_command_subcodes", []
    )
    assert "Plan contains brittle heredoc-heavy or malformed commands" not in (
        verdict.reasons
    )


def test_shell_safe_command_guide_rejects_python_heredoc():
    guide = (
        __import__("pathlib")
        .Path("knowledge/seed/format_guides/shell-safe-command.md")
        .read_text()
    )

    assert "do not use heredoc syntax" in guide.lower()
    assert "cat > file <<EOF" in guide
    assert "python3 - <<'PY'" not in guide
