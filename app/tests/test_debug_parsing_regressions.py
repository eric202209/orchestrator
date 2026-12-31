from __future__ import annotations


from app.services.orchestration.validation.parsing import (
    extract_plan_steps,
    extract_structured_text,
)
from app.services.agents.openclaw_service import OpenClawSessionService


def test_extract_structured_text_prefers_final_assistant_visible_text():
    payload = {
        "meta": {"durationMs": 1234},
        "finalAssistantVisibleText": '```json\n[{"step_number":1,"description":"x","commands":[],"verification":null,"rollback":null,"expected_files":[]}]\n```',
    }

    text = extract_structured_text(payload)

    assert "step_number" in text


def test_openclaw_response_parser_recovers_final_assistant_visible_text():
    service = OpenClawSessionService.__new__(OpenClawSessionService)
    stdout = '{"stopReason":"stop","finalAssistantVisibleText":"```json\\n[{\\"step_number\\":1,\\"description\\":\\"x\\",\\"commands\\":[],\\"verification\\":null,\\"rollback\\":null,\\"expected_files\\":[]}]\\n```"}'
    completed = __import__("subprocess").CompletedProcess(
        args=["openclaw", "agent"],
        returncode=0,
        stdout=stdout,
        stderr="",
    )

    result = OpenClawSessionService._parse_openclaw_response(service, completed)

    assert result["status"] == "completed"
    assert "step_number" in result["output"]


def test_openclaw_response_parser_surfaces_aborted_payload_as_failure():
    service = OpenClawSessionService.__new__(OpenClawSessionService)
    service.session_model = None
    service._log_entry = lambda *args, **kwargs: None
    payload = '{"total":0,"aborted":true,"source":"run","generatedAt":1777555426260}'
    completed = __import__("subprocess").CompletedProcess(
        args=["openclaw", "agent"],
        returncode=0,
        stdout=payload,
        stderr="",
    )

    result = OpenClawSessionService._parse_openclaw_response(service, completed)

    assert result["status"] == "failed"
    assert result["error"]


def test_extract_plan_steps_can_unwrap_final_assistant_visible_text_string():
    payload = {
        "finalAssistantVisibleText": '```json\n[{"step_number":1,"description":"x","commands":[],"verification":null,"rollback":null,"expected_files":[]}]\n```'
    }

    plan = extract_plan_steps(payload)

    assert plan is not None
    assert len(plan) == 1
    assert plan[0]["step_number"] == 1


def test_extract_plan_steps_can_unwrap_stringified_wrapper_payload():
    wrapped = (
        '{"finalAssistantVisibleText":"```json\\n['
        '{\\"step_number\\":1,\\"description\\":\\"x\\",\\"commands\\":[],'
        '\\"verification\\":null,\\"rollback\\":null,\\"expected_files\\":[]}'
        ']\\n```"}'
    )

    plan = extract_plan_steps(wrapped)

    assert plan is not None
    assert len(plan) == 1
    assert plan[0]["description"] == "x"


def test_extract_structured_text_recovers_visible_text_from_partial_fragment():
    fragment = (
        '"total": 0\n'
        '"systemPrompt": {\n'
        '"finalAssistantVisibleText": "[\\n  {\\n'
        '    \\"step_number\\": 1,\\n'
        '    \\"description\\": \\"Inspect planning parser\\",\\n'
        '    \\"commands\\": [\\"rg parsing app/services/orchestration/validation\\"],\\n'
        '    \\"verification\\": \\"python3 -m pytest app/tests/test_debug_parsing_regressions.py -q\\",\\n'
        '    \\"rollback\\": null,\\n'
        '    \\"expected_files\\": []\\n'
        '  }\\n]"\n'
    )

    text = extract_structured_text(fragment)
    plan = extract_plan_steps(text)
    direct_plan = extract_plan_steps(fragment)

    assert text.startswith("[\n")
    assert plan is not None
    assert plan[0]["description"] == "Inspect planning parser"
    assert direct_plan is not None
    assert direct_plan[0]["description"] == "Inspect planning parser"
