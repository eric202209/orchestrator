import json

import pytest


from app.services.orchestration.validation.validator import ValidatorService


def test_validator_brittle_subcodes_oversized_printf_command(tmp_path):
    # Mirrors Board Game Cafe TaskExecution 37: step 2 command 1684 chars,
    # step 3 command 1668 chars — both above MAX_PLANNING_COMMAND_CHARS (900).
    long_body = "A" * 1200
    plan = [
        {
            "step_number": 1,
            "description": "Scaffold project",
            "commands": ["npm create vite@latest . -- --template react", "npm install"],
            "verification": "node -e \"require('fs').existsSync('src/App.jsx')\"",
            "rollback": None,
            "expected_files": ["src/App.jsx"],
        },
        {
            "step_number": 2,
            "description": "Write App component",
            "commands": [f"printf '{long_body}' > src/App.jsx"],
            "verification": "npm run build",
            "rollback": "rm -f src/App.jsx",
            "expected_files": ["src/App.jsx"],
        },
        {
            "step_number": 3,
            "description": "Write CSS",
            "commands": [f"printf '{long_body}' > src/App.css"],
            "verification": "npm run build",
            "rollback": None,
            "expected_files": ["src/App.css"],
        },
    ]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Build a Board Game Cafe landing page",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert verdict.repairable is True
    assert "brittle heredoc-heavy" in " ".join(verdict.reasons)
    assert "oversized_command_length" in verdict.details["brittle_command_subcodes"]
    assert 2 in verdict.details["brittle_command_step_details"]
    assert 3 in verdict.details["brittle_command_step_details"]
    assert (
        "oversized_command_length" in verdict.details["brittle_command_step_details"][2]
    )
    assert (
        "oversized_command_length" in verdict.details["brittle_command_step_details"][3]
    )
    assert verdict.details["brittle_command_step_command_lengths"][2]
    assert verdict.details["brittle_command_step_command_lengths"][3]


def test_validator_brittle_subcodes_too_many_lines(tmp_path):
    long_command = "echo start\n" + "\n".join(f"echo {i}" for i in range(30))
    plan = [
        {
            "step_number": 1,
            "description": "Run many echo lines",
            "commands": [long_command],
            "verification": "echo ok",
            "rollback": None,
            "expected_files": [],
        }
    ]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Do something",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert verdict.repairable is True
    assert "too_many_lines" in verdict.details["brittle_command_subcodes"]
    assert 1 in verdict.details["brittle_command_step_details"]
    assert "too_many_lines" in verdict.details["brittle_command_step_details"][1]


def test_validator_brittle_subcodes_multiple_heredoc_across_plan(tmp_path):
    heredoc1 = "mkdir -p src && cat > src/App.jsx <<'EOF'\nexport default function App() {}\nEOF"
    heredoc2 = "cat > src/App.css <<'EOF'\nbody { margin: 0; }\nEOF"
    plan = [
        {
            "step_number": 1,
            "description": "Write component",
            "commands": [heredoc1],
            "verification": "echo ok",
            "rollback": None,
            "expected_files": ["src/App.jsx"],
        },
        {
            "step_number": 2,
            "description": "Write CSS",
            "commands": [heredoc2],
            "verification": "echo ok",
            "rollback": None,
            "expected_files": ["src/App.css"],
        },
    ]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Build a landing page",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert verdict.repairable is True
    assert "multiple_heredoc_across_plan" in verdict.details["brittle_command_subcodes"]


def test_validator_brittle_aggregate_reason_preserved_alongside_subcodes(tmp_path):
    long_body = "B" * 1000
    plan = [
        {
            "step_number": 1,
            "description": "Write oversized file",
            "commands": [f"printf '{long_body}' > out.txt"],
            "verification": "echo ok",
            "rollback": None,
            "expected_files": ["out.txt"],
        }
    ]

    verdict = ValidatorService.validate_plan(
        plan,
        output_text=json.dumps(plan),
        task_prompt="Do something",
        execution_profile="full_lifecycle",
        project_dir=tmp_path,
    )

    assert verdict.repairable is True
    reasons_text = " ".join(verdict.reasons)
    assert "Plan contains brittle heredoc-heavy or malformed commands" in reasons_text
    assert "brittle_command_subcodes" in verdict.details
    assert verdict.details["brittle_command_subcodes"]


# Phase 6P: pass oversized command details into repair
