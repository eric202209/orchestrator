"""Planning reads the whole Task and ends with its numbered statements."""

from app.services.orchestration.planning.planner import PlannerService
from app.services.orchestration.planning.planning_prompts import render_task_checklist

TASK = (
    "Add half_up(value) to money.py.\nIt returns an int. "
    "A negative value raises ValueError."
)


def test_each_statement_is_numbered_once_at_the_end(tmp_path):
    prompt = PlannerService.build_minimal_planning_prompt(TASK, tmp_path)
    checklist = render_task_checklist(TASK)

    assert prompt.endswith(checklist)
    assert "R1. Add half_up(value) to money.py.\n" in checklist
    assert "R2. It returns an int.\n" in checklist
    assert "R3. A negative value raises ValueError.\n" in checklist


def test_a_long_task_is_not_cut_and_its_statements_are_not_repeated(tmp_path):
    task = "Keep this rule. " * 200 + "The last rule is LAST_RULE."

    assert render_task_checklist(task) == ""
    assert "LAST_RULE" in PlannerService.build_minimal_planning_prompt(task, tmp_path)
