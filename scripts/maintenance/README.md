# Maintenance Scripts

Operator-run tools, deployment helpers and the remaining historical
certification support. These files are not application entry points unless a
deployment script (`start.sh`, `dogfood_deploy.sh`, the Worker image) names
them.

## Retention policy

A script stays because a current consumer needs it: a deployment or startup
path, the C2 contained-execution procedure, an operator diagnostic or
recovery tool, the evaluation scorer, or production code and tests that use
it as a contract builder.

A dedicated test does not by itself justify keeping a script. When the
script's purpose is complete or superseded, retire the script, its dedicated
tests and its exclusive fixtures together. Before retiring, check static and
dynamic imports, shell and CI references, deployment scripts, and the
evaluation harnesses that are still in use. Keep the findings in the phase
report; Git history is the recovery mechanism. Do not copy retired scripts
into an archive.

Do not delete `scripts/evals/fixtures/` cases casually: they are the
evaluation corpus used by `scripts/evals/run_orchestrator_eval_slice.py` and
the scorer.

## Current contents

Deployment and runtime control:

- `dogfood_admission.py`, `dogfood_deploy.sh` - native deployment admission
  gate and deploy helper (checked by CI's deployment-contract job).
- `wait_for_celery_worker.py` - bounded Celery readiness probe used by
  `start.sh`.
- `project_process.py`, `redis_process_lifecycle.py` - project-scoped process
  identity and service-owned Redis lifecycle.
- `dogfood_backup.py`, `dogfood_restore.py`, `backup_preflight.py` - database
  backup and recovery (see `OPERATIONS.md`).

C2 contained execution (see `SETUP.md` and `OPERATIONS.md`):

- `p43_sandbox_bridge_host.sh`, `p43-sandbox-bridge*.service`,
  `p43-sandbox-bridge.compose-ai-agent.yml` -
  Host sandbox bridge installation and verification.
- `p43_sandbox_bridge_activate.sh`, `p43_sandbox_bridge_app_check.py` - one
  Host maintenance operation that replaces the installed Launcher, verifies it
  and can undo it (see `OPERATIONS.md`). The installer does every installation.
- `p43_c2_live_run.sh`, `p43_c2_worker_release.sh`,
  `p43_c2_trusted_submitter.py`, `p43_c2_provider_relay.py` - bounded C2
  Worker release, submission and single-route provider relay.
- `p43_ai_agent_preserve.py` - ai-agent container-layer preservation.

Worker identity and release (Phase 39 protected infrastructure):

- `worker_pin_worksheet.py` - offline Worker candidate-pin worksheet; never
  approves or installs a pin.
- `phase39_p0b/` - protected release packaging, approval and dependency
  evidence (see its README).
- `stage_r/` - Gate 1/Gate 2 checks for an operator-approved pinned
  conventional-Worker restart (see its README).

Diagnostics and evaluation:

- `check_openai_compatible_endpoint.py` - OpenAI-compatible endpoint check.
- `score_orchestrator_eval_case.py` - evaluation scorer for the
  `scripts/evals/` manifest.
- `planning_contract_report.py` - recent planning contract violations.
- `workspace_collision_audit.py` - read-only Project workspace collision audit.
- `sandbox_branch_cleanup.py` - managed sandbox branch inventory; `--apply`
  deletes only `orchestrator/task-<execution_id>` branches through the
  sandbox disposal ownership checks.
- `openclaw_binding_reconcile.py` - report-only by default; `--apply` removes
  only confirmed-stale ephemeral OpenClaw binding residue.
- `apply_openclaw_c1_patch.py` - version-pinned, reversible OpenClaw/pi-ai
  empty-tools compatibility patch; `scripts/evals/runtime3_serializer_regression.py`
  checks the patched serializer.

Phase 31 certification (retained):

- `phase31_certification_*.py` and `phase31_launch_precondition_f1{0,1,2}_*.py`
  - the Phase 31 certification runner and its scenario contracts. Production
  still accepts the `registered_scenario_contract` planner-contract shape
  this runner produces (`planner_contract` is a public retry-request field),
  and several lifecycle tests build their contracts through it. Retiring it
  needs those tests moved to direct contract fixtures first.
