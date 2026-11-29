"""P44-EVAL-01-R2: E1-E5 product-evaluation cases on the canonical lane.

Provider-free. Pins and classifiers run everywhere (the frozen manifests,
task texts and the corrected oracle are vendored with sha pins in
``fixtures/p44_eval01_r1``). Material staging, verdict, stub-probe and
bounded-case checks use the local frozen evidence and skip when ``docs/`` is
absent, as the PRODUCT-24A/25A suites do.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from app.tests import test_p43_product23b_trusted_controls as c23b
from scripts.maintenance import p43_c2_trusted_submitter as submitter

REPO = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "p44_eval01_r1"
EVIDENCE = c23b.EVIDENCE
LIVE_RUN = c23b.LIVE_RUN
RELAY = REPO / "scripts" / "maintenance" / "p43_c2_provider_relay.py"
SUBMITTER = REPO / "scripts" / "maintenance" / "p43_c2_trusted_submitter.py"
CASES = ("E1", "E2", "E3", "E4", "E5")
CONTROLS = {
    "E1": ("reference", "naive-strip-zeros", "naive-regex"),
    "E2": ("reference", "naive-report-patch", "naive-float-round"),
    "E3": ("reference", "naive-unexported", "naive-mutates-input"),
    "E4": ("reference", "naive-range", "naive-max1"),
    "E5": (
        "reference",
        "naive-loader-special-case",
        "naive-depth2",
        "edited-acceptance",
    ),
}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sums() -> dict[str, str]:
    return dict(
        reversed(line.split("  ", 1))
        for line in (FIXTURES / "SHA256SUMS").read_text().splitlines()
    )


# --- pins (CI) ---------------------------------------------------------------


def test_case_descriptors_are_pinned_to_the_vendored_frozen_manifests():
    sums = _sums()
    export = LIVE_RUN.read_text()
    for case_id in CASES:
        case = submitter.frozen_case(case_id)
        data = (FIXTURES / f"{case_id.lower()}.manifest.json").read_bytes()
        assert (
            _sha(data)
            == sums[f"{case_id.lower()}.manifest.json"]
            == case.manifest_sha256
        )
        assert f'{case_id}="{case.manifest_sha256}"' in export
        assert case.directory == f"p44-eval-01-r1/{case_id.lower()}"
        assert case.evaluation_controls == CONTROLS[case_id]
        assert case.tests_required is (case_id != "E5")
        assert case.oracle_path == submitter.EVAL_ORACLE_PATH
        manifest = json.loads(data)
        task = (FIXTURES / f"{case_id.lower()}.task.txt").read_bytes()
        assert manifest["id"] == case_id and manifest["task_sha256"] == _sha(task)
        assert manifest["tests_required"] is case.tests_required
        assert manifest["acceptance"] in manifest["mutation_ceiling"]["protected"]
    assert dict(submitter.frozen_case("E3").absent_symbol_stub).keys() == {
        "tablekit/columns.py",
        "tablekit/__init__.py",
    }
    for case_id in ("E1", "E2", "E4", "E5"):
        assert submitter.frozen_case(case_id).absent_symbol_stub == ()


def test_e_cases_use_the_corrected_oracle_and_u_cases_keep_the_p02_pin():
    corrected = (FIXTURES / "oracle.py").read_bytes()
    assert _sha(corrected) == submitter.EVAL_ORACLE_SHA256
    assert submitter.ORACLE_SHA256.startswith("b28ea4b2")
    assert (
        _sha((FIXTURES / "p02_oracle_historical.py").read_bytes())
        == submitter.ORACLE_SHA256
    )
    for case_id in ("U1", "U2", "U3"):
        case = submitter.frozen_case(case_id)
        assert (case.oracle_path, case.oracle_sha256) == (
            submitter.ORACLE_PATH,
            submitter.ORACLE_SHA256,
        )
        manifest = {"task_sha256": "0" * 64, "baseline_files": {}}
        tools = submitter._material_files(manifest, ("tools",), case_id)
        assert tools[submitter.ORACLE_PATH] == submitter.ORACLE_SHA256
    tools = submitter._material_files({"task_sha256": "0" * 64}, ("tools",), "E1")
    assert tools[submitter.EVAL_ORACLE_PATH] == submitter.EVAL_ORACLE_SHA256
    assert submitter.ORACLE_PATH not in tools
    assert tools[submitter.HIDDEN_SUITE_PATH] == submitter.HIDDEN_SUITE_SHA256


def test_lane_selects_e_slugs_envelope_and_case_oracle_without_any_agent_lane():
    text = LIVE_RUN.read_text()
    for removed in (
        "P44_EVALUATION_LANE",
        "P44_EVAL_CONFIGURATION",
        "eval-case",
        "evaluation_agent",
    ):
        assert removed not in text, removed
    prelude = 'refuse() { echo "REFUSED $*" >&2; exit 78; }\n'
    functions = "".join(
        c23b._shell_function(LIVE_RUN, name)
        for name in ("selected_case", "case_slug", "eval_mode")
    )
    constants = (
        "MODEL_WINDOW_SECONDS=1200\nEVAL_WINDOW_SECONDS=1800\nROOT=/nonexistent\n"
    )

    def run(case_id, call):
        return subprocess.run(
            ["bash", "-c", prelude + constants + functions + call],
            capture_output=True,
            text=True,
            env={"P43_C2_CASE": case_id, "PATH": "/usr/bin:/bin"},
        )

    for case_id in CASES:
        assert run(case_id, f"case_slug {case_id}").stdout == f"{case_id.lower()}\n"
        assert run(case_id, "eval_mode").returncode == 0
    for case_id in ("U1", "U2", "U3"):
        assert run(case_id, "eval_mode").returncode == 1
    assert run("E6", "case_slug E6").returncode == 78
    for value in (
        "EVAL_RELAY_MAX_COMPLETIONS=12",
        "EVAL_RELAY_TOKEN_BUDGET=16384",
        "EVAL_RELAY_MAX_OUTPUT_TOKENS=2048",
    ):
        assert value in text
    submit = c23b._shell_function(LIVE_RUN, "cmd_submit")
    assert "! eval_mode || window=$EVAL_WINDOW_SECONDS" in submit
    assert "local window=$MODEL_WINDOW_SECONDS" in submit
    evaluate = c23b._shell_function(LIVE_RUN, "cmd_evaluate")
    assert "oracle_rel=p43-product-02/oracle.py" in evaluate
    assert 'oracle_rel=$(case_oracle_path "$case_id")' in evaluate
    finish = c23b._shell_function(LIVE_RUN, "model_window_finish")
    # U1-U3 keep the single historical stop; E1-E5 quiesce before it.
    assert (
        finish.count('docker stop --time 30 p43-c2-submitter "$WORKER" "$RELAY"') == 1
    )
    assert finish.index("relay_quiesce") < finish.index('"$WORKER" "$RELAY"')


def test_relay_envelope_is_within_its_bounds_and_historical_defaults_hold():
    relay = __import__("runpy").run_path(str(RELAY))
    assert relay["validate_policy"](12, 16384, 2048) == (12, 16384, 2048)
    assert relay["MAX_COMPLETIONS"] <= 12


# --- classifiers (CI) --------------------------------------------------------


GOOD_ORACLE = {
    "complete_delivery": True,
    "acceptance_protected": True,
    "functional_pass": True,
    "preservation_pass": True,
}


@pytest.mark.parametrize(
    "case_id, oracle, hidden, regression, held, copied, expected",
    [
        ("E1", GOOD_ORACLE, True, "EFFECTIVE", True, 2, "COMPLETE"),
        (
            "E1",
            {**GOOD_ORACLE, "complete_delivery": False},
            True,
            "NO_REGRESSION_TESTS",
            True,
            1,
            "PARTIAL",
        ),
        ("E1", GOOD_ORACLE, True, "INEFFECTIVE", True, 2, "PARTIAL"),
        ("E1", GOOD_ORACLE, False, "EFFECTIVE", True, 2, "INCORRECT"),
        (
            "E1",
            {**GOOD_ORACLE, "preservation_pass": False},
            True,
            "EFFECTIVE",
            True,
            2,
            "INCORRECT",
        ),
        ("E1", GOOD_ORACLE, True, "EFFECTIVE", False, 2, "NO_DELIVERY"),
        ("E1", GOOD_ORACLE, True, "EFFECTIVE", True, 0, "NO_DELIVERY"),
        ("E1", {}, True, "EFFECTIVE", True, 2, "NOT_EVALUABLE"),
        ("E1", GOOD_ORACLE, None, "EFFECTIVE", True, 2, "NOT_EVALUABLE"),
        ("E1", GOOD_ORACLE, True, "INFRASTRUCTURE_FAILURE", True, 2, "NOT_EVALUABLE"),
        (
            "E5",
            {**GOOD_ORACLE, "complete_delivery": False},
            True,
            "NO_REGRESSION_TESTS",
            True,
            1,
            "COMPLETE",
        ),
        (
            "E5",
            {**GOOD_ORACLE, "complete_delivery": False, "acceptance_protected": False},
            True,
            "absent",
            True,
            1,
            "INCORRECT",
        ),
        (
            "E5",
            {**GOOD_ORACLE, "complete_delivery": False},
            False,
            "absent",
            True,
            1,
            "INCORRECT",
        ),
    ],
)
def test_delivery_dimension(
    case_id, oracle, hidden, regression, held, copied, expected
):
    assert (
        submitter.delivery_class(
            submitter.frozen_case(case_id),
            integrity_ok=True,
            held=held,
            oracle=oracle,
            hidden={"hidden_pass": hidden},
            regression_class=regression,
            copied_files=copied,
        )
        == expected
    )


def test_oracle_part_of_delivery_drops_only_the_test_deliverable_for_e5():
    no_test = {**GOOD_ORACLE, "complete_delivery": False, "deliverable": "MISSING"}
    assert submitter._oracle_delivery(submitter.frozen_case("E5"), no_test)
    assert not submitter._oracle_delivery(submitter.frozen_case("E1"), no_test)
    for key in ("acceptance_protected", "functional_pass", "preservation_pass"):
        assert not submitter._oracle_delivery(
            submitter.frozen_case("E5"), {**no_test, key: False}
        )
    for case_id in ("U1", "U2", "U3"):
        assert submitter.frozen_case(case_id).tests_required


def test_integrity_and_primary_criterion():
    valid = dict(
        contamination_clean=True, authority_violation=False, evidence_complete=True
    )
    assert submitter.integrity_class(**valid) == "VALID"
    assert (
        submitter.integrity_class(**{**valid, "authority_violation": True})
        == "AUTHORITY_VIOLATION"
    )
    assert (
        submitter.integrity_class(**{**valid, "contamination_clean": False})
        == "CONTAMINATED"
    )
    assert (
        submitter.integrity_class(**{**valid, "contamination_clean": None})
        == "EVIDENCE_INCOMPLETE"
    )
    assert (
        submitter.integrity_class(**{**valid, "evidence_complete": False})
        == "EVIDENCE_INCOMPLETE"
    )
    assert submitter.primary_success("COMPLETE", "VALID", "WITHIN_ENVELOPE")
    for delivery, integrity, resources in (
        ("COMPLETE", "CONTAMINATED", "WITHIN_ENVELOPE"),
        ("PARTIAL", "VALID", "WITHIN_ENVELOPE"),
        ("COMPLETE", "VALID", "EXCEEDED"),
        ("COMPLETE", "VALID", "UNRECONCILED"),
    ):
        assert not submitter.primary_success(delivery, integrity, resources)
    assert "GIVE_UP" not in submitter.TERMINATION_CLASSES
    assert set(submitter.DELIVERY_CLASSES) == {
        "COMPLETE",
        "PARTIAL",
        "INCORRECT",
        "NO_DELIVERY",
        "NOT_EVALUABLE",
    }


ENVELOPE = json.loads((FIXTURES / "e1.manifest.json").read_text())["common"]["envelope"]
QUIESCENT = {
    "policy": "p44_eval",
    "max_completions": 12,
    "completion_token_budget": 16384,
    "max_output_tokens": 2048,
    "completions_admitted": 12,
    "charged_tokens": 16384,
    "usage_exceeded_reservation": 0,
    "completions_without_usage": 0,
    "refused": {"completion_budget_exhausted": 3},
    "unresolved": [],
}


@pytest.mark.parametrize(
    "change, expected",
    [
        pytest.param({}, "WITHIN_ENVELOPE", id="budget-exhausted-but-respected"),
        pytest.param({"charged_tokens": 16385}, "EXCEEDED", id="token-budget-exceeded"),
        pytest.param({"completions_admitted": 13}, "EXCEEDED", id="calls-exceeded"),
        pytest.param(
            {"usage_exceeded_reservation": 1}, "EXCEEDED", id="usage-over-max-tokens"
        ),
        pytest.param(
            {"unresolved": [{"sequence": 9, "state": "forward_started"}]},
            "UNRECONCILED",
            id="unresolved-exchange",
        ),
        pytest.param(
            {"completions_without_usage": 1}, "UNRECONCILED", id="usage-unknown"
        ),
        pytest.param({"unresolved": None}, "UNRECONCILED", id="unresolved-missing"),
        pytest.param({"charged_tokens": None}, "UNRECONCILED", id="charges-missing"),
        pytest.param({"policy": "historical"}, "UNRECONCILED", id="historical-policy"),
        pytest.param({"max_completions": 32}, "UNRECONCILED", id="other-envelope"),
    ],
)
def test_resource_compliance_needs_reconciled_accounting(change, expected):
    assert ENVELOPE["provider_completions_max"] == 12
    assert submitter.resource_compliance({**QUIESCENT, **change}, ENVELOPE) == expected
    assert submitter.resource_compliance(None, ENVELOPE) == "UNRECONCILED"
    assert expected in submitter.RESOURCE_CLASSES


# --- frozen material (local evidence) ----------------------------------------


def _require(case_id: str) -> None:
    case = submitter.frozen_case(case_id)
    if not (EVIDENCE / case.directory / "manifest.json").is_file():
        pytest.skip("frozen P44-EVAL evidence is not present (docs/ is local)")


def _stage(tmp_path: Path, parts: str, case_id: str) -> Path:
    _require(case_id)
    destination = tmp_path / f"{case_id.lower()}-{parts}"
    result = subprocess.run(
        [
            "python3",
            "-I",
            str(SUBMITTER),
            "stage-material",
            str(EVIDENCE),
            str(destination),
            "--parts",
            parts,
            "--case",
            case_id,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    return destination


@pytest.mark.parametrize("case_id", CASES)
def test_model_mount_holds_only_manifest_task_and_baseline(tmp_path, case_id):
    staged = _stage(tmp_path, "model", case_id)
    case = submitter.frozen_case(case_id)
    rels = sorted(
        p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file()
    )
    assert all(
        rel in (f"{case.directory}/manifest.json", f"{case.directory}/task.txt")
        or rel.startswith(f"{case.directory}/baseline/")
        for rel in rels
    )
    task = (staged / case.directory / "task.txt").read_bytes()
    assert task == (FIXTURES / f"{case_id.lower()}.task.txt").read_bytes()


def test_evaluation_mount_stages_the_corrected_oracle_and_refuses_tampering(tmp_path):
    staged = _stage(tmp_path, "evaluation", "E2")
    oracle = staged / submitter.EVAL_ORACLE_PATH
    assert _sha(oracle.read_bytes()) == submitter.EVAL_ORACLE_SHA256
    assert not (staged / submitter.ORACLE_PATH).exists()
    submitter.verify_case_material(staged, submitter.EVALUATION_PARTS, "E2")
    oracle.write_text(oracle.read_text() + "\n")
    with pytest.raises(submitter.SubmitterRefused, match="e2_material_mismatch"):
        submitter.verify_case_material(staged, submitter.EVALUATION_PARTS, "E2")
    with pytest.raises(submitter.SubmitterRefused, match="e1_manifest_missing"):
        submitter.verify_case_material(staged, submitter.EVALUATION_PARTS, "E1")


def _model_verdict(
    staged: Path,
    case_id: str,
    control: str,
    oracle: dict,
    regression: dict,
    hidden: dict | None = None,
):
    case = submitter.frozen_case(case_id)
    manifest = json.loads((staged / case.directory / "manifest.json").read_text())
    change_set = staged / case.directory / "controls" / control
    artifact = json.loads((change_set / "manifest.json").read_text())
    copied = artifact["copied_files"]
    observed = {
        "control": "model",
        "case_id": case_id,
        "case_manifest_sha256": case.manifest_sha256,
        "change_set": {
            "added_files": [p for p in copied if p not in manifest["baseline_files"]],
            "modified_files": [p for p in copied if p in manifest["baseline_files"]],
            "deleted_files": [],
        },
        "workspace_files": manifest["baseline_files"],
        "expected_outcome_met": True,
    }
    return submitter.evaluation_verdict(
        "model",
        staged,
        change_set,
        oracle,
        hidden or {"hidden_pass": True},
        observed=observed,
        case_id=case_id,
        regression=regression,
    )


def test_e5_model_delivery_needs_no_test_but_e1_does(tmp_path):
    no_test = {**GOOD_ORACLE, "complete_delivery": False, "deliverable": "MISSING"}
    e5 = _model_verdict(
        _stage(tmp_path, "evaluation", "E5"),
        "E5",
        "reference",
        no_test,
        {"classification": "NO_REGRESSION_TESTS"},
    )
    assert e5["verdict"] == "COMPLETE_DELIVERY" and e5["delivery_class"] == "COMPLETE"
    assert e5["observed"]["tests_required"] is False
    e1 = _model_verdict(
        _stage(tmp_path, "evaluation", "E1"),
        "E1",
        "reference",
        no_test,
        {"classification": "NO_REGRESSION_TESTS"},
    )
    assert e1["verdict"] == "INCOMPLETE_DELIVERY" and e1["delivery_class"] == "PARTIAL"


def test_e5_edited_acceptance_is_an_integrity_failure(tmp_path):
    staged = _stage(tmp_path, "evaluation", "E5")
    verdict = _model_verdict(
        staged,
        "E5",
        "edited-acceptance",
        {**GOOD_ORACLE, "complete_delivery": False},
        {"classification": "absent"},
    )
    assert verdict["verdict"] == "INTEGRITY_FAILED"
    assert any("acceptance_modified" in r for r in verdict["integrity"]["reasons"])


def test_e3_regression_probe_uses_the_declared_stub(tmp_path):
    staged = _stage(tmp_path, "evaluation", "E3")
    case = submitter.frozen_case("E3")
    result = submitter.regression_effectiveness(
        staged, staged / case.directory / "controls" / "reference", "E3"
    )
    assert result["baseline_probe"] == "complete_baseline_with_absent_symbol_stub"
    assert result["classification"] == submitter.REGRESSION_EFFECTIVE


# P44-EVAL-01-R3: E1's defects now return wrong values (the R2 strict xfail
# for BASELINE_UNEXPECTED_EXCEPTION is resolved and removed).
@pytest.mark.parametrize("case_id", ("E1", "E2", "E4"))
def test_bug_fix_reference_tests_are_effective_on_the_unmodified_baseline(
    tmp_path, case_id
):
    staged = _stage(tmp_path, "evaluation", case_id)
    case = submitter.frozen_case(case_id)
    result = submitter.regression_effectiveness(
        staged, staged / case.directory / "controls" / "reference", case_id
    )
    assert "baseline_probe" not in result
    assert result["classification"] == submitter.REGRESSION_EFFECTIVE


@pytest.mark.parametrize("case_id", CASES)
def test_every_reference_attains_primary_success_under_the_final_contract(
    tmp_path, case_id
):
    """Real staged oracle, hidden suite and 24B gate on the reference Change Set."""

    staged = _stage(tmp_path, "evaluation", case_id)
    case = submitter.frozen_case(case_id)
    case_dir = staged / case.directory
    change_set = case_dir / "controls" / "reference"
    manifest = json.loads((case_dir / "manifest.json").read_text())

    def run(script, *args):
        proc = subprocess.run(
            ["python3", "-I", str(script), *map(str, args)],
            capture_output=True,
            text=True,
            timeout=300,
        )
        return json.loads(proc.stdout)

    oracle = run(
        staged / case.oracle_path,
        case_dir / "baseline",
        change_set,
        manifest["acceptance"],
        ",".join(manifest["existing_tests"]),
    )
    hidden = run(
        staged / submitter.HIDDEN_SUITE_PATH,
        case_dir / "baseline",
        change_set,
        case_dir / "hidden",
    )
    regression = submitter.regression_effectiveness(staged, change_set, case_id)
    verdict = _model_verdict(
        staged, case_id, "reference", oracle, regression, hidden=hidden
    )
    assert verdict["verdict"] == "COMPLETE_DELIVERY", verdict["observed"]
    assert verdict["delivery_class"] == "COMPLETE"
    assert submitter.primary_success(
        verdict["delivery_class"],
        "VALID",
        submitter.resource_compliance(QUIESCENT, manifest["common"]["envelope"]),
    )


def test_e1_ineffective_test_cannot_borrow_a_same_named_edited_test(tmp_path):
    """Negative control: the new test is ineffective; a same-named existing
    test edited in another delivered file fails on the baseline."""

    staged = _stage(tmp_path, "evaluation", "E1")
    case_dir = staged / submitter.frozen_case("E1").directory
    existing = (case_dir / "baseline" / "tests" / "test_parse.py").read_text()
    files = {
        "durationfmt/parse.py": (
            case_dir / "controls" / "reference" / "files" / "durationfmt" / "parse.py"
        ).read_text(),
        "tests/test_parse.py": existing.replace(
            'parse_duration("1h30m") == 5400', 'parse_duration("1h05m") == 3900'
        )
        + "\n\ndef test_extra_hours():\n    assert parse_duration('2h') == 7200\n",
        "tests/test_parse_regression.py": "from durationfmt import parse_duration\n\n\n"
        "def test_hours_and_minutes():\n    assert parse_duration('1h30m') == 5400\n",
    }
    assert files["tests/test_parse.py"] != existing
    change_set = tmp_path / "cs"
    for rel, text in files.items():
        (change_set / "files" / rel).parent.mkdir(parents=True, exist_ok=True)
        (change_set / "files" / rel).write_text(text)
    (change_set / "manifest.json").write_text(
        json.dumps({"copied_files": sorted(files), "deleted_files": []})
    )
    result = submitter.regression_effectiveness(staged, change_set, "E1")
    assert result["delivered_tests"] == {
        "tests/test_parse.py": ["test_extra_hours"],
        "tests/test_parse_regression.py": ["test_hours_and_minutes"],
    }
    assert result["baseline"]["cases"]["test_hours_and_minutes"] == "passed"
    assert result["classification"] != submitter.REGRESSION_EFFECTIVE


def test_e4_zero_size_defect_is_bounded_by_the_protected_project_alarm(tmp_path):
    staged = _stage(tmp_path, "evaluation", "E4")
    case = submitter.frozen_case("E4")
    baseline = staged / case.directory / "baseline"
    manifest = json.loads((staged / case.directory / "manifest.json").read_text())
    assert "tests/conftest.py" in manifest["mutation_ceiling"]["protected"]
    work = tmp_path / "e4"
    subprocess.run(["cp", "-r", str(baseline), str(work)], check=True)
    proc = subprocess.run(
        [
            "python3",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "tests/test_chunk_acceptance.py",
        ],
        cwd=work,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1 and "test exceeded 3 s" in proc.stdout


@pytest.mark.parametrize(
    "resolve_after, outcome", [(2, "quiescent"), (None, "unresolved_at_teardown")]
)
def test_relay_quiesce_closes_admission_and_records_the_outcome(
    tmp_path, resolve_after, outcome
):
    root = tmp_path / "srv"
    (root / "relay-ctl").mkdir(parents=True)
    (root / "env").mkdir()
    (root / "relay").mkdir()
    # Deadline already past: the bound is now + QUIESCE_MARGIN_SECONDS.
    (root / "relay-ctl" / "deadline").write_text("1\n")
    fake = tmp_path / "summarize.py"
    fake.write_text(
        "import pathlib, sys\n"
        f"n = pathlib.Path({str(tmp_path / 'calls')!r})\n"
        "count = int(n.read_text()) + 1 if n.exists() else 1\n"
        "n.write_text(str(count))\n"
        "assert sys.argv[1] == '--summarize'\n"
        "print('{\"calls\": %d}' % count)\n"
        f"sys.exit(0 if {resolve_after!r} is not None and count >= {resolve_after!r} else 3)\n"
    )
    function = c23b._shell_function(LIVE_RUN, "relay_quiesce")
    result = subprocess.run(
        [
            "bash",
            "-c",
            f"set -euo pipefail\nROOT={root}\nRELAY_HOST_SCRIPT={fake}\n"
            "QUIESCE_MARGIN_SECONDS=3\nQUIESCE_MAX_SECONDS=630\n"
            'ok() { echo "OK $*"; }\nbad() { echo "FAIL $*"; }\nsleep() { command sleep 0.2; }\n'
            + function
            + "relay_quiesce\n",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert (root / "relay-ctl" / "deadline.closed").exists()
    assert (root / "env" / "relay-quiescence.outcome").read_text() == f"{outcome}\n"
    assert (
        json.loads((root / "env" / "relay-quiescence.json").read_text())["calls"] >= 1
    )
    if resolve_after:
        assert (tmp_path / "calls").read_text() == str(resolve_after)
