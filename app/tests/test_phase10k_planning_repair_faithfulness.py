"""Tests for Phase 10K-a — Planning Repair Faithfulness Guard.

Covers:
- Symbol extraction from task descriptions
- File path extraction
- build_faithfulness_prompt_block content
- the block and the operator's remarks reach the Plan correction request
"""

from __future__ import annotations

from types import SimpleNamespace

from app.models import LogEntry
from app.services.orchestration.phases.planning_correction import _correction_prompt
from app.services.orchestration.planning.repair_faithfulness import (
    build_faithfulness_prompt_block,
    extract_required_file_paths,
    extract_required_symbols,
)

# ---------------------------------------------------------------------------
# T3 task description fixture
# ---------------------------------------------------------------------------

_T3_TASK = (
    "Add add_category(category: str, categories: list[str] = []) -> list[str]"
    " to the looptools package."
)

# ---------------------------------------------------------------------------
# extract_required_symbols
# ---------------------------------------------------------------------------


class TestExtractRequiredSymbols:
    def test_typed_function_in_task_description(self):
        symbols = extract_required_symbols(_T3_TASK)
        assert "add_category" in symbols

    def test_explicit_def_statement(self):
        symbols = extract_required_symbols(
            "Create def process_items(items: list[str]) -> list[str]"
        )
        assert "process_items" in symbols

    def test_explicit_class_statement(self):
        symbols = extract_required_symbols("Add class CategoryManager to the module.")
        assert "CategoryManager" in symbols

    def test_python_keywords_excluded(self):
        symbols = extract_required_symbols(
            "Use if(condition: bool) else return(value: int)"
        )
        assert "if" not in symbols
        assert "return" not in symbols
        assert "else" not in symbols

    def test_common_words_excluded(self):
        symbols = extract_required_symbols(
            "Call get(key: str) and set(key: str, value: str)"
        )
        assert "get" not in symbols
        assert "set" not in symbols

    def test_no_typed_params_no_symbols(self):
        symbols = extract_required_symbols("Write a Python file that does stuff.")
        assert symbols == []

    def test_empty_string_returns_empty(self):
        assert extract_required_symbols("") == []

    def test_no_duplicates(self):
        text = (
            "Add add_category(category: str) and then call"
            " def add_category to add_category(x: int)"
        )
        symbols = extract_required_symbols(text)
        assert symbols.count("add_category") == 1


# ---------------------------------------------------------------------------
# extract_required_file_paths
# ---------------------------------------------------------------------------


class TestExtractRequiredFilePaths:
    def test_module_init_path(self):
        paths = extract_required_file_paths(
            "Write the function to looptools/__init__.py"
        )
        assert "looptools/__init__.py" in paths

    def test_nested_path(self):
        paths = extract_required_file_paths(
            "Edit app/services/auth.py to add the login route"
        )
        assert "app/services/auth.py" in paths

    def test_no_path_no_match(self):
        paths = extract_required_file_paths("Add a function to the package.")
        assert paths == []

    def test_no_duplicates(self):
        text = "Write looptools/__init__.py then read looptools/__init__.py"
        paths = extract_required_file_paths(text)
        assert paths.count("looptools/__init__.py") == 1


# ---------------------------------------------------------------------------
# build_faithfulness_prompt_block
# ---------------------------------------------------------------------------


class TestBuildFaithfulnessPromptBlock:
    def test_contains_preserve_instruction(self):
        block = build_faithfulness_prompt_block(_T3_TASK)
        assert "Preserve" in block or "preserve" in block

    def test_contains_required_artifact_names(self):
        block = build_faithfulness_prompt_block(_T3_TASK)
        assert "add_category" in block

    def test_empty_when_no_typed_symbols(self):
        block = build_faithfulness_prompt_block("Write a file that prints hello.")
        assert block == ""

    def test_empty_on_empty_input(self):
        assert build_faithfulness_prompt_block("") == ""

    def test_explicit_symbols_override(self):
        block = build_faithfulness_prompt_block(
            "some description", required_symbols=["my_func"]
        )
        assert "my_func" in block

    def test_explicit_empty_symbols_returns_empty(self):
        block = build_faithfulness_prompt_block("some description", required_symbols=[])
        assert block == ""


# ---------------------------------------------------------------------------
# the Plan correction request
# ---------------------------------------------------------------------------


def _correction(db_session, tmp_path, task: str) -> str:
    return _correction_prompt(
        SimpleNamespace(
            db=db_session,
            session_id=10,
            task_id=100,
            prompt=task,
            runtime_service=None,
            orchestration_state=SimpleNamespace(project_dir=str(tmp_path)),
        ),
        plan=[{"step_number": 1, "description": "Add it", "ops": []}],
        previous_output="",
        reasons=["the step changes nothing"],
    )


def _remark(db_session, text: str, *, session_id: int = 10, task_id: int = 100):
    db_session.add(
        LogEntry(
            session_id=session_id,
            task_id=task_id,
            level="INFO",
            message=f"[OPERATOR_GUIDANCE] {text}",
        )
    )
    db_session.commit()


def test_correction_names_the_requested_symbols(db_session, tmp_path):
    prompt = _correction(db_session, tmp_path, _T3_TASK)
    assert "do not rename or remove): `add_category`" in prompt
    assert "Remarks of the operator" not in prompt


def test_correction_shows_only_the_remarks_of_this_run(db_session, tmp_path):
    _remark(db_session, "Keep Python 3.8.")
    _remark(db_session, "Another session.", session_id=11)
    _remark(db_session, "Another Task.", task_id=101)
    prompt = _correction(db_session, tmp_path, "Write a simple file.")
    assert "Remarks of the operator:\n- Keep Python 3.8." in prompt
    assert "Another" not in prompt
