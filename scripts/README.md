# Scripts

Operational scripts kept here are project-specific helpers. Runtime startup is
handled by `../start.sh`; service logs are written directly to `../logs/`.

## Session And Replay Inspection

- `capture_replay_report.py` - capture semantic replay reports from event journals.
- `capture_task_evidence_bundle.py` - capture a stable per-TaskExecution evidence bundle.
- `inspect_session_state.py` - inspect one session in SQLite.
- `inspect_task_execution_attempts.py` - inspect task execution attempts.
- `inspect_event_journal.py` - inspect orchestration event journals.
- `inspect_runtime_logs.py` - inspect runtime log identity coverage.
- `inspect_checkpoints.py` - inspect checkpoint contents.
- `diagnose_planning_stuck.py` - diagnose planning/session stalls.
- `session_outcome_report.py` - summarize recent session outcomes.
- `workspace_evidence_report.py` - summarize workspace/change-set evidence for recent task executions.
- `failure_taxonomy.py` - classify recent failures into reusable failure buckets.
- `phase18e_collect_real_session_validator_evidence.py` - read-only aggregation of Phase 18B/18C validator/recovery telemetry from persisted sessions and their event journals.

## Planning And Knowledge

- `validate_plan_json.py` - validate planner JSON against the deterministic plan contract.
- `planning_floor_check.py` - run an OpenClaw planning-floor diagnostic.
- `ingest_knowledge.py` - ingest knowledge documents into SQLite and Qdrant.
  For the compact laptop Ollama Docker runtime, prefer
  `./wsl-start.sh --ollama --ingest-knowledge`, or:
  `docker compose -f docker-compose.windows.yml exec -T orchestrator python scripts/planning_and_knowledge/ingest_knowledge.py --source-dir /app --qdrant-url http://qdrant:6333`.

## Developer Utilities

- `../wsl-start.sh --ollama` dispatches to `wsl-ollama-start.sh` for the compact WSL2 Docker/Ollama startup path.
- `developer_utilities/wsl-ollama-start.sh` - implementation used by the public Ollama startup helper.
- `windows_health_check.ps1` - Windows-side Docker/Ollama/backend health checks.
- `format-python.sh` - format backend Python files with Black.
- `security_check.sh` - scan tracked source-like files for likely secret exposure.
- `orchestrator-mobile-api.sh` - call mobile API endpoints using local env credentials.
- `kill-all.sh` - force-kill local development processes.

## Maintenance

See `scripts/maintenance/README.md` for the current contents and the
retention policy. A dedicated test does not by itself keep a historical
script: completed or superseded scripts are retired together with their
dedicated tests and exclusive fixtures, and Git history is the recovery
mechanism. P48-ARCH-06 retired the RR1 research harness, the POST33 MODEL2-4
discovery experiments, the Phase 12C/12E evaluation analyzers, the Phase 40
benchmark framework, the Phase 10K pilot runner, the Phase 36 BR2/ER4 and
Phase 37 G6 certification runners, the PRODUCT-23C U1 procedure, the
P43-CAPABILITY-04B Host preflight and the headless executor helper.
