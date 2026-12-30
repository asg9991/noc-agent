# Technician kit: how to talk to the MCP hub

> For technicians with their own agent (OpenCode, Claude Code, Codex).
> The hub is a counter, not a person: it returns Zabbix DATA.
> Judgment (correlation, "does this match…?") is asked of the noc-agent (see §5).

## 1. Connection (your admin provides it)

- **Endpoint**: your instance's (e.g. `http://127.0.0.1:8080/mcp`).
- **Auth**: your own bearer token in the `Authorization: Bearer <your-token>`
  header. No bearer → `401`. Your token exposes only your role, nothing else.
- **Protocol**: MCP streamable HTTP. Handshake first (`initialize`, keep the
  `Mcp-Session-Id`), then `tools/list` and `tools/call`.
- Rule 0: the token lives in your local config with mode 600. Never in chats,
  emails or repositories.

## 2. Your menu (curated, not complete)

You never see the ~237 tools: only your subset (~15–25). Live list with
`tools/list`; reference in `mcp/curated-tools.json` of noc-agent.
The 5 you use every day (operator role, args always FLAT):

- `problem_active_get` — active problems (starting point for everything).
- `event_get` — detail behind a problem (clock, severity).
- `trigger_get` — tell "firing" apart from "misconfigured".
- `host_get` / `host_status_get` — inventory and per-host health.
- `history_get` / `trend_get` — recent or aggregated values ("since when?").

The technician role adds diagnostics and reports (`graph_get`, `map_get`,
`maintenance_get`, `anomaly_detect`, `capacity_forecast`, `report_generate`).

## 3. How to ask (courtesy = service)

1. **One question, one tool.** Do not chain blindly: read each response before
   the next step (same as the noc-agent loop).
2. **Filters and limits always.** Ask by host/group/window, never "everything".
   Every extra datum costs your tokens and hub load.
3. **FLAT args.** `{"hostid": "1"}`, no `params` wrapper (the hub ignores it).
4. **Read the errors.** `isError` or `401/406` tells you what to fix: missing
   bearer, missing `Accept` header, or tool outside your role.
5. **Do not spam `tools/list`.** Once per session is enough; the menu does not
   change.

## 4. What does NOT exist (even if you ask nicely)

- **Writes**: `*_create/update/delete`, `*_acknowledge`, `raw_api_call`,
  `user_*`, `script_*`. The gate stops it BEFORE the network and the denial is
  logged and reported. It is not an error to retry: it is a boundary.
- **The full catalog**: asking for it costs ~100k tokens per turn. That is why
  curation exists. If you are missing a read-only tool for your work, ask your
  admin (it is added to the curated catalog with justification, not on
  request).

## 5. When to escalate to the noc-agent (escalation contract)

This section IS the contract: it lives here, in the skill, not in code. If your
agent hesitates, apply this rule in order:

1. **Data first, judgment later.** Exhaust your tools (max 2 rounds): if you
   can answer with real data, do not escalate. Escalating what you could
   answer is spending someone else's tokens.
2. **Escalate if ANY of these holds**: you need to correlate 2+ incidents; the
   answer depends on history ("does it match yesterday's?"); you need a runbook
   or NOC memory; your second round returned the same as the first (stuck); you
   need to ACT (ack, maintenance) and not just look.
3. **How to escalate**: today, hand it to your human with a summary + what you
   tried ("I have X, tried Y, need judgment"). Mail-first instance: reply in
   the incident thread (Phase 4 adapter). Future: `pedir_criterio` as a tool.

What is NOT escalated: raw data already available, a denied tool (it is a
boundary, not a doubt), network errors (retry, do not escalate).

## 6. Validation in 10 minutes (working proof, right away)

Against a test instance, with your token and role, these 3 must work without help:

1. `problem_active_get` → list of problems with severity.
2. `history_get` of a host with a problem → recent values.
3. An intentional denial (`host_create`) → local gate, no network.

If all 3 work, your side is good. If any fails, the problem is connection,
token or role — never the model. Report the exact message to your admin.
