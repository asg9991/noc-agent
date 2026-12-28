# NOC Agent — Architecture

> Canonical design document for the conversational assistant that operates and
> observes infrastructure. Product of the decisions agreed during lab design;
> updated as the implementation moved from prototype to merged code.

---

## 1. Vision

Evolve the observability platform (Zabbix at the core) from **passive
notification** to **proactive assistance** through a centralized
conversational agent:

```text
Monitor → Notify → Understand → Assist → Act
```

NOC Agent is an internal teammate that knows the state of the NOC, is addressed
in natural language from the channels the team already uses, and — in later
stages and under permissions — executes actions against the infrastructure.

## 2. Guiding principles

1. **It replaces nothing**: an additive layer over Zabbix; Zabbix keeps
   detecting and notifying.
2. **Deterministic before AI**: whatever can be resolved without a model is
   resolved without a model.
3. **Anti-hallucination by design**: the agent only answers with data returned
   by verified tools; if there is no data, it says so.
4. **Layered security**: network → token → OAuth; least privilege always; no
   conversation is unlimited authorization.
5. **Cost by design**: every interaction consumes the cheapest level that
   resolves it; token consumption is measurable and reportable.
6. **Full audit**: who asked for what, when, from which channel, and with what
   result.

## 3. Overall architecture

```text
   Mail (reference)      Discord / Telegram (per instance)   OpenCode / Claude Code / Codex
         │                        │                                      │
         └────► Bot orchestrator ◄─┘                                      │
                (own loop, MCP client) ◄─────────────────────────────────┘
                          │  MCP streamable HTTP + auth
                          ▼
              ┌──────────────────────────────┐
              │      DEDICATED VM · MCP HUB  │
              │  ├── zabbix-mcp (curated)    │
              │  ├── fortinet-mcp (future)   │
              │  └── authz + rate limit      │
              └──────────────┬───────────────┘
                             ▼
                    Zabbix API · (FortiGate REST, future)
```

- **Mail, Discord and Telegram are interchangeable adapters**, not
  intermediaries: different fronts onto the same orchestrator. They receive
  alerts and hold conversations in the channel each client already uses.
- **Code agents are direct MCP clients**: OpenCode, Claude Code, Codex and
  cooperative technicians' agents connect to the same hub over native MCP,
  without going through Discord or Telegram. Same hub, same governance,
  different token/role.
- **n8n lives only at the edge**: it transforms and delivers (webhooks,
  formats); it never decides or authorizes.
- **Instances**: the product is channel-agnostic; each deployment picks its
  adapters. Reference instance (2026-10): mail-first.
- The orchestrator defines an **abstract interaction vocabulary** (`reply`,
  `menu`, `form`, `ephemeral`) that each chat channel translates into its
  native components. Direct agents do not use that vocabulary: they request MCP
  tools by name.

| Path | Who | Entry point | Uses | Does not use |
|---|---|---|---|---|
| Chat guard | On-call operator | Mail (reference), Discord / Telegram (per instance) | Bot orchestrator + MCP hub | Zabbix console |
| Technician with agent | Cooperative technician / engineering | OpenCode, Claude Code, Codex direct to the hub | MCP hub with own token (`operator` / `technician`) | Chat as intermediary |

## 4. Integration decision: MCP

The **Model Context Protocol** (current spec `2026-07-28`) is adopted as the
integration bus.

### Why MCP

1. **Endpoint independence**: main endpoints speak native MCP; tools live on
   our VM and any present or future client connects without per-consumer glue
   code.
2. **Real multi-consumer**: the same server serves the bot, engineering with
   code agents, and a future web UI.
3. **Scaling by configuration**: adding Fortinet or another service = adding
   another MCP server to the hub, same pattern.
4. **Single governance point**: scopes, rate limiting and auditing centralized.
5. **Mature standard**: streamable HTTP transport and OAuth 2.1 authorization
   are standardized.

### Alternatives evaluated and discarded

| Alternative | Why not |
|---|---|
| In-process native tools | Maximum token control, but zero endpoint independence and re-implementation per consumer |
| Custom HTTP API | It is "homemade MCP": same pieces without the standard or its ecosystem |
| Classic bot without AI | Kept as the **deterministic base** (L0), not as a replacement |

### Accepted caveats

- MCP standardizes the tool layer, **not the brain**: the bot needs its own
  orchestrator (MCP client).
- The full catalog (~237 tools) costs ~100k tokens in schemas alone per turn:
  **only a curated subset is ever exposed** (~15–25 tools per stage/role),
  never the whole catalog.

## 5. Token doctrine: the cost ladder

```text
Level 0 · Deterministic   commands, buttons, templates          → 0 tokens
Level 1 · Classifier      intent + parameters (forced JSON)     → ~$0
Level 2 · Agent           diagnosis, correlation, complex NL    → curated tokens
```

**Flow**: every message goes through a router. Exact rules first (L0); if there
is natural language, a classifier picks the intent and extracts parameters and
— with enough confidence — runs the SAME deterministic L0 handler; ambiguity or
low confidence escalates to L2.

