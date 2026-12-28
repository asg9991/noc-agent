"""Proactive L2 sweep: SQLite baseline, taxonomy, heartbeat.

Zero tokens: it talks directly to the hub (no LLM). The LLM enters later,
only on novelty (cheap first, runbook §9). Concepts:

- State: each sweep leaves a trace in the DB; novelty is defined AGAINST
  the trace, not against the previous sweep in memory.
- Hysteresis: a single absence is not a recovery (simulator/network
  flapping); consecutive absences are required to declare RECOVERED.
- Heartbeat: each sweep signs the time; if nobody signs for a long time,
  the problem is the watcher (dead-man switch).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Protocol

from l2agent.errors import classify, result_for


class SweepClient(Protocol):
    def call_tool(self, name: str, args: dict[str, Any] | None = ...) -> Any: ...


RECOVER_AFTER_MISSING = 2  # consecutive absences to declare recovered

SCHEMA = """
CREATE TABLE IF NOT EXISTS sweeps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    active_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS observations (
    eventid TEXT PRIMARY KEY,
    host TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT '',
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    missing_streak INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    recovered_reported INTEGER NOT NULL DEFAULT 0
);
"""


def _db(path: str | Path) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.executescript(SCHEMA)
    return conn


def _problem_list(result: Any) -> list[dict[str, Any]]:
    """Normalize a tools/call into the list of problems.

    Accepts the hub's real shape (MCP envelope: content[0].text with a
    [System: ...] guard and payload {"problems": [...]} or a list) and the
    flat list from fakes. A tool error or unrecognized shape is NOT swallowed:
    a sweep that did not understand the response never declares "no problems"
    (that silent empty was bug P1 in the backlog).
    """
    if isinstance(result, list):
        return [p for p in result if isinstance(p, dict)]
    if not isinstance(result, dict):
        raise ValueError(f"unexpected tool result: {type(result).__name__}")
    if result.get("isError"):
        raise RuntimeError(f"hub tool error: {str(result)[:200]}")
    problems = result.get("problems")
    if isinstance(problems, list):
        return [p for p in problems if isinstance(p, dict)]
    text = ""
    for item in result.get("content") or []:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            text = item["text"]
            break
    if not text:
        sc = result.get("structuredContent")
        if isinstance(sc, dict) and isinstance(sc.get("result"), str):
            text = sc["result"]
    payload = text.strip()
    if payload.startswith("[System:"):
        _, _, payload = payload.partition("\n")
    payload = payload.strip()
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ValueError(f"tool text does not parse as JSON: {text[:120]!r}") from exc
    if isinstance(data, list):
        return [p for p in data if isinstance(p, dict)]
    if isinstance(data, dict) and isinstance(data.get("problems"), list):
        return [p for p in data["problems"] if isinstance(p, dict)]
    raise ValueError(f"unrecognized payload shape: {payload[:120]!r}")


def sweep(client: SweepClient, db_path: str | Path,
          now: float | None = None) -> dict[str, Any]:
    """One sweep: hub snapshot, classify against baseline, sign."""
    ts = time.time() if now is None else now
    problems = _problem_list(client.call_tool("problem_active_get", {}))
    current = {}
    for p in problems:
        eid = str(p.get("eventid", ""))
        if eid:
            current[eid] = p
    new, recurrent, recovered = [], [], []
    conn = _db(db_path)
    try:
        for eid, p in current.items():
            row = conn.execute(
                "SELECT status FROM observations WHERE eventid = ?", (eid,)
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO observations "
                    "(eventid, host, severity, first_seen, last_seen) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (eid, str(p.get("host", "")),
                     str(p.get("severity", "")), ts, ts),
                )
                new.append({"eventid": eid, **{k: p.get(k, "") for k in ("host", "severity")}})
            else:
                conn.execute(
                    "UPDATE observations SET last_seen = ?, missing_streak = 0,"
                    " host = ?, severity = ?,"
                    " status = 'active', recovered_reported = 0"
                    " WHERE eventid = ?",
                    (ts, str(p.get("host", "")),
                     str(p.get("severity", "")), eid),
                )
                # Reappeared after recovered = NEW (re-alarm); if it never
                # left, it is RECURRENT (notice without alarm).
                (new if row[0] == "inactive" else recurrent).append(
                    {"eventid": eid, "host": str(p.get("host", "")),
                     "severity": str(p.get("severity", ""))})
        for (eid,) in conn.execute(
                "SELECT eventid FROM observations WHERE status = 'active'"):
            if eid not in current:
                streak = conn.execute(
                    "SELECT missing_streak FROM observations WHERE eventid = ?",
                    (eid,)).fetchone()[0] + 1
                conn.execute(
                    "UPDATE observations SET missing_streak = ? WHERE eventid = ?",
                    (streak, eid))
                if streak == RECOVER_AFTER_MISSING:
                    conn.execute(
                        "UPDATE observations SET status = 'inactive',"
                        " recovered_reported = 1 WHERE eventid = ?", (eid,))
                    info = conn.execute(
                        "SELECT host, severity FROM observations WHERE eventid = ?",
                        (eid,)).fetchone()
                    recovered.append({"eventid": eid, "host": info[0],
                                      "severity": info[1]})
        conn.execute(
            "INSERT INTO sweeps (ts, active_count) VALUES (?, ?)",
            (ts, len(current)))
        conn.commit()
    finally:
        conn.close()
    return {"new": new, "recurrent": recurrent, "recovered": recovered,
            "heartbeat_ts": ts, "active_count": len(current)}


def is_alive(db_path: str | Path, max_age_s: float = 3600,
             now: float | None = None) -> bool:
    """Dead-man switch: did any sweep sign within the window?"""
    ts = time.time() if now is None else now
    p = Path(db_path)
    if not p.exists():
        return False
    conn = sqlite3.connect(p)
    try:
        row = conn.execute(
            "SELECT MAX(ts) FROM sweeps").fetchone()
    finally:
        conn.close()
    return row[0] is not None and (ts - row[0]) <= max_age_s


def main(argv: list[str] | None = None, *, client: SweepClient | None = None) -> int:
    """CLI for cron/systemd: sweep, report novelty, exit with a code."""
    from agent.mcp_client import MCPClient  # late import: tests do not need it

    parser = argparse.ArgumentParser(description="L2 watch sweep (0 tokens)")
    parser.add_argument("--db", default="watch.db", help="SQLite baseline")
    parser.add_argument("--max-age", type=float, default=3600,
                        help="heartbeat window in seconds (check only)")
    parser.add_argument("--check-alive", action="store_true",
                        help="do not sweep: only report whether the watcher is still alive")
    parser.add_argument("--notify", action="store_true",
                        help="apply notification gates to the sweep (alarm/digest)")
    parser.add_argument("--outbox", default="outbox.jsonl",
                        help="alarm mailbox for the future adapter")
    parser.add_argument("--min-severity", default="High",
                        help="minimum severity that alarms (default High)")
    args = parser.parse_args(argv)
    if args.check_alive:
        vivo = is_alive(args.db, args.max_age)
        print("alive" if vivo else "DEAD")
        return 0 if vivo else 1
    if client is None:
        client = MCPClient()
    init = getattr(client, "initialize", None)
    if callable(init):
        try:
            init()  # the hub requires a session handshake before tools/call
        except Exception as exc:
            result = result_for(classify(exc))
            if result == "error_auth":
                print("stopped with alarm: the hub rejected the credential "
                      "during the handshake (401/403 or invalid bearer); "
                      "rotate the token.")
            else:
                print(f"stopped: no session with the hub ({result}): "
                      f"{str(exc)[:200]}")
            return 1
    r = sweep(client, args.db)
    print(f"new={len(r['new'])} recurrent={len(r['recurrent'])} "
          f"recovered={len(r['recovered'])} active={r['active_count']}")
    for p in r["new"]:
        print(f"  NEW {p['eventid']} {p.get('host','')} {p.get('severity','')}")
    for p in r["recovered"]:
        print(f"  RECOVERED {p['eventid']} {p.get('host','')}")
    if args.notify:
        from l2agent import notify as notify_mod
        d = notify_mod.decide(r, outbox_path=args.outbox,
                              min_severity=args.min_severity)
        print(f"notify: alarms={len(d['alarms'])} digest={len(d['digest'])}")
        for a in d["alarms"]:
            print(f"  ALARM {a['subject']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
