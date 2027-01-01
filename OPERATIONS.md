# Operations Guide

How to run an existing installation. For installation and configuration, see the
[Setup Guide](SETUP.md). Commands run from the checkout unless stated otherwise.
Admin endpoints need `Authorization: Bearer $ADMIN_TOKEN`.

## Startup and Shutdown

### Native Linux

```bash
./start.sh
./stop_all.sh
```

`start.sh` starts the API, one Celery worker, Celery Beat, the dashboard, and
Qdrant if it is installed. It uses a Redis or Qdrant that already responds.
Startup succeeds only when the worker answers and Beat is running. If it fails,
only the processes from that attempt are stopped. Logs are in `logs/`.

If this checkout is already running, an interactive start offers a restart. A
non-interactive start refuses.

With `EXECUTION_ENABLED=false`, only the API and dashboard start, and the
database must already exist. You can read data, sign in, and edit projects and
tasks. Other writes return `503`.

### Process ownership

`start.sh` records the identity of each process in `run/`. `stop_all.sh` stops
only processes that match these records. It leaves alone a Redis or Qdrant that
was already running.

- It sends SIGTERM, waits 30 seconds, and never force-kills. For long-running
  work, use `PROJECT_PROCESS_STOP_TIMEOUT=600 ./stop_all.sh`.
- If an identity cannot be verified, it returns an error and does not signal that
  process. Services that it checked earlier may already be stopped.
- Records of processes that no longer exist are removed automatically.

When ownership is unclear, inspect before you act:

```bash
python3 scripts/maintenance/project_process.py status --root "$PWD" --service worker
ss -ltnp
```

Services are `backend`, `worker`, `beat`, `frontend`, `qdrant` and `redis`. The
default ports are 8080 (API), 3000 (dashboard), 6379 (Redis) and 6333 (Qdrant).
Stop a process from another checkout with that checkout's own `stop_all.sh`.

**Do not** delete identity records or kill by process name or port.

### WSL2 and Docker

```bash
./wsl-start.sh --ollama   # Ollama profile
./wsl-start.sh            # llama.cpp profile
docker compose -f docker-compose.windows.yml ps
docker compose -f docker-compose.windows.yml logs --tail=100
docker compose -f docker-compose.windows.yml down
```

- `down` keeps the database, the mounted directories and the Qdrant volume.
  `down -v` deletes the Qdrant volume.
- **`down` also deletes data that is stored only inside the containers.** This
  includes pending Change Sets if `RUNTIME_ROOT` or `CANDIDATE_CONTENT_DIR` is set
  to a path outside `/app/data`. Containers created before P51-OPT-47 without
  these settings hold such data: copy it out before you recreate them.
- Compose does not stop Ollama or llama.cpp. Stop each in its own window.
- The worker also runs the schedule for recovery and log cleanup. It works on one
  job at a time, so these wait while a Task runs.
- `wsl --shutdown` stops every WSL distribution. Do not use it as the normal
  shutdown.

## Health and Readiness

Check three things separately: the services, the model roles, and the ability to
run generated code.

### Services

```bash
curl -fsS http://127.0.0.1:8080/health
curl -fsS -H "Authorization: Bearer $ADMIN_TOKEN" http://127.0.0.1:8080/api/v1/ops/health
```

`/health` returns `200` or `503`, depending on the database and Redis.
`/api/v1/ops/health` adds Qdrant, Celery and maintenance. Qdrant is optional, so
its absence reports `degraded`, not `unavailable`.

### Model roles

`/api/v1/ops/backends/health` (admin) contains `provider_role_matrix`. It shows
the backend and model for each role, or why a role is refused. Check it after
each model configuration change.