Operating rules:

- **L0/L1 never touch the tool catalog**: they talk directly to Zabbix through
  the shared client library. The curated catalog exists only for L2.
- With small models, replies come from **templates with real data**; generated
  prose is reserved for L2.
- Every routing decision is logged → monthly report of distribution by level
  (direct input for client cost reporting).

### Interchangeable classifier

The ladder is a cost doctrine, not a fixed topology. Equivalent
configurations:

| Config | L0 | L1 | L2 | Use |
|---|---|---|---|---|
| A | rules + buttons | local model (Ollama) | strong paid model | lab / clients with local infra |
| B | rules + buttons | small paid model (Haiku class) | strong paid model | clients without local AI |
| C | rules + buttons | — | strong paid model | minimal: everything ambiguous goes to the agent |

Switching between configurations is provider-adapter configuration, not a
refactor.

### Savings levers (by impact)

1. Deterministic slash commands that hit Zabbix without an LLM.
2. Curated catalog with compacted output and an always-present result limit.
3. Local → paid routing.
4. External memory (incidents, runbooks, historical context) to avoid carrying
   long histories.
5. Prompt caching of the catalog and system prompt.

## 6. Channels (adapters) vs direct agents

Each client picks its adapters over the orchestrator's abstract vocabulary
(`reply`, `menu`, `form`, `ephemeral`); mail, Discord and Telegram are
interchangeable fronts, not product decisions. Code agents are a separate,
direct path to the hub.

| Need | Discord component |
|---|---|
| Quick actions | Buttons (up to 25/message) |
| Option selection | Select menus |
| Forms (e.g. maintenance, ack with comment) | Modals |
| Replies that don't disturb the channel | Ephemeral replies |
| Per-incident context | Threads linked to each alert |

Typical operational flow (Discord shown as reference):

```text
#alerts
   Zabbix webhook → embed with buttons [Detail] [Maintenance] [Ack]
        └── creates thread 🧵 #host-problem
              ├── button queries (ephemeral reply)
              ├── natural-language questions (L1/L2 inside the thread)
              └── actions with confirmation via modal + audit
```

The thread history feeds the agent as natural incident context. Each adapter
(mail, Discord, Telegram) reuses the same orchestrator and vocabulary; the
table above shows the Discord mapping as a reference.

> Reference instance (2026-10): mail-first. Discord/Telegram are outside the
> immediate plan; the mail adapter uses per-incident threads instead of chat
> threads.

### Direct agents (no chat in the middle)

Cooperative technicians and engineering using OpenCode / Claude Code / Codex
query Zabbix directly against the MCP hub, with their own bearer token and
role (`operator` = daily triage, `technician` = diagnosis + reports). They do
not open Discord, do not create threads, do not use buttons: they request
`problem_active_get`, `host_get`, etc. by name. The hub applies the same
`read_only` gate and the same curated catalog as for the bot.

## 7. Security and governance

Layers, in adoption order:

1. **Network**: MCP hub reachable only from trusted networks (LAN/tunnel).
2. **Token**: bearer token per hub consumer.
3. **OAuth 2.1**: when access crosses organizational boundaries.

Identity model: channel user ID → profile (Operator / Technician /
Administrator) → allowed capabilities. Production goal: per-user Zabbix
credentials (the AI never operates as a generic super-admin).

Dual audit:

- **Zabbix actions** → Zabbix native Audit Log (who/what/when).
- **Channel metadata** (user, channel, request, result) → the agent's own log.

Sensitive writes require **explicit confirmation** (modal) before executing.

## 8. Lab roadmap

| Phase | Content | Status |
|---|---|---|
| 0 | Adapt compose to local lab (`DATA_DIR` parameterized) and bring up the Zabbix stack | done (`zbx-in-docker`) |
| 1 | Simulated data: fake hosts with flapping triggers (real problems to query) | done (`zbx-in-docker`) |
| 2 | MCP hub: initMAX zabbix-mcp-server v1.36.1 filtered read-only; validation with external endpoint (Claude Code/OpenCode) | done (decision 2026-09-26) |
| 3 | Orchestrator: L0/L1 router + shared client library + real L2 (`l2agent`: loop, guardrails, audit, watch/notify); CLI first | done: router + CLI + L2 merged to `main` (2026-11-12) |
| 4 | Channel adapter (mail first; Discord/Telegram per instance): alerts→threads, confirmations, routing ledger | pending |

Phase 2 decision (2026-09-26, ratified): initMAX `zabbix-mcp-server` v1.36.1.
Criteria applied: tool filtering by token (curated 15–25, never the full
catalog), real read-only mode (no writes, no `raw_api_call`), project maturity
(analytics: `anomaly_detect` and `capacity_forecast` verified in the lab).

## 9. Open decisions

- Strong production model (client's call; the adapter already supports cloud).
- Reference instance (2026-10, green): L2 covered with local LLM/agent on our
  own VM + mail notifications; WhatsApp medium/long term, conditional.
- Long-term memory persistence to "know the NOC" (runbooks, incidents): to be
  defined after Phase 4.
