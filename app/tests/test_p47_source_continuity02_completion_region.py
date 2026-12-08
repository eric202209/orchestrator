"""P47-SOURCE-CONTINUITY-02 completion source continuity regressions."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

from app.services.orchestration.phases.completion_repair_capsule import (
    MAX_SOURCE_CONTENT_PER_FILE_CHARS,
    build_bounded_completion_repair_prompt,
    build_completion_repair_capsule,
)
from app.services.orchestration.planning.source_materialization import (
    current_source_version_identity,
)
from app.services.orchestration.types import CandidateFinding, CandidateValidationResult


def _large_source() -> str:
    return (
        "".join(f"# filler {index}\n" for index in range(260))
        + ("def target(value):\n" "    return value + 1\n" "\n")
        + "# tail\n"
    )


def _validation(path: str, line_number: int) -> CandidateValidationResult:
    finding = CandidateFinding(
        rule_id="focused_pytest_failed",
        source="pytest",
        category="test",
        severity="error",
        attribution="candidate_introduced",
        repairable=True,
        message="current source line failed",
        evidence={"paths": [path], "line_number": line_number},
    )
    return CandidateValidationResult(
        stage="task_completion",
        status="repair_required",
        profile="implementation",
        reasons=[f"{path}:{line_number}: assertion failed"],
        findings=[finding],
    )


def _capsule(project_dir: Path, line_number: int):
    return build_completion_repair_capsule(
        task_prompt="repair the failing implementation",
        completion_validation=_validation("src/large.py", line_number),
        orchestration_state=SimpleNamespace(
            project_dir=project_dir, execution_results=[]
        ),
    )


def test_completion_repair_preserves_current_middle_finding_region_after_line_shift(
    tmp_path: Path,
) -> None:
    path = tmp_path / "src" / "large.py"
    path.parent.mkdir()
    path.write_text(_large_source(), encoding="utf-8")
    before_line = (
        path.read_text(encoding="utf-8").splitlines().index("def target(value):") + 1
    )
    before_capsule = _capsule(tmp_path, before_line)
    before_version = before_capsule.source_file_metadata["src/large.py"][
        "source_version_identity"
    ]

    path.write_text(
        "# inserted 0\n# inserted 1\n" + path.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    current_text = path.read_text(encoding="utf-8")
    current_line = current_text.splitlines().index("def target(value):") + 1
    capsule = _capsule(tmp_path, current_line)
    prompt = build_bounded_completion_repair_prompt(capsule, 2)
    metadata = capsule.source_file_metadata["src/large.py"]

    assert before_version != metadata["source_version_identity"]
    assert metadata["source_version_identity"] == current_source_version_identity(path)
    assert (
        metadata["source_content_hash"]
        == hashlib.sha256(current_text.encode("utf-8")).hexdigest()
    )
    assert metadata["selection"] == "finding_line_region"
    assert metadata["visible_lines"][0] <= current_line <= metadata["visible_lines"][1]
    assert "def target(value):" in capsule.source_file_contents["src/large.py"]
    assert "[TRUNCATED: bounded finding region only]" in prompt
    assert "source_version_identity=" in prompt
    assert "source_content_hash=" in prompt
    assert (
        len(capsule.source_file_contents["src/large.py"])
        <= MAX_SOURCE_CONTENT_PER_FILE_CHARS
    )


def test_invalid_completion_line_locator_falls_back_to_truthful_prefix(
    tmp_path: Path,
) -> None:
    path = tmp_path / "src" / "large.py"
    path.parent.mkdir()
    path.write_text(_large_source(), encoding="utf-8")

    capsule = _capsule(tmp_path, 99999)
    prompt = build_bounded_completion_repair_prompt(capsule, 2)
    metadata = capsule.source_file_metadata["src/large.py"]

    assert metadata["selection"] == "prefix"
    assert "def target(value):" not in capsule.source_file_contents["src/large.py"]
    assert "[TRUNCATED: only the first" in prompt
    assert "[TRUNCATED: bounded finding region only]" not in prompt


def test_unsupported_path_does_not_create_completion_source_evidence(
    tmp_path: Path,
) -> None:
    capsule = build_completion_repair_capsule(
        task_prompt="repair",
        completion_validation=_validation("../outside.py", 3),
        orchestration_state=SimpleNamespace(project_dir=tmp_path, execution_results=[]),
    )

    assert capsule.relevant_files == []
    assert capsule.source_file_contents == {}
    assert capsule.source_file_metadata == {}