`provider_ready` means that the configuration is valid. It does not contact the
model. A backend that the role cannot use is reported as not ready. To test the
server itself, use the
[endpoint check](SETUP.md#recommended-one-openai-compatible-server).

### Generated-code execution

In `/health`, read `details.capabilities.generated_code_execution.status`:

| Status | Meaning |
|---|---|
| `disabled` | Execution is turned off |
| `unavailable` | No sandbox route; Tasks that need generated code are refused before Planning |
| `configured` | Settings are complete, but the Launcher was not tested |

`status` describes configuration only. When it is `configured`, `evidence` adds:

| Field | Meaning |
|---|---|
| `last_observed_execution` | Newest retained sandbox run (Step, Planning baseline or Completion) among the last five Task runs, or `null`. It is history, not proof that the Launcher is ready now |
| `current_readiness` | Always `not_checked`; `/health` does not contact the Launcher |
| `loaded_code_attestation` | Always `not_available` |

To confirm a `configured` route, run
`scripts/maintenance/p43_sandbox_bridge_host.sh verify` on the
[supported Host layout](SETUP.md#host-requirements). Then run one small Task that
uses `pytest`.

These refusals are intentional and are not retried. Fix the configuration or the
Launcher; there is no local fallback.

| Error | Cause |
|---|---|
| `generated_code_execution_unavailable:<reason>` | The Task needs generated code and the route is missing (`generated_code_containment_unavailable`) or its socket and key settings are unusable (`sandbox_bridge_unconfigured`, `sandbox_bridge_key_unavailable`). Refused before Discovery and Planning |
| `generated_code_containment_unavailable` | No sandbox route is configured |
| `verification_infrastructure_unavailable` | The route is configured but the Launcher did not answer or failed |
| `generated_code_containment_required` | The backend would use its own tools outside the sandbox, as OpenClaw does |

## Runtime Identity and Upgrades

A `git pull` does not change running processes. New source becomes active only
after a restart (native) or a rebuild (Docker).

### 1. Prepare

[Back up](#backup) first. The API applies database migrations at startup, and
there is no downgrade. Use a clean worktree, then record the source version:

```bash
export ORCHESTRATOR_GIT_SHA="$(git rev-parse HEAD)"
export ORCHESTRATOR_REPO_GIT_SHA="$ORCHESTRATOR_GIT_SHA"
export ORCHESTRATOR_BUILD_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
```

### 2. Restart or rebuild

Native Linux:

```bash
./stop_all.sh
venv/bin/pip install -r requirements.txt
(cd frontend && npm ci)
./start.sh
```

WSL2, Ollama profile:

```bash
./wsl-start.sh --ollama --build --force-recreate
```

WSL2, llama.cpp profile:

```bash
./wsl-start.sh --build --force-recreate
```

Recreating containers deletes the same container-only data as `down`.

### 3. Verify

Repeat the checks in [Health and Readiness](#health-and-readiness). Then read
`/api/v1/ops/build-identity` (admin):

- **Native:** `git_sha` should be the exported value. If you did not export it, the
  endpoint shows the checkout's current commit, which does not prove what the
  process loaded.
- **Docker:** `stale_container_check` should be `ok`. `unknown` means that the
  identity values are missing, and `stale` means that you must rebuild.

At each start the Worker also logs which source it loaded, normally with
`status=IDENTITY_INCONCLUSIVE pin_status=PIN_ABSENT`. This is no error: the source
is recorded, but nobody approved it in advance. No Task, review or publication of
a normal installation needs such an approval.

## Replacing the Host Launcher

`scripts/maintenance/p43_sandbox_bridge_activate.sh` replaces an installed Host
Launcher with the one in an approved commit, or puts the original back. It is for
the root container `ai-agent`. It also shows that a non-root container would be
served, with a throwaway container. It sends no model request.

**The application is stopped from `quiesce` until you start it again.** It must
already be checked out at the approved commit, and CI must have passed for it.

If `/root/p50` exists from an earlier replacement, keep it: rename it first, for
example `mv /root/p50 /root/p50-<its commit>`. It holds that operation's backup,
whose `rollback` works only under the name `/root/p50`.

Get the source yourself, as root on the Host. Never run a copy from the
application's own folder, which the application can write:

```bash
umask 022
COMMIT=<full approved commit ID>
install -d -m 0700 /root/p50
git init -q /root/p50/src
git -C /root/p50/src fetch -q --depth 1 https://github.com/henrycode03/orchestrator.git "$COMMIT"
git -C /root/p50/src checkout -q --detach FETCH_HEAD
git -C /root/p50/src rev-parse HEAD      # must print the approved commit ID
git -C /root/p50/src status --porcelain  # must print nothing
less /root/p50/src/scripts/maintenance/p43_sandbox_bridge_activate.sh
```

Then run the stages one at a time, in this order:

```bash
A=/root/p50/src/scripts/maintenance/p43_sandbox_bridge_activate.sh
bash $A prepare "$COMMIT"
bash $A quiesce
bash $A root
bash $A nonroot
bash $A restore
bash $A results
```

| Stage | What it does |
|---|---|
| `prepare` | Checks the commit, CI, the application's checkout and the present Launcher, and saves the original. Installs nothing |
| `quiesce` | Refuses if any work is running, reserved, scheduled or queued. Then stops the API, the scheduler and the worker, in that order. It never purges a queue or ends a Task |
| `root` | Starts a new attempt: installs the new Launcher for the root container and verifies it |
| `nonroot` | Serves a throwaway container as user 10050 and verifies it. The application is refused until `restore` |
| `restore` | Returns to the root container and verifies it |
| `results` | Succeeds only if `root`, `nonroot` and `restore` each passed once, in this order, in the current attempt |

Each verification includes one known-answer pytest run through the real Gateway.
It must be authorized, run in one container of the pinned pytest image, and pass.

If something fails:

| Where | Do this |
|---|---|
| `prepare` | Nothing was installed. Correct the cause and repeat it |
| `quiesce` | Let the work finish and repeat it, or start the application again |
| `root` or `nonroot` | Run `restore`. To try again, begin with `root`. If `restore` fails, use `rollback` |
| Anywhere after `root` started | `rollback` returns to the original. It can be repeated |
| The fix needs another commit | After a passed `rollback`, rename `/root/p50` to keep its record, then begin again with the new commit |

`rollback` uses only the backup, so it also works without the new source:

```bash
bash /root/p50/original/tools/p43_sandbox_bridge_activate.sh rollback
```

It refuses a damaged backup before it changes anything. It keeps the key and the
replay ledger in place, because an older ledger would allow replays.

### TypeScript checks

After a passed `restore`, and before you start the application, pull the image for
TypeScript checks and prove it. The check takes about a minute and needs the
installed packages in `frontend/node_modules`:

```bash
SRC=/root/p50/src
APP=/root/.openclaw/workspace/vault/orchestrator
NODE_IMAGE=$(sed -n 's/^NODE_IMAGE = "\(.*\)"$/\1/p' $SRC/app/services/sandbox_bridge/docker_executor.py)
docker pull "$NODE_IMAGE"
docker exec -i -w $APP ai-agent $APP/venv/bin/python3 -B - types \
  < $SRC/scripts/maintenance/p43_sandbox_bridge_app_check.py
docker ps -aq --filter name=^/p43-sbx-
ls -A /var/lib/p43-sandbox-bridge/staging
```

The check must end with `"verdict": "PASS"`, and the last two commands must print
nothing. If `contained`, `memory_limited`, `stopped_at_the_limit` or `cancelled` is
not `true`, or something is left behind, use `rollback`: Python checks share the same
container options. If only another part failed, remove the image:

```bash
docker rmi "$NODE_IMAGE"
docker image inspect "$NODE_IMAGE"   # must fail: No such image
```

Do not force the removal or remove the image by its ID: this could affect other names
or containers that use it. If the image is still there, use `rollback`. Without the
image the Launcher runs no TypeScript check and never pulls one, and the review says
so. Python checks are not affected.

### Starting the application again

After a passed `restore` or `rollback`, start the application in `ai-agent` with
`./stop_all.sh && ./start.sh`. Then `/health` must show
`generated_code_execution` as `configured`. Delete `/root/p50` only when the result
is accepted: it holds the backup and the record of every attempt.

## Review and Promotion

A completed Task can be held for review as a Change Set. Project files change only
when it is promoted.

- `hold_nontrivial` (default) can promote a change automatically when it raises no
  warnings. Use `hold_all` to review everything.
- A policy saved in Settings overrides `.env`, and a workflow template can require
  a hold.
- **Accepting promotes immediately.** It copies the files into the project but does
  not create a Git commit. Commit between Tasks if you want a separate history.
- **To see later what a Task changed**, open it and choose **Show content changes**.
  The previous content of its files is kept in
  `RUNTIME_ROOT/control/projects/<project>/change-sets/<execution>/originals/`. To go
  back, copy a file from there. First check that no later Task or edit changed it.

Before copying anything, the Orchestrator compares the files that the Change Set
adds, modifies or deletes with the state on which the Task was planned. Changes to
other project files do not cause a conflict. They can still affect the result, so
test the project after promotion.

Acceptance returns `409` in these cases:

| Reason | Action |
|---|---|
| The execution did not complete, or a newer Change Set exists | Review the latest completed attempt |
| `publication_baseline_conflict` | An affected file was changed, removed or created in the project. Inspect it, then reconcile it or rerun the Task |
| `publication_baseline_evidence_missing` | The original state of an affected file was not recorded. Rerun the Task |
| `publication_verification_unresolved` | A test that the change added still fails. Use Request Changes, or reject the change |

Do not copy files by hand to bypass a conflict.

### Requesting changes

Write in the note what to correct, and run the Task again, at once or later from
its page. The new attempt continues from the reviewed change: the model sees the
change, your note and any of its tests that still fail, and answers with the
correction only. The result is planned, checked and reviewed as a new Change Set
against the project.

This also works for a Task that failed or was cancelled, if its latest attempt
kept changes. They cannot be accepted, but they can be corrected and completed.
When a Worker was killed, the changes appear once the recovery sweep has found
the attempt, after about 35 minutes.

If an affected file has changed in the project since then, or the change is too
large to show, the Task is planned anew with your note. For a large change, name
the files to correct.

### Reviewing through the mobile API

`POST /api/v1/mobile/tasks/{id}/review` follows the same rules as the dashboard.
To promote a recorded Change Set, send its `task_execution_id`. A change that
deletes files can only be accepted in the dashboard.

### Deleting files

A Task deletes a file only when its description has a line of its own naming the
exact file:

```text
Delete: notes/legacy_io.py
May delete: notes/old_util.py, notes/unused.py
```

- `Delete:` both allows and requires the deletion. A Plan that leaves the file out
  is repaired, and a result that keeps the file is not completed.
- `May delete:` only allows it.
- List exact paths, relative to the project. Directories, wildcards, absolute
  paths, `..`, `.git` and `.agent` are refused. So is a description that also
  says not to delete a listed file. Prose such as "delete the old module" does
  not allow any deletion.
- The file must exist and must have been read in full during Planning. If it
  changes before execution, the run stops.
- A result that deletes files is always held for review, even with
  `auto_publish_all`. To accept it, confirm the exact list of deleted files.

### Unresolved publication

Before it copies anything, publication writes `.agent/publication-attempt.json`
in the project. It removes the file after it has recorded the outcome. If the
file is still there, a publication was interrupted. The project files may be
partly published. Accept, Reject, Request Changes and new runs in the project
are then refused with `publication_unresolved`, and the Task page shows
**Publication unresolved**.

**Deleting the witness file is not recovery.** Before you remove it, the project
files, the Change Set, its outcome and its records must all agree. Use the
witness (Task, execution, Change Set, added, modified and deleted files), the
Change Set files under the runtime control directory, `git status` and
`git diff` in the project, and the Task page.

Then decide which case applies:

| Case | What you establish | Then |
|---|---|---|
| A. Restore | The project matches its state before the attempt. Revert the listed files with Git, or from your backup. | Delete the witness. The Change Set is still held, so you can accept or reject it again. |
| B. Complete | You want the publication finished. | Restore first, as in A. Then delete the witness and use Accept for the same execution. Accept publishes the Change Set and records the outcome. Do not finish the copy by hand: Accept then refuses with `publication_baseline_conflict`, and nothing records the result. |
| C. Already recorded | The Change Set is `promoted` and the files match it. Only the witness is left. | Delete the witness. |
| D. Uncertain | You cannot establish A or C, including when the files were finished by hand. | Leave the witness in place. The project stays blocked. |

Do not edit database rows by hand. There is no automatic recovery.

## Stop, Retry and Recovery

**Stop.** After a successful Stop, the Session stays stopped and later results are
discarded. A sandbox check that is already running is not killed; it finishes or
reaches its time limit.

**If Stop returns an error,** do not assume that the Session is still running or
that it stopped. The worker's job may already be cancelled although the database
change was rolled back.

1. Read the Session's current status in the dashboard.
2. If it is not stopped, wait a moment and use Stop again. A busy database is a
   common temporary cause.
3. If it fails again, check `logs/backend.log` and `logs/worker.log`.

`POST /api/v1/sessions/{id}/stop?force=true` skips the request that stops the
backend's own session, so that session may continue. Use it only when the logs
show that this request is what fails.

**Automatic retry.** Temporary failures are retried in the same TaskExecution. A
`failed` execution is not final while its Session is `retry_pending` or
`recovering`. Wait, or stop the Session, before you start another attempt.
`backend_capacity_limit` means that the backend is busy, and it is also retried.

**Debug repair** is experimental. If it fails, read the failing check, then clarify
the Task or fix the code yourself.

## Backup

Store backups outside the checkout, with restricted access.

| Data | How to capture it |
|---|---|
| `orchestrator.db` | SQLite Online Backup API, or a cold copy |
| `RUNTIME_ROOT/control/` | Copy. It holds the files of pending Change Sets, and event journals |
| `candidate-content/` (`CANDIDATE_CONTENT_DIR`) | Copy |
| `checkpoints/` (`CHECKPOINT_DIR`) | Copy, if you need to resume paused sessions |
| Project workspaces | Copy, or use each project's own version control |
| Qdrant | Snapshots, or ingest the knowledge files again |
| `knowledge/` | Copy any files that are not in version control |
| `.env` | Encrypted copy. It contains secrets |

`RUNTIME_ROOT` is `runtime/` in the checkout by default; a value saved in the
dashboard's Settings wins. `RUNTIME_ROOT/tasks/` holds working copies and is not
needed for Change Sets that wait for review.

Do not include the Planner Relay browser profile in routine backups. It contains a
logged-in session, so treat it as a credential.

### Consistency

**The database alone is not a complete backup.** It refers to Change Set and
candidate files on disk. If the database and these files come from different
times, a pending Change Set may not be usable. SQLite and Qdrant do not share a
snapshot either.

For one consistent point, let active work finish, stop the installation, and copy
everything in the table. In WSL2, copy container-only data before `down` deletes
it.

- **Cold copy:** include `orchestrator.db-wal` and `orchestrator.db-shm` if they
  exist. Never delete them.
- **Running database:** use the Online Backup API, not a file copy.
- **Check each copy:** `PRAGMA integrity_check` must return `ok`, and
  `PRAGMA foreign_key_check` must return nothing.

### Database backup helper

`dogfood_backup.py` makes an online copy of the database. It also archives event
journals from the old location in each project (`.agent/events/`). **It does not
back up** `RUNTIME_ROOT/control/`, candidate content, checkpoints, project files,
Qdrant, `knowledge/` or `.env`. With its output alone, a pending Change Set is
still listed after a restore but cannot be accepted. Copy the rest of the table
too.

```bash
PYTHONPATH=. venv/bin/python scripts/maintenance/dogfood_backup.py \
  --db /path/to/orchestrator.db --backup-root /path/to/backup-root
```

Always set `--backup-root`. Nothing is deleted unless you ask for it.

`dogfood_restore.py` restores such a run into a scratch
`--target-dir` to test it. Never point it at a live installation.

### Qdrant Snapshots

The local and WSL deployments are single-node Qdrant instances. List the
collections, create one snapshot per collection, then download each snapshot
using the name returned by Qdrant:

```bash
curl -fsS http://127.0.0.1:6333/collections | python3 -m json.tool
BACKUP_DIR=/path/to/backup
mkdir -p "$BACKUP_DIR"
COLLECTION='<collection-name>'
curl -fsS -X POST \
  "http://127.0.0.1:6333/collections/$COLLECTION/snapshots" \
  | python3 -m json.tool
SNAPSHOT='<snapshot-name-returned-above>'
curl -fsS \
  "http://127.0.0.1:6333/collections/$COLLECTION/snapshots/$SNAPSHOT" \
  -o "$BACKUP_DIR/$SNAPSHOT"
sha256sum "$BACKUP_DIR/$SNAPSHOT"
```

Repeat for every collection. Add the configured Qdrant authentication header
if the deployment enables API authentication. Collection snapshots omit
aliases. Test restoration in a separate Qdrant instance before relying on a
snapshot; Qdrant documents restore compatibility for the same minor version
or the next minor version in its [snapshot guide](https://qdrant.tech/documentation/operations/snapshots/).

## Restore

**No complete restore procedure has been verified.** An automated test restores
the database, `RUNTIME_ROOT/control/` and the project to their original paths and
then accepts a pending Change Set. Restoring to other paths, Qdrant, or a whole
installation is not verified. Practice a restore on a separate installation
before you depend on it, and keep a copy of the current state.

1. Stop the installation. Never restore into a running database or Qdrant.
2. Restore the database, `RUNTIME_ROOT/control/`, candidate content, checkpoints
   and project workspaces from the same point in time, to the same paths. Keep a cold database copy together with
   its `-wal` and `-shm` files.
3. Restore `.env` and `knowledge/`. Restore Qdrant snapshots, or ingest the
   knowledge files again.
4. Run the two `PRAGMA` checks, then start the installation.
5. Repeat the checks in [Health and Readiness](#health-and-readiness). Open some
   projects, and inspect each pending Change Set before you accept it.

## Runtime Troubleshooting

| Symptom | Action |
|---|---|
| `SECRET_KEY is unset` | Set it in `.env` |
| `unable to parse string as an integer` at startup | Remove blank `*_CONTEXT_TOKENS=` lines from `.env` |
| `Python dependencies are not installed` or `Frontend dependencies are not installed` | [Install the dependencies](SETUP.md#1-clone-and-install-dependencies) |
| `no verified effective context capacity` | Set the role's `*_CONTEXT_TOKENS` to the server's real size, at least 16000 |
| Tasks do not start | Check Redis and `logs/worker.log` |
| Dashboard cannot reach the API | Check `VITE_API_URL` and `logs/backend.log`. A built dashboard keeps the value it was built with |
| Repair fails with `repair endpoint is not configured` | Set `PLANNING_REPAIR_BASE_URL` and `PLANNING_REPAIR_MODEL`. Before P51-OPT-48 they defaulted to `http://ai-gateway:8000/v1` and `qwen-local` |
| OpenClaw requests fail | Check `OPENCLAW_GATEWAY_URL`; the default port is 8000 |
| Mobile status is empty | Set `MOBILE_GATEWAY_API_KEY` |
| Files appear inside the Orchestrator checkout | Use `resolved_workspace_path` in scripts, not `workspace_path` |
| A port is already in use | See [Process ownership](#process-ownership) |

### SQLite locking

SQLite allows one writer at a time. Writers wait up to 30 seconds. If requests are
slow or report `database is locked`:

1. Check `details.database_pool` in `/health`. It covers only the API process.
2. Check the API, worker and Beat logs.
3. Lower `CELERY_WORKER_CONCURRENCY` (default 4 on native Linux). Do not raise it.
4. If needed, let active work finish and restart.

Never delete the `-wal` or `-shm` files to clear a lock.

## Evidence and Diagnostics

These admin endpoints are read-only:

| Endpoint under `/api/v1/ops` | Content |
|---|---|
| `/audit-events` | Structured log events. Filters: `event_type`, `session_id`, `task_id`, `project_id`, `level`, `since`, `until`, `limit`, `offset`, `order` |
| `/queue-latency?days=7` | Time that Tasks waited in the queue |
| `/runtime-queues` | Current queue state |
| `/metrics/summary` | Outcome summary |

```bash
curl -fsS -H "Authorization: Bearer $ADMIN_TOKEN" \
  "http://127.0.0.1:8080/api/v1/ops/audit-events?session_id=<id>&limit=50"
```

Event journals contain detailed validation and recovery decisions. They are
diagnostic; the database is authoritative. Read them directly, and copy any that
you need before you clean up:

```text
<RUNTIME_ROOT>/control/projects/<project_id>/events/session_<id>_task_<id>.jsonl
```

To collect the database records of one execution:

```bash
PYTHONPATH=. venv/bin/python scripts/session_and_replay/capture_task_evidence_bundle.py \
  --db orchestrator.db --session-id <id> --task-id <id> --task-execution-id <id> \
  --output-dir /path/to/output
```

This script, like the other journal scripts in `scripts/session_and_replay/`, looks
for journals only in the old `.agent/events/` location. It can report a missing
journal for current Tasks.

Review evidence before you share it. It can contain source code and prompts.

## Planner Relay

The Planner Relay is optional and separate from the Orchestrator runtime. It
copies `HANDOFF_DRAFT.md` into a ChatGPT conversation in a persistent browser and
saves the answer as `NEXT_PROMPT.md`. Both files are in `docs/roadmap/workflow/`,
unless you set `WORKFLOW_DIR`.

### Security

**Ports 6080 (noVNC) and 9222 (browser control) have no password. Anyone who can
reach them controls your logged-in ChatGPT session.** They listen on `127.0.0.1`
by default. Keep `NOVNC_BIND_HOST` and `CDP_BIND_HOST` that way, and use an SSH
tunnel for remote access:

```bash
ssh -L 6080:localhost:6080 -L 9222:localhost:9222 user@host
```

### Run

Create the relay's own Python environment once:

```bash
python3 -m venv .relay-venv
.relay-venv/bin/pip install playwright pyyaml
```

```bash
docker compose -f docker-compose.browser-session.yml up -d
export RELAY_EXPECTED_CONVERSATION_URL='https://chatgpt.com/c/<conversation-id>'
scripts/relay/check_relay.sh
scripts/relay/run_planner_relay.sh
```

1. Open `http://localhost:6080` and log in to ChatGPT yourself, once. Do not
   automate the login.
2. Open the conversation that you want to use.
3. Export its URL as shown. The relay then refuses to send to any other
   conversation, and it never switches tabs. **The scripts do not read this value
   from `.env`.** Without the export, there is no conversation check.
4. Run the preflight check. It sends nothing.
5. Run the relay and review the prompt. It sends only after you confirm
   `Send? [y/N]`.

### Recover

| Situation | Action |
|---|---|
| The relay was interrupted | Run `run_planner_relay.sh --resume`. It never sends without confirmation; after a send, it only continues to wait for the answer |
| `relay/relay.lock` exists | Run the relay again; it removes a stale lock. Delete the file only if its recorded PID is not an active relay |
| The browser profile is locked after a crash | Stop the container, then remove `SingletonLock`, `SingletonSocket` and `SingletonCookie` from its profile volume |
| A failure needs investigation | Read `failure_reason` in `relay/metrics.jsonl` and `relay/relay.log`, or run with `--verbose` |
| You need a bug report | `run_planner_relay.sh --bundle` writes a local archive to `relay/replay/`. It contains your prompt and the answer |

If relay files are no longer writable, another user probably created them. Give
them back to the group that runs the relay. You may need administrator rights for
this step, but do not run the relay itself as root or make the files
world-writable.

```bash
RELAY_GROUP='<group-that-runs-the-relay>'
chgrp -R "$RELAY_GROUP" relay/
chmod 2775 relay/
find relay -maxdepth 1 -type f -exec chmod 664 {} +
```

## Maintenance Notes

- Never commit runtime data: `.env`, databases, `data/`, `runtime/`,
  `candidate-content/`, `qdrant/`, `logs/`, `checkpoints/`, `run/` or `relay/`. Not
  every path is ignored by Git, so check `git status` before you add files.
- `scripts/maintenance/dogfood_deploy.sh` works only for one maintainer checkout.
  It is not a general deployment tool.
- `./start.sh dev` is retired.
- The protected Worker deployment is suspended. Do not use it as an operating
  procedure.
