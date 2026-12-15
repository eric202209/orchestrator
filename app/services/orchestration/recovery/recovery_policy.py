"""Phase 17A/17B: Versioned recovery policy table.

Maps failure_class strings to deterministic recovery strategies.
Day-one routing mirrors Phase 16 exactly — no new strategies, no policy changes.
The only new routing is wrapper_timeout_noise → annotate_and_continue,
a validated maintenance finding.
"""

from __future__ import annotations

from dataclasses import dataclass

POLICY_VERSION = "v3"

# Strategy names
STRATEGY_EXISTING_RECOVERY = "existing_recovery"
STRATEGY_ANNOTATE_AND_CONTINUE = "annotate_and_continue"
STRATEGY_TERMINAL = "terminal"


@dataclass(frozen=True)
class PolicyRule:
    failure_class: str
    strategy: str
    consumes_budget: bool
    note: str


# These legacy failure classes keep their historical audit routing label.
# FailureCoordinator still owns retries/terminal handling; this does not
# dispatch the retired model-patch Execution Recovery route.
HISTORICAL_RECOVERY_ROUTED_FAILURE_CLASSES = (
    "pytest_failure",
    "import_error",
    "module_not_found",
    "runtime_assertion_failure",
    "completion_validation_failed",
    "missing_dependency",
    "syntax_error",
    "source_step_validation",
    "missing_requested_symbol",
)

RECOVERY_POLICY_V1: dict[str, PolicyRule] = {
    # ── Existing recovery-eligible classes ───────────────────────────────────
    **{
        fc: PolicyRule(
            failure_class=fc,
            strategy=STRATEGY_EXISTING_RECOVERY,
            consumes_budget=True,
            note="eligible for ExecutionRecoveryService (Phase 13B)",
        )
        for fc in HISTORICAL_RECOVERY_ROUTED_FAILURE_CLASSES
    },
    # ── New in 17A: wrapper timeout noise ────────────────────────────────────
    "wrapper_timeout_noise": PolicyRule(
        failure_class="wrapper_timeout_noise",
        strategy=STRATEGY_ANNOTATE_AND_CONTINUE,
        consumes_budget=False,
        note="validated maintenance finding: timeout after task completion is noise",
    ),
    # ── Terminal classes ──────────────────────────────────────────────────────
    "bounded_debug_repair_timeout": PolicyRule(
        failure_class="bounded_debug_repair_timeout",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="bounded debug repair timeout — no recovery",
    ),
    "provider_request_contract_rejected": PolicyRule(
        failure_class="provider_request_contract_rejected",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="typed deterministic provider request rejection — no recovery",
    ),
    "execution_route_refused": PolicyRule(
        failure_class="execution_route_refused",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="P44-CORE-01: C2 route refused local execution — no recovery",
    ),
    "planning_lock_contention": PolicyRule(
        failure_class="planning_lock_contention",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="planning lock contention — no recovery",
    ),
    "planning_circuit_open": PolicyRule(
        failure_class="planning_circuit_open",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="P46C-01-C3: Planning circuit breaker already open — no recovery",
    ),
    "project_mutation_lock_conflict": PolicyRule(
        failure_class="project_mutation_lock_conflict",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="project mutation lock conflict — no recovery",
    ),
    "planning_timeout": PolicyRule(
        failure_class="planning_timeout",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="planning timeout — no recovery",
    ),
    "execution_timeout": PolicyRule(
        failure_class="execution_timeout",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="execution timeout — no recovery",
    ),
    # P47-ARCH-23: the 17B terminal Reflection request is retired.  These
    # classes always ended terminal; they now do so without a provider call.
    "debug_parse_error": PolicyRule(
        failure_class="debug_parse_error",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="debug parse error — no recovery",
    ),
    "unknown_failure": PolicyRule(
        failure_class="unknown_failure",
        strategy=STRATEGY_TERMINAL,
        consumes_budget=False,
        note="unknown failure — no recovery",
    ),
}

_DEFAULT_TERMINAL_RULE = PolicyRule(
    failure_class="__default__",
    strategy=STRATEGY_TERMINAL,
    consumes_budget=False,
    note="default: unrecognised failure class",
)


class PolicyTable:
    """Versioned policy table lookup."""

    VERSION: str = POLICY_VERSION

    @staticmethod
    def lookup(failure_class: str) -> PolicyRule:
        """Return the PolicyRule for a failure_class, defaulting to terminal."""
        return RECOVERY_POLICY_V1.get(failure_class, _DEFAULT_TERMINAL_RULE)
