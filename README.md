# Orchestrator

Orchestrator is a FastAPI + React control plane for AI-driven development work. It manages projects, ordered tasks, execution sessions, change-set governance, scoped knowledge retrieval, and a mobile-facing API — with backends ranging from local OpenClaw and Ollama to OpenAI-compatible servers and OpenAI.

[![Release](https://img.shields.io/github/v/release/henrycode03/orchestrator?style=flat-square&label=release&color=555555)](https://github.com/henrycode03/orchestrator/releases)
[![Downloads](https://img.shields.io/github/downloads/henrycode03/orchestrator/total?style=flat-square&label=downloads&color=4c9be8)](https://github.com/henrycode03/orchestrator/releases)
[![License](https://img.shields.io/github/license/henrycode03/orchestrator?style=flat-square&color=blue)](https://github.com/henrycode03/orchestrator/blob/main/LICENSE)
[![Platform](https://img.shields.io/badge/platform-linux%20%7C%20windows%20%7C%20android%20%7C%20web-1f6feb?style=flat-square)](#)

---

## Features

- **Planning and structured edits** — an AI model plans a Task; the Orchestrator applies the accepted plan's file edits in a separate runtime workspace
- **Choice of model backend** — use one model server for everything, or a different backend and model for each role
- **Contained execution** — generated Python code and tests run only in a disposable Docker sandbox without network access (optional Host setup)
- **Review before promotion** — hold, accept or reject each Change Set; policies and YAML workflow templates decide what needs review
- **Session control** — start, pause, resume, stop, retry, checkpoints and cross-session diff
- **Knowledge retrieval** — scoped project knowledge from SQLite and Qdrant during planning, validation and failure handling
- **Diagnostics** — health, outcome rates, security audit events, build identity and optional Langfuse tracing
- **Dashboard and mobile API** — projects, tasks, sessions, settings and review in React; `/api/v1/mobile/*` for ClawMobile and OpenClaw

## Supported Backends

| Backend | Planning | Execution | Repair |
|---|---|---|---|
| `openai_chat_completions` | Yes | Structured | Yes |
| `direct_ollama` | Yes | Structured | Planning and completion repair; no debug repair |
| `openai_responses_api` | Yes | No | Completion repair only |
| `local_openclaw` (application default) | Yes | Refused | Refused |
| `remote_openclaw_gateway` | Not implemented | Not implemented | Not implemented |

- **Structured** execution means that the Orchestrator applies file edits and runs checks itself. The model has no shell or tools.
- `openai_chat_completions` is for servers with a `/chat/completions` endpoint, such as vLLM or llama.cpp. It is the recommended backend for coding Tasks.
- OpenClaw execution is refused because its native tools run outside the sandbox.

Each role has its own fallback order; see [Model configuration](SETUP.md#model-configuration).

## Current Capabilities and Limitations

| Capability | Status |
|---|---|
| Planning, structured edits, review and promotion with a local OpenAI-compatible model | Live-verified on one Linux arm64 deployment |
| Contained `pytest` and Python syntax checks | Live-verified on the same deployment; [needs Host setup](SETUP.md#contained-execution-optional) |
| Promotion refused when a file it would change has changed in the project | Verified by tests |
| Windows WSL2 profiles | Provided, but not re-verified for this version; no contained execution |
| Automatic debug repair | Experimental; often fails with local models |
| Protected Worker deployment and one-shot executor | Not available for normal use |

- **Not every Task runs code.** File edits and read-only inspection need no sandbox, so a documentation change can complete without one. A step that must run generated code or tests fails if no sandbox is configured; it never runs on the local machine instead.
- **Reliability is limited.** Live results cover a few small, clearly described Python, documentation and configuration Tasks, and some attempts failed. Review every change.
- **Large repositories are not yet validated.** The sandbox also has fixed [size and time limits](SETUP.md#contained-execution-optional).
- **Tasks must deliver a file.** A Task that asks only for an answer is not supported, with or without a sandbox.

## Quick Start

| Platform | Guide |
|---|---|
| Linux (recommended for coding Tasks) | [Linux setup](SETUP.md#linux) |
| Windows WSL2 with Ollama or llama.cpp | [Windows WSL2 setup](SETUP.md#windows-wsl2) |

After startup, the dashboard is at `http://localhost:3000` and the API documentation at `http://localhost:8080/docs`.

## Technology Stack

| Layer | Technology |
|---|---|
| Backend | Python 3.12, FastAPI, SQLAlchemy, Celery |
| Frontend | React 19, Vite, TypeScript, Tailwind |
| Database | SQLite (`orchestrator.db`) |
| Queue | Redis |
| Vector store | Qdrant |
| Auth | HTTP-only session cookie for dashboard routes; JWT bearer support for token/mobile flows |

## Project Structure

```
orchestrator/
├── app/
│   ├── api/v1/endpoints/         FastAPI route modules
│   ├── services/
│   │   ├── agents/               Runtime adapters (openclaw, openai, openai chat, ollama)
│   │   ├── orchestration/        Planning, execution, completion, review policy
│   │   ├── sandbox_bridge/       Sandbox protocol and Host Launcher service
│   │   └── workspace/            Change-set tracking, security policy
│   ├── tasks/                    Celery task workers
│   ├── main.py
│   ├── config.py
│   └── models.py
├── docs/
│   └── workflow-templates/       YAML workflow template definitions
├── frontend/src/                 React dashboard
├── knowledge/                    Runtime knowledge source files
├── scripts/                      Operational helpers (developer_utilities/, maintenance/,
│                                  planning_and_knowledge/, session_and_replay/, sandbox/, evals/, relay/)
├── SETUP.md                      Installation and configuration
├── OPERATIONS.md                 Running an existing installation
├── docker-compose.yml            Standalone Qdrant only; native start.sh starts its own Qdrant binary
├── docker-compose.windows.yml    Windows: full stack (qdrant + redis + app + worker)
├── start.sh                      Linux native startup
└── requirements.txt
```

## API and Integrations

All versioned routes are under `/api/v1`.

| Client | Authentication |
|---|---|
| Dashboard | Session cookie from `POST /api/v1/auth/session/login` |
| Token clients | `Authorization: Bearer <access_token>` |
| Mobile bridge (`/api/v1/mobile/*`) | `X-OpenClaw-API-Key: <shared_key>` |

`GET /health` reports service health. This is separate from [readiness to run generated code](OPERATIONS.md#health-and-readiness).

The optional **Planner Relay** passes planning handoff files to a ChatGPT browser session that you log in to. It never sends without your confirmation and is separate from the Orchestrator runtime. See [Planner Relay](OPERATIONS.md#planner-relay).

## Documentation

- [Setup Guide](SETUP.md) — installation, model configuration and environment variables
- [Operations Guide](OPERATIONS.md) — startup, health, review, backup, upgrades and troubleshooting

---

**Last updated: 2026-12-07**

<p align="center">
  <a href="https://github.com/henrycode03/orchestrator/stargazers">
    <img src="https://img.shields.io/github/stars/henrycode03/orchestrator?style=for-the-badge&logo=github&color=yellow" alt="GitHub Stars" />
  </a>
</p>

<p align="center">
  <a href="https://star-history.com/#henrycode03/orchestrator&Date">
    <img src="https://api.star-history.com/svg?repos=henrycode03/orchestrator&type=Date" width="600" alt="Star History Chart" />
  </a>
</p>
