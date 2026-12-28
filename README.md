# NOC Agent

Conversational operations assistant for infrastructure monitoring. It answers
questions and runs controlled actions over observability tools (Zabbix first)
from the channels each client already uses (mail, Discord, Telegram) and from
code agents talking directly to the same MCP hub — no chat in the middle.
Reference instance: mail-first.

> **Status: Phase 3 complete.** The L0/L1/L2 router, read-only Zabbix CLI, thin
> MCP client and local L2 agent are merged to `main` (193 tests green, offline
> suite). Next: the mail adapter (Phase 4). The canonical design lives in
> [`docs/architecture.md`](docs/architecture.md).

## What it is (and what it is not)

| Topic | Decision |
|---|---|
| What it is | Additive conversational layer over Zabbix. Zabbix keeps detecting and notifying; the agent adds: Monitor → Notify → Understand → Assist → Act. |
| What it is not | Not a monitoring replacement, not a fork of [zbx-in-docker](https://github.com/asg9991/zbx-in-docker). No compose files, templates or scripts are copied here. |
| Relation to zbx-in-docker | [zbx-in-docker](https://github.com/asg9991/zbx-in-docker) is the data engine: local Zabbix lab, simulated data and the MCP hub the agent connects to. This repo is the consumer / orchestrator side. |
| Cost doctrine | L0 deterministic (0 tokens) → L1 classifier (~$0) → L2 agent (curated tools only). The cheapest level that resolves an interaction wins. |
| Channels | Channel-agnostic adapters over one orchestrator vocabulary, plus n8n at the edge (transform only, never decides). Code agents (OpenCode / Claude Code / Codex) query the same MCP hub directly with their own token and role. |
| Security | Layered: network → bearer token → OAuth 2.1; least privilege; explicit confirmation for writes; full audit trail. Read-only first. |
| Client artifacts | Each client's artifacts live in that client's private repo, never in this generic repo. |

## How it works

```text
  mail / Discord / Telegram          code agents (OpenCode, Claude Code, Codex)
             │                                    │
             ▼                                    │
   orchestrator (L0 / L1 / L2 router)             │
             │  MCP streamable HTTP + auth         │
             ▼                                    ▼
                    MCP hub on a dedicated VM
                    ├── zabbix-mcp (curated, read-only)
                    ├── authz + rate limit
                    └── fortinet-mcp (future)
                             │
                             ▼
                        Zabbix API
```

**The cost ladder**: every message goes through a router.

| Level | What it does | Cost |
|---|---|---|
| L0 · deterministic | Exact commands, templates, CLI handlers | 0 tokens |
| L1 · classifier | Intent + parameters via keywords; runs the same L0 handler | ~$0 |
| L2 · agent | Diagnosis, correlation, open natural language — curated tools only | curated tokens |

**Guardrails by construction** (L2 loop):

- iteration cap and anti-repetition (bounded cost and blast radius);
- observations come only from real tool results — no data, no answer;
- the curated catalog exposes 20 read-only tools in two roles (`operator`,
  `technician`); every write tool is excluded at the catalog and blocked again
  at the hub's `read_only` gate;
- writes (when enabled) require explicit confirmation and are audited;
- every decision is logged to a JSONL audit trail;
- a zero-token proactive sweep (`l2agent/watch.py`) keeps a SQLite baseline,
  applies hysteresis and emits a heartbeat (dead-man switch).

## Quickstart

Read-only CLI against a Zabbix lab:

```bash
cp .env.example .env        # fill in operator values; never commit
python3 -m agent.cli estado
python3 -m agent.cli problemas
```

L2 agent (needs a model; `LLM_MODEL` is required, `LLM_BASE_URL` defaults to a
local Ollama):

```bash
python3 -m l2agent.main "are there active alerts?" --role operator
python3 -m l2agent.main --list-tools --role technician
```

Test suite (offline, fakes, no network):

```bash
python3 -m pytest -q
```

Key environment variables: `ZABBIX_URL` (+ `ZABBIX_TOKEN`, or
`ZABBIX_USER`/`ZABBIX_PASSWORD` for lab login), `MCP_URL`, `MCP_BEARER` or
`MCP_BEARER_FILE`, `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY`.

## Repository layout

```text
mcp/      # Curated client catalog (curated-tools.json, 20 read-only tools) + loader/validator
agent/    # Orchestrator: L0/L1/L2 router, read-only Zabbix client, thin MCP client, CLI
l2agent/  # Local L2 agent: decision loop, guardrails, audit JSONL, proactive watch + notify
docs/     # Public docs (English); internal working docs live in docs/internal/ (Spanish)
scripts/  # Lab probes (ceiling probe, model benchmarks)
tests/    # Offline test suite (pytest; fakes, no network)
odd/      # Internal task trackers
```

## Documentation

| Document | Content |
|---|---|
| [`docs/architecture.md`](docs/architecture.md) | Canonical design: vision, principles, MCP decision, cost ladder, security, roadmap |
| [`docs/technician-kit.md`](docs/technician-kit.md) | How a technician connects their own agent to the MCP hub: tools, etiquette, escalation |
| `docs/internal/` | Internal working docs in Spanish: runbook, client proposal draft, model cost comparison, audit |

## Roadmap

- [x] L0/L1 router skeleton + read-only CLI
- [x] MCP curated catalog (20 tools) + thin allowlist-gated client
- [x] Local L2 agent: decision loop, guardrails, audit, watch/notify — merged to `main`
- [ ] Mail adapter (Phase 4; reference instance is mail-first — Discord/Telegram per instance)
- [ ] Open fix backlog (internal tracker: `odd/tasks/backlog-patas-flojas.md`)

## Development flow

`main` is stable. Each feature lives on its own branch and is integrated with a
`--no-ff` merge (visible history). Every work commit carries its tests and
docs, and the full suite runs after each merge.
