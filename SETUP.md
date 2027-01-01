# Orchestrator Setup Guide

This guide covers installation and configuration. To run an existing
installation, see the [Operations Guide](OPERATIONS.md).

| Path | Use it for | Status |
|---|---|---|
| [Linux](#linux) | Native processes; recommended for coding Tasks | Live-verified on one arm64 deployment |
| [Windows WSL2](#windows-wsl2) | Docker Desktop backend with Ollama or llama.cpp on Windows; cannot run Tasks that change files | Not re-verified for this version |

macOS is not supported directly: `start.sh` needs Linux tools and `/proc`.

The Orchestrator itself needs no GPU and up to 1.5 GB of memory. The model server
can run on another computer or be a hosted one. It must offer at least 16,000
tokens of context for coding Tasks.

Both paths install the API, worker, planning, read-only Tasks and review. Every
Task that may change files also needs a sandbox, which is a separate
[Host setup](#contained-execution-optional) on a Linux Host with systemd and
its own Docker Engine. Docker Desktop, which the WSL2 path uses, does not fit. It needs
root once, for its installation. The Orchestrator itself runs as an ordinary account.

## Linux

### Prerequisites

- Python 3.12
- Node.js 20.19+ (20.x), 22.12+ (22.x) or 24+, unless you use a
  [built dashboard](#run-the-dashboard-without-nodejs)
- Redis, Git and ripgrep (`sudo apt install redis-server git ripgrep`)
- A model server: an OpenAI-compatible server (recommended), Ollama, or OpenClaw for planning only
- Optional: Qdrant, for [knowledge retrieval](#knowledge-layer-optional)

### 1. Clone and install dependencies

```bash
git clone https://github.com/henrycode03/orchestrator.git
cd orchestrator
python3 -m venv venv
venv/bin/pip install -r requirements.txt
(cd frontend && npm ci)
```

`start.sh` does not install dependencies and refuses to start without them.

#### Run the dashboard without Node.js

Node.js is needed to build the dashboard, not to run it. Build it once, on this
machine or another one with the same source version:

```bash
(cd frontend && npm ci && VITE_API_URL= npm run build)
```

Copy the result to `frontend/dist`. If the frontend packages are not installed,
`start.sh` lets the API serve it, and the dashboard opens on the API port,
`http://localhost:8080`. To use a built dashboard although the packages are
installed, set `DASHBOARD_DIST_DIR` to its full path. Build it again after each upgrade.

### 2. Create `.env`

```bash
cp .env.example .env
python3 -c "import secrets; print(secrets.token_hex(32))"
```

The last command prints a value for `SECRET_KEY`. Open `.env` and fill in:

1. **Required:** `SECRET_KEY`, `ADMIN_EMAILS` and `WORKSPACE_ROOT`.
2. **Your model server:** `PLANNING_DIRECT_BASE_URL`, `AGENT_MODEL` and
   `EXECUTION_CONTEXT_TOKENS`. See [one server](#recommended-one-openai-compatible-server).

The rest is optional. Settings that are not in the file use their defaults; all
of them are listed in `config/env.reference.example`.

- Edit an existing line instead of adding a second one.
- Write values without quotes or trailing comments. `start.sh` reads them literally.
- For almost all settings, `start.sh` uses `.env` even if the variable is exported in your shell.

### 3. Check Redis

`start.sh` uses the Redis at `CELERY_BROKER_URL` if it responds. Otherwise it
starts one on port `6379`. Do not share the same Redis databases and queue with
another Orchestrator installation.

Do not put credentials in the Redis URLs. Use `CELERY_BROKER_PASSWORD`, which is
required for a Redis that is not on loopback.

### 4. Start and verify

```bash
./start.sh
curl -fsS http://127.0.0.1:8080/health
```

| Service | URL |
|---|---|
| Dashboard | http://localhost:3000 |
| API documentation | http://localhost:8080/docs |

Open the dashboard and register with the address from `ADMIN_EMAILS`. Then check
**Settings > Used by your Tasks**. It names the model for each kind of work, or the
setting that is missing. For more detail, see
[Health and Readiness](OPERATIONS.md#health-and-readiness).

To stop, run `./stop_all.sh`.

Before you switch to an older version, let all Tasks finish or stop their Sessions,
queued ones too. Then run `./stop_all.sh`.

### Workspace paths

| Setting | Purpose |
|---|---|
| `WORKSPACE_ROOT` | Your projects. The path must be visible to the API and worker. |
| `RUNTIME_ROOT` | Runtime workspaces, pending Change Sets and event journals. Default: `runtime/` in the checkout. |

The two directories must not overlap, and the database must be outside both. A
workspace root saved in the dashboard's Settings must also be a path that the
API and worker can see.

In API responses, `workspace_path` is relative to the workspace root. Scripts
should use `resolved_workspace_path`.

## Model Configuration

### Backends

| Backend | Planning | Execution | Planning repair | Debug repair |
|---|---|---|---|---|
| `openai_chat_completions` | Yes | Yes | Yes | Yes |
| `direct_ollama` | Yes | Yes | Yes | No |
| `openai_responses_api` | Yes | No | No | No |
| `local_openclaw` | Yes | Refused | Refused | Refused |

The Chat Completions and Responses APIs are different. A server that offers
`/chat/completions` may not offer `/responses`, which `openai_responses_api`
needs.

### Role routing

| Role | Backend, in order | Model |
|---|---|---|
| Planning | `PLANNING_BACKEND`, `AGENT_BACKEND` | `PLANNER_MODEL`, `AGENT_MODEL` |
| Execution | `EXECUTION_BACKEND`, `AGENT_BACKEND` | `EXECUTION_MODEL` (required) |
| Planning repair | `REPAIR_BACKEND`, `AGENT_BACKEND` | `PLANNING_REPAIR_MODEL` |
| Debug repair | `DEBUG_REPAIR_BACKEND`, `REPAIR_BACKEND`, `AGENT_BACKEND` | `DEBUG_REPAIR_MODEL`, `PLANNING_REPAIR_MODEL` |

Values can come from three places:

- **Application defaults** apply when a setting is missing. `AGENT_BACKEND`
  defaults to `local_openclaw`, and `REPAIR_BACKEND` to `openai_chat_completions`.
- **`.env.example`** uses one server for every role
  (`LOW_RESOURCE_SINGLE_MODEL=True`). The table above then does not apply. Without
  that setting, a blank `REPAIR_BACKEND=` turns the repair default off.
- **The dashboard's Settings** can override `AGENT_BACKEND`, `AGENT_MODEL`,
  `PLANNER_MODEL` and the review policy. If a change in `.env` has no effect,
  check Settings.

`AGENT_BACKEND` must be ready at startup only while a role falls back to it. With
`PLANNING_BACKEND`, `EXECUTION_BACKEND` and `REPAIR_BACKEND` set, the default
`local_openclaw` does not require an OpenClaw installation.

### Connect a project

In **Projects**, create a project. To work on code that you already have, enter the
name of its folder in `WORKSPACE_ROOT` under **Existing folder**. If you leave it
empty, or the folder does not exist, a new folder is created. A repository link is
kept for reference only; it does not copy files.

Each Task starts from the files that are in the project folder now, including
changes that are not committed.

### Plan or Iterative workflow

Each Task uses one of two workflows. Choose it when you create or edit the Task.

- **Plan** (default): the model writes a plan and carries out its steps.
- **Iterative**: the model reads, edits and tests in turns, without a plan. Every
  result waits for your review.

The iterative workflow needs [Contained Execution](#contained-execution-optional),
the `openai_chat_completions` backend for execution with a server and model that
support tool calls, and enforced request limits, for example:

```ini
WORKFLOW_BUDGET_ENFORCEMENT_ENABLED=true
WORKFLOW_BUDGET_POLICY_ID=normal
WORKFLOW_BUDGET_POLICY_VERSION=1
WORKFLOW_BUDGET_MAX_REQUESTS=6
WORKFLOW_BUDGET_MAX_DURATION_SECONDS=600
```

These five values limit each attempt of the Plan workflow. An iterative attempt has
its own limits, `ITERATIVE_EXECUTOR_*` in `config/env.reference.example`. One of its
requests is at most 64 KiB, about 22,000 tokens, so 32,000 tokens of context are
enough. With less, down to 16,000, the model sees less of its earlier work.

For Ollama, use its `/v1` address. Some of OpenAI's newest models accept tool calls
only through the Responses API, so they cannot run this workflow; choose Plan for them.
If the limits or the backend do not fit, the Task is refused with the reason. It
never changes to the other workflow by itself.

### Recommended: one OpenAI-compatible server

One server and one model do all work. This is what `.env.example` contains:

```ini
AGENT_BACKEND=openai_chat_completions
LOW_RESOURCE_SINGLE_MODEL=True
PLANNING_DIRECT_BASE_URL=http://127.0.0.1:8001/v1
AGENT_MODEL=<model-name>
EXECUTION_CONTEXT_TOKENS=32768
PLANNING_DIRECT_API_KEY=
```

Despite the name, this is for any server, also a large or hosted one. Settings for
single roles, such as `PLANNING_REPAIR_BASE_URL`, are then ignored.
`PLANNER_MODEL` and `EXECUTION_MODEL` must be absent or name the same model.

### Several servers or models

Set `LOW_RESOURCE_SINGLE_MODEL=False` and configure each role:

```ini
AGENT_BACKEND=openai_chat_completions
AGENT_MODEL=<model-name>

# Planning
PLANNING_DIRECT_BASE_URL=http://127.0.0.1:8001/v1

# Execution
OPENAI_CHAT_COMPLETIONS_BASE_URL=http://127.0.0.1:8001/v1
EXECUTION_MODEL=<model-name>
EXECUTION_CONTEXT_TOKENS=32768

# All repair roles
REPAIR_BACKEND=openai_chat_completions
PLANNING_REPAIR_BASE_URL=http://127.0.0.1:8001/v1
PLANNING_REPAIR_MODEL=<model-name>
PLANNING_REPAIR_CONTEXT_TOKENS=32768
```

### Notes for every server

**Addresses.** Use URLs that the API and worker can reach. `127.0.0.1` is correct
only if the model server runs in the same environment. Inside a container it
means the container itself, so use a Host address such as
`host.docker.internal`, if your container setup provides it. Give the base URL
only, without `/chat/completions`.

**Context.** Execution and repair need at least 16,000 tokens. The
`*_CONTEXT_TOKENS` settings declare what the server already provides; they do not
change the server.

**Speed.** A reasoning model can think for a minute before each answer. If your
server accepts it, set `OPENAI_CHAT_COMPLETIONS_REASONING_EFFORT=low`.

**Test.** This sends one small request to the model. Run it in the same
environment as the worker:

```bash
venv/bin/python scripts/maintenance/check_openai_compatible_endpoint.py \
  --base-url http://127.0.0.1:8001/v1 --model <model-name>
```

If the server needs a key, add `--api-key <key>`. The script does not read `.env`.
It sends an exported `OPENAI_API_KEY` only to `api.openai.com`. Add
`--check-responses` to test the Responses API too.

### API keys

A server without authentication needs no key. One server for every role uses
`PLANNING_DIRECT_API_KEY`. Otherwise, `openai_chat_completions` uses the first key
that is set:

| Role | Keys, in order |
|---|---|
| Planning | `PLANNING_DIRECT_API_KEY` |
| Execution | `OPENAI_CHAT_COMPLETIONS_API_KEY` |
| Planning repair | `PLANNING_REPAIR_API_KEY`, `OPENAI_CHAT_COMPLETIONS_API_KEY` |
| Debug repair | `DEBUG_REPAIR_API_KEY`, `PLANNING_REPAIR_API_KEY`, `OPENAI_CHAT_COMPLETIONS_API_KEY` |

For execution and repair, `OPENAI_API_KEY` is the last choice, and only when the
host is exactly `api.openai.com`.

`openai_responses_api` always needs `OPENAI_API_KEY` and sends it to
`OPENAI_BASE_URL`. Use a dummy value with a local server.

### Other configurations

**OpenClaw for planning.** Choose the model in the OpenClaw dashboard, and route
execution and repair to another backend as above.

```ini
PLANNING_BACKEND=local_openclaw
OPENCLAW_GATEWAY_URL=http://127.0.0.1:8000
PLANNING_REPAIR_ENABLED=false
```

**Ollama.** Use `AGENT_BACKEND=direct_ollama`, `OLLAMA_BASE_URL` and
`OLLAMA_AGENT_MODEL`. For execution and repair, also set `EXECUTION_MODEL`, the
`PLANNING_REPAIR_*` values with Ollama's `/v1` URL, and the context sizes. Use
`REPAIR_BACKEND=openai_chat_completions` so that debug repair works. Set the
context size in Ollama itself and confirm it with `ollama ps`; do not rely on
`OLLAMA_NUM_CTX` alone.

**OpenAI Responses API for planning.**

```ini
PLANNING_BACKEND=openai_responses_api
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_API_KEY=<your-key>
PLANNER_MODEL=<model-name>
```

**Separate debug-repair server.** Set `DEBUG_REPAIR_BASE_URL`,
`DEBUG_REPAIR_MODEL`, `DEBUG_REPAIR_CONTEXT_TOKENS` and, if needed,
`DEBUG_REPAIR_API_KEY`.

**Direct planning request.** When planning uses `local_openclaw` or
`direct_ollama`, `PLANNING_REPAIR_ENABLED=true` (the default) first sends
suitable prompts straight to `PLANNING_REPAIR_BASE_URL`. It is skipped while that
URL or `PLANNING_REPAIR_MODEL` is not set. Despite its name, this setting does not turn off planning repair.

## Windows WSL2

The API, dashboard, worker, Redis and Qdrant run in Docker. The model server runs
on Windows for GPU access.

| Profile | Choose it for | Start command |
|---|---|---|
| **Ollama** | NVIDIA GPUs, and the simplest setup | `./wsl-start.sh --ollama` |
| **llama.cpp** | GGUF models with Vulkan, for example on AMD GPUs | `./wsl-start.sh` |

Limitations of both profiles:

- **Planning first.** The settings below cover planning. Execution and repair need
  a model server with at least 16,000 tokens of context and the role settings from
  [Model Configuration](#model-configuration).
- **No contained execution.** Tasks that need generated code or tests are refused
  before Planning, with no model request. Inspection-only (`review_only`) Tasks run.
  The sandbox needs a Docker Engine that runs as a systemd service in the same Linux
  system. Docker Desktop runs it in a separate one.

### 1. Prepare Windows and WSL2

- Install [Docker Desktop](https://docs.docker.com/desktop/install/windows-install/)
  and turn on WSL integration for your Ubuntu distribution.

Clone inside the WSL2 filesystem, not under `/mnt/c`. Windows paths cause
permission, file-watching and Git problems.

```bash
git clone https://github.com/henrycode03/orchestrator.git ~/orchestrator
cd ~/orchestrator
git config core.autocrlf false
git config core.filemode false
```

### 2. Start the model server

The containers must be able to reach the model server, so it listens on
`0.0.0.0`. **Use Windows Firewall to limit its port to the local and WSL networks.
Never expose it to an untrusted network.**

#### Ollama

Install [Ollama for Windows](https://ollama.com/download/windows) and a current
NVIDIA driver. Run this in PowerShell as Administrator, then restart Ollama:

```powershell
[System.Environment]::SetEnvironmentVariable("OLLAMA_HOST", "0.0.0.0", "Machine")
```

```powershell
ollama pull qwen3:8b-q4_K_M
ollama pull nomic-embed-text
curl http://localhost:11434/api/tags
```

| VRAM | Model | `OLLAMA_NUM_CTX` |
|---|---|---|
| 6 GB | `qwen3:8b-q4_K_M` | 4096 |
| 8 GB | `qwen3:8b-q4_K_M` | 4096 or 8192 |
| 12 GB+ | `qwen3:14b-q4_K_M` | 8192 |

#### llama.cpp

Download the `llama-<version>-bin-win-vulkan-x64.zip` build from the
[llama.cpp releases](https://github.com/ggml-org/llama.cpp/releases) and extract
it. Download a GGUF model that fits your GPU:

| VRAM | Model | Context |
|---|---|---|
| 8 GB | Qwen2.5-Coder 7B Q5_K_M | 4096 |
| 12–16 GB | Qwen2.5-Coder 14B Q5_K_M | 6144 |

Check that your GPU is listed, then start the server:

```powershell
D:\llama.cpp\<version-folder>\llama-server.exe --list-devices
D:\llama.cpp\<version-folder>\llama-server.exe `
  -m "D:\models\<model>.gguf" --host 0.0.0.0 --port 8001 -ngl 99 -c 4096 --jinja
```

In another window, run `curl http://localhost:8001/v1/models`. The planning
settings below also need the Responses API, so test it from WSL2. Use the gateway
address from `ip route | grep default`:

```bash
python3 scripts/maintenance/check_openai_compatible_endpoint.py \
  --base-url http://<windows-host-ip>:8001/v1 --model local --api-key dummy \
  --check-responses
```

For knowledge retrieval, also install Ollama as above and pull only
`nomic-embed-text`. Without it, knowledge retrieval is degraded.

### 3. Create `.env`

Create the file and the secret as in [Linux step 2](#2-create-env). Then set
these values for **both** profiles:

```ini
SECRET_KEY=<generated-value>
ADMIN_EMAILS=you@example.com
MOBILE_GATEWAY_API_KEY=<another-random-value>
WORKSPACE_ROOT=/home/yourname/projects
OLLAMA_BASE_URL=http://host.docker.internal:11434
EMBEDDING_PROVIDER=ollama
```

The Compose file keeps runtime data and pending Change Sets in `data/`, which
both containers share. Leave `RUNTIME_ROOT` and `CANDIDATE_CONTENT_DIR` unset, or
use paths under `/app/data`. This has not been live-tested.

Add the values for **Ollama**:

```ini
RUNTIME_PROFILE=compact_local
AGENT_BACKEND=direct_ollama
AGENT_MODEL=qwen3:8b-q4_K_M
OLLAMA_AGENT_MODEL=qwen3:8b-q4_K_M
OLLAMA_NUM_CTX=4096
REPAIR_BACKEND=openai_chat_completions
PLANNING_REPAIR_BASE_URL=http://host.docker.internal:11434/v1
PLANNING_REPAIR_MODEL=qwen3:8b-q4_K_M
```

Or the values for **llama.cpp**:

```ini
RUNTIME_PROFILE=low_resource
AGENT_BACKEND=openai_responses_api
AGENT_MODEL=local
OPENAI_API_KEY=dummy
OPENAI_BASE_URL=http://host.docker.internal:8001/v1
REPAIR_BACKEND=openai_chat_completions
PLANNING_REPAIR_BASE_URL=http://host.docker.internal:8001/v1
PLANNING_REPAIR_MODEL=local
```

`./wsl-start.sh --check` warns about values that differ from these. For a 6144
context, use `RUNTIME_PROFILE=medium`.

### 4. Start

**Ollama:**

```bash
./wsl-start.sh --ollama --check
./wsl-start.sh --ollama --build
```

**llama.cpp.** The script starts `llama-server.exe` if it is not running, so it
needs your paths:

```bash
export LLAMA_CTX=4096
export LLAMA_MODEL_PATH='D:\models\<model>.gguf'
export LLAMA_EXE='D:\llama.cpp\<version-folder>\llama-server.exe'
export LLAMA_EXE_WIN='/mnt/d/llama.cpp/<version-folder>/llama-server.exe'
./wsl-start.sh --check
./wsl-start.sh --build
```

`--build` is needed the first time and after each upgrade. It takes several minutes.
Then verify:

```bash
docker compose -f docker-compose.windows.yml ps
curl -fsS http://localhost:8080/health
```

`generated_code_execution` is `unavailable` here, as expected, so coding Tasks are
refused before Planning.

### 5. Open the dashboard and register

Open `http://localhost:8080` and register with the address from `ADMIN_EMAILS`.

To stop the installation, see [WSL2 and Docker](OPERATIONS.md#wsl2-and-docker).

### Windows troubleshooting

| Symptom | Fix |
|---|---|
| Containers cannot reach the model server | Check that it listens on `0.0.0.0`, the firewall rule, and Docker Desktop's WSL integration |
| Ollama uses the CPU | Update the NVIDIA driver, restart Ollama, then check `ollama ps` |
| `--list-devices` shows no GPU | Update the GPU driver; the Vulkan runtime is missing or does not match |
| Out of memory or unstable generation | Use a smaller model or context, and close GPU overlays |
| Malformed JSON from llama.cpp | Start the server with `--jinja` |
| `WORKSPACE_ROOT` error from Compose | Set it in `.env` to an absolute WSL2 path |
| Permission or Git errors | Move the checkout and projects from `/mnt/...` to the WSL2 filesystem |

## Contained Execution (Optional)

Every Task that may change files needs this. Planning, read-only Tasks and review
work without it.

Generated code and tests run in a disposable Docker container. A small service on
the Linux Host, the Host Launcher, starts it. The worker reaches the Launcher
through the Sandbox Gateway, with a Unix socket and a shared key.

The container has no network, runs as a non-root user with a read-only
filesystem, and receives only a copy of the Task workspace. If any part is
missing or refuses a request, the step fails. Nothing runs locally instead.

Without a configured route, the worker refuses every Task that needs generated
code (any profile except `review_only`) before Discovery and Planning, so no
model request is spent. A configured route is admitted without contacting the
Launcher. If the Launcher is down, the first check fails as an infrastructure
refusal, which is not retried or repaired.

**Packages and pytest plugins.** Nothing is installed in the container. Create a
`.venv` in the project folder, preferably with Python 3.12, and install the
project's test requirements there. The worker sends the packages the project
imports. It loads a pytest plugin when the project's configuration or requirement
files name it, a file imports it, or a test uses its marker. Plugins that only
report on, reorder or spread a run, such as `pytest-cov` and `pytest-xdist`, are
not loaded. The project and its packages share one limit of 4 MiB and 1,024 files,
with 1 MiB per file. Packages without compiled code are sent compressed. Packages
with a compiled file over 1 MiB, such as `pydantic` and `cryptography`, do not
work yet.

**TypeScript.** When a Task changes TypeScript, or JavaScript below a
`tsconfig.json`, the sandbox also runs the project's own compiler, like
`tsc --noEmit`, on the change and on the original. It needs:

- `typescript` 5 or 6 and the project's packages, installed with your package
  manager in the project folder before the Task starts
- the image for these checks on the Host ([Host requirements](#host-requirements))

The review shows new, older and resolved errors, or why there is no result. A change
with new type errors cannot be accepted; use **Request Changes**. TypeScript changes
always wait for your review, because correct types do not show correct behavior.
The compiler is your project's own package: a manipulated one could hide errors, but
it runs only in the sandbox.
JavaScript tests and builds do not run.

**Tests a Task must pass.** Examples in the Task text guide the model, but nothing
runs them. To let a test of your own decide, put it into the project before the
Task starts and end the Task description with this section:

```text
Independent acceptance contract (required):
- `python -m pytest tests/test_my_feature.py`
```

Keep the heading as it is and name a test file in the command. The model sees the
test but cannot change it. If the test fails, the model may correct its change within
the usual limits. If it still fails, or the file is missing, the Task fails. A test
that you only mention elsewhere in the text is not required this way.

**What it protects.** The sandbox contains generated code only. The API, worker,
database, Redis, model server and Host remain trusted. Anyone who controls the
worker can use its key. The Launcher has Docker access, which is equivalent to
root on the Host.

### Host requirements

The included script, `scripts/maintenance/p43_sandbox_bridge_host.sh`, installs
the Launcher for the normal product with `preflight`, `install --operator-approved`
and `verify`. It requires:

- Linux with systemd 247 or later and Docker, with root access on the Host
- an application without Docker access, under one of the
  [identities](#application-identity) below
- a root-owned copy of the source that the application cannot write
- the base image pinned as `IMAGE` in `app/services/sandbox_bridge/docker_executor.py`.
  The pin covers several architectures; pull it by its full name and digest
- a pytest image built from it on this Host
- only for TypeScript checks: the image pinned as `NODE_IMAGE` in the same file

A local build has its own identity, so each Host pins its own pytest image. As
root, in the root-owned copy, build it and give its ID to the installer:

```bash
export P43_SANDBOX_PYTEST_IMAGE="$(docker build -q scripts/sandbox/pytest-image)"
scripts/maintenance/p43_sandbox_bridge_host.sh preflight
scripts/maintenance/p43_sandbox_bridge_host.sh install --operator-approved
```

`preflight` refuses an image that is missing, has another architecture than the
Host, or is not built on the pinned base. The installer stores the ID in a
root-owned systemd setting and keeps it on later installs, until you give another
one. The Launcher never pulls an image and refuses an ID that is not exact.

### Installation for an application on the same Host

These are all steps for an Orchestrator that runs directly on the Host under an
ordinary account. That account must not be in the `docker` group. Work as root and
use the application's version:

```bash
git clone <repository-url> /opt/orchestrator-source
cd /opt/orchestrator-source
git checkout <commit of the application>
docker pull "$(sed -n 's/^IMAGE = "\(.*\)"$/\1/p' app/services/sandbox_bridge/docker_executor.py)"
docker pull "$(sed -n 's/^NODE_IMAGE = "\(.*\)"$/\1/p' app/services/sandbox_bridge/docker_executor.py)" # only for TypeScript
export P43_SANDBOX_CLIENT=<account>
export P43_SANDBOX_PYTEST_IMAGE="$(docker build -q scripts/sandbox/pytest-image)"
scripts/maintenance/p43_sandbox_bridge_host.sh preflight
```

Continue only after `PREFLIGHT=READY`:

```bash
scripts/maintenance/p43_sandbox_bridge_host.sh install --operator-approved
scripts/maintenance/p43_sandbox_bridge_host.sh verify
```

`verify` must end with `C1_VERIFY=PASS`. Then add the [settings](#settings) with
the Host paths to the application's `.env`, and restart it as the ordinary account.

### Application identity

The Launcher serves exactly one user ID, checked by the Host kernel on every
connection. The application does not need root. Name its identity when you run
`preflight` and `install`; later installs keep it:

| `P43_SANDBOX_CLIENT` | Application |
|---|---|
| not set, or `0:0` | Runs as root in the container `AI_AGENT` (default `ai-agent`) |
| `UID:GID`, for example `10050:10050` | Runs as this user in the container `AI_AGENT` |
| Account name | Runs directly on the Host as this unprivileged account |

Use the identity of the worker, which is the only process that contacts the
Launcher. One account for all services is enough for a single trusted operator.

The installer refuses an identity that it cannot match to a Host user ID with
certainty (user namespace remapping, rootless Docker, ID 65534), and an account
with Docker access. For a container, the configured user and the user of its main
process must both be this identity. A non-root identity gets its own copy of the
key.

The installer also reads the container's real mounts. It refuses a container that
can reach Docker, the installer's source, or any Launcher file other than its
socket directory and its own key, both read-only. When you change the identity,
remove the mount of the old key first.

A user ID says who connects, not which container or program it is. Do not give the
same ID to another container or account that can reach the socket. ID 0 is also
root on the Host.

For a container, install first, then add the two read-only mounts from
`scripts/maintenance/p43-sandbox-bridge.compose-ai-agent.yml` and recreate it.
A non-root container mounts `client.key` instead of `bridge.key`. Then run
`verify` with the same `AI_AGENT`, and with `AI_AGENT_REPO` set to the source
path inside the container.

To replace an installed Launcher with a way back, see
[Replacing the Host Launcher](OPERATIONS.md#replacing-the-host-launcher).

To go back to a root container, run `install` with `P43_SANDBOX_CLIENT=0:0`.
The installer does not change the ownership of the application's own database,
workspaces or checkpoints.

Platform support:

| Platform | Status |
|---|---|
| Linux arm64 | Live-verified with the default pytest image pin. The Host pin above has not been installed there |
| Linux x86_64 | Installation and a contained `pytest` run checked on a new Ubuntu 24.04 machine with its own pytest image. No model server was there, so no coding Task has run |
| Other architectures | Not verified. The code forces no architecture |
| Application as a non-root user | Contained execution verified on a Host for a non-root container. The whole application was tested as non-root without Docker only |
| WSL2 with Docker Desktop | Not supported: `preflight` refuses it, because no `docker.service` runs in the distribution |
| WSL2 with systemd and its own Docker Engine, installed like Linux | Never tried. The code does not exclude it; `preflight` and `verify` decide |

The `c2-*` commands and `WORKER_ISOLATION_MODE` belong to separate protected
deployments. The normal product needs none
of them. Read the script before you use it. Its `preflight` command only checks
the Host and changes nothing.

### Settings

Mount the Launcher's socket and key read-only for the worker. Then add these
settings and restart:

```ini
EXECUTION_ENABLED=true
WORKER_BRIDGE_MODE=c2b-sandbox
C2_NORMAL_PRODUCT_EXECUTION_ADMISSION=normal-product-gateway-v1
SANDBOX_BRIDGE_SOCKET=/run/p43-sandbox-bridge/launcher.sock
SANDBOX_BRIDGE_KEY_FILE=/run/secrets/p43-sandbox-bridge.key
```

These are the container paths. An application that runs directly on the Host uses
`/var/lib/p43-sandbox-bridge/socket/launcher.sock` and
`/etc/p43-sandbox-bridge/client.key`.

Leave `WORKER_ISOLATION_MODE` unset. Its values belong to the separate protected
Worker and evaluation deployments. The protected deployment is suspended and is
not a setup option.

### Limits

| Area | Limit |
|---|---|
| Plan and Task checks | `pytest` |
| Orchestrator's own check | Python syntax check (`compileall`) of changed files |
| Not supported | Running other languages, `black`, `flake8`, and other commands. Tasks can still change such files. These changes always wait for your review; test them yourself |
| Time | 60 seconds for each run; 10 seconds while a database lock is held |
| Workspace | 1,024 files, 1 MiB per file, 4 MiB in total |
| Refused files | Symlinks, and credential-like names such as `.env` or `*.key` |

To confirm that it works, see [Health and Readiness](OPERATIONS.md#health-and-readiness).

## Knowledge Layer (Optional)

Knowledge retrieval needs Qdrant and an embedding model. Without them, the
Orchestrator still runs, but retrieval is degraded.

Automatic Knowledge retrieval during Planning, Planning Repair, Debug Repair
and automatic failure-memory handling is enabled by default. If a deployment
does not require that coding-workflow capability, set
`KNOWLEDGE_AUTOMATIC_RETRIEVAL_ENABLED=false`. This skips automatic Qdrant,
embedding-client and SQLite retrieval work while preserving explicit Knowledge
listing, ingestion, synchronization, search, and readiness operations.

**Linux.** Download Qdrant from its
[releases](https://github.com/qdrant/qdrant/releases) and place the executable
where `start.sh` expects it:

```bash
mkdir -p qdrant/bin
install -m 0755 /path/to/extracted/qdrant qdrant/bin/qdrant
ollama pull nomic-embed-text
```

`start.sh` uses the Qdrant at `QDRANT_URL` if it responds, for example a remote
one or the service in `docker-compose.yml`. Otherwise, it runs the installed
binary, but only when `QDRANT_URL` is the local port `6333` (or `QDRANT_PORT`).
Without either, startup continues and Knowledge retrieval uses its SQLite
fallback. Do not share one Qdrant with another Orchestrator installation.

```ini
EMBEDDING_PROVIDER=ollama
OLLAMA_BASE_URL=http://127.0.0.1:11434
OLLAMA_EMBEDDING_MODEL=nomic-embed-text
QDRANT_URL=http://localhost:6333
```

To use OpenAI embeddings, set `EMBEDDING_PROVIDER=openai` and `OPENAI_API_KEY`.
Requests go to `OPENAI_BASE_URL`, so a compatible server works too.

After startup, load the files in `knowledge/`:

```bash
venv/bin/python scripts/planning_and_knowledge/ingest_knowledge.py \
  --source-dir . --qdrant-url http://localhost:6333
```

**WSL2.** Qdrant is included. Add `--ingest-knowledge` to your `./wsl-start.sh`
command, so that the files go into the containers' database.

## Environment Variables

This table lists common settings. `config/env.reference.example` has all of them. "Default" is the
application default when a setting is missing. See
[Role routing](#role-routing), [API keys](#api-keys) and
[Contained Execution](#contained-execution-optional) for how those settings work
together.

### Core

| Variable | Default | Description |
|---|---|---|
| `SECRET_KEY` | — | Required. Signing key for logins. |
| `ADMIN_EMAILS` | — | Comma-separated accounts with admin access. |
| `EXECUTION_ENABLED` | `true` | `false` starts only the API and dashboard. |
| `DATABASE_URL` | `orchestrator.db` in the checkout | SQLite URL. WSL Compose sets it. |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | `10`, `20` | Database connections for each process. |
| `RUNTIME_PROFILE` | `standard`; `medium` in WSL Compose | `standard`, `medium`, `low_resource` or `compact_local`. |
| `WORKSPACE_REVIEW_POLICY` | `hold_nontrivial` | `auto_publish_all`, `hold_nontrivial` or `hold_all`. |
| `LANGFUSE_ENABLED` | `false` | Langfuse tracing. |
| `MOBILE_GATEWAY_API_KEY` | — | Shared key for `/api/v1/mobile/*`. Use a random value. |
| `MOBILE_BASE_URL` | `http://localhost:8080/api/v1` | Address used in mobile links. |

### Paths

| Variable | Default | Description |
|---|---|---|
| `WORKSPACE_ROOT` | A legacy OpenClaw path | Projects directory. Always set it. |
| `RUNTIME_ROOT` | `runtime/` in the checkout | Runtime workspaces and control data. |
| `CANDIDATE_CONTENT_DIR` | `candidate-content/` in the checkout | Stored candidate content. |
| `HOST_WORKSPACE_ROOT` | — | Host path to use when Settings holds a container path. |
| `OPENCLAW_WORKSPACE` | — | Legacy fallback. Use `WORKSPACE_ROOT`. |

### Redis and worker

| Variable | Default | Description |
|---|---|---|
| `CELERY_BROKER_URL` | `redis://localhost:6379/0` | WSL Compose sets it. |
| `CELERY_RESULT_BACKEND` | `redis://localhost:6379/1` | WSL Compose sets it. |
| `CELERY_BROKER_PASSWORD` | — | Required when Redis is not on loopback. |
| `CELERY_QUEUE_NAME` | `celery`; `orchestrator-product` in `start.sh` and `.env.example` | Must be the same for API, worker and Beat. |
| `CELERY_WORKER_CONCURRENCY` | `4` in `start.sh` | WSL Compose always uses 1. |

### Models

| Variable | Default | Description |
|---|---|---|
| `AGENT_BACKEND` | `local_openclaw` | Last fallback for every role. |
| `AGENT_MODEL` | `local` | Default model name. |
| `PLANNING_BACKEND`, `EXECUTION_BACKEND`, `DEBUG_REPAIR_BACKEND` | — | Backend for one role. |
| `REPAIR_BACKEND` | `openai_chat_completions` | Planning repair, and a fallback for debug repair. |
| `PLANNER_MODEL`, `EXECUTION_MODEL`, `DEBUG_REPAIR_MODEL` | — | Model for one role. |
| `PLANNING_REPAIR_MODEL` | — | Model for planning repair, and a fallback for debug repair. Required for repair. |
| `EXECUTION_CONTEXT_TOKENS`, `PLANNING_REPAIR_CONTEXT_TOKENS`, `DEBUG_REPAIR_CONTEXT_TOKENS` | — | Real context size. Debug repair falls back to the planning-repair value. With one server for every role, the first is enough. |
| `PLANNING_MAX_PARALLEL_REQUESTS` | `1` | How many requests of any kind, not only Planning, one model server gets at once. Raise it only if every configured server can work on that many at the same time. Use the same host name for one server in every setting. Counts the requests of one account on one machine: if several installations use the server, divide its capacity among them. Does not apply to `local_openclaw`. |
| `LOW_RESOURCE_SINGLE_MODEL` | `false`; `true` in `.env.example` | One backend and model for every role. Not for `local_openclaw`. |
| `AGENT_SECONDARY_BACKEND` | — | Stronger planning backend that an operator can select. |

### Model servers

| Variable | Default | Description |
|---|---|---|
| `PLANNING_DIRECT_BASE_URL` | — | Planning. Required with `openai_chat_completions`. |
| `OPENAI_CHAT_COMPLETIONS_BASE_URL` | — | Execution. Falls back to `OPENAI_BASE_URL`. |
| `PLANNING_REPAIR_BASE_URL` | — | Repair. Required, except with `direct_ollama`, which falls back to `OLLAMA_BASE_URL`. |
| `DEBUG_REPAIR_BASE_URL` | — | Debug repair. Falls back to `PLANNING_REPAIR_BASE_URL`. |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | Responses API. |
| `OPENCLAW_GATEWAY_URL` | `http://127.0.0.1:8000` | OpenClaw. |
| `OLLAMA_BASE_URL` | `http://host.docker.internal:11434` | Ollama. On native Linux, use `http://127.0.0.1:11434`. |
| `OLLAMA_AGENT_MODEL`, `OLLAMA_NUM_CTX` | —, `4096` | Model and requested context for `direct_ollama`. |
| `PLANNING_REPAIR_ENABLED` | `true` | [Direct planning request](#other-configurations). |
| `PLANNING_REPAIR_DISABLE_THINKING`, `DEBUG_REPAIR_DISABLE_THINKING` | `true` | Ask compatible servers to turn off reasoning. |
| `PLANNING_DIRECT_LOCAL_OPENCLAW_TIMEOUT_SECONDS` | `240` | Direct planning timeout with OpenClaw. `0` uses `PLANNING_REPAIR_TIMEOUT_SECONDS` (`90`). |
| `OLLAMA_PLANNING_TIMEOUT_SECONDS` | `0` | Optional planning timeout for Ollama. |

### Knowledge

| Variable | Default | Description |
|---|---|---|
| `EMBEDDING_PROVIDER` | `auto` | `auto`, `ollama` or `openai`. |
| `OLLAMA_EMBEDDING_MODEL` | `nomic-embed-text` | Embedding model. |
| `EMBEDDING_DIM` | `0` | `0` selects the size automatically. |
| `QDRANT_URL` | `http://localhost:6333` | WSL Compose sets it. |
| `KNOWLEDGE_AUTOMATIC_RETRIEVAL_ENABLED` | `true` | Automatic coding-workflow Knowledge retrieval; explicit Knowledge operations remain available when `false`. |
