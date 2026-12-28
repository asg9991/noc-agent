"""Watch notifications: what interrupts a human and what waits.

Three gates, in order, because "a metric changed -> it rings" creates
deafness (alert fatigue: when everything is urgent, nothing is):

1. Taxonomy: only NEW can alarm; RECOVERED goes to digest;
   RECURRENT is silence (already notified).
2. Severity: configurable threshold (default High). Lower goes to digest.
   Unreadable severity does not alarm: goes to digest marked (not lost,
   does not interrupt).
3. Cooldown: the same event does not re-alarm within the window even if
   it is reborn (high flapping -> recovered -> high). The repetition stays
   in the digest as "cooldown", not as a second alarm.

The sweep never looks at metric values, only membership in the problem
list: a metric that fluctuates without opening an event never rings.
Destination: JSONL outbox (future adapter threads read it); the body
already includes subject and text ready for mail. Zero tokens: templates,
not LLM (the LLM writes only if someday wanted, on confirmed novelty).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from l2agent.audit import file_lock

DEFAULT_MIN_SEVERITY = "High"
DEFAULT_COOLDOWN_S = 24 * 3600  # an event does not re-alarm for 24h

_SEVERITY_NAMES = {
    "not classified": 0,
    "info": 1,
    "information": 1,
    "warning": 2,
    "average": 3,
    "high": 4,
    "disaster": 5,
}


def rank(severity: Any) -> int | None:
    """Normalize Zabbix severity (number or name) to 0–5. None = unreadable."""
    s = str(severity).strip()
    if s.isdigit() and 0 <= int(s) <= 5:
        return int(s)
    return _SEVERITY_NAMES.get(s.lower())


def _cooldown_path(outbox_path: str | Path | None) -> Path | None:
    if outbox_path is None:
        return None
    p = Path(outbox_path)
    return p.parent / (p.name + ".cooldown.json")


def _load_cooldown(path: Path | None) -> dict[str, float]:
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {k: float(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except (ValueError, OSError):
        return {}


def _save_cooldown(path: Path | None, state: dict[str, float]) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def _alarm_record(p: dict[str, Any], ts: float) -> dict[str, Any]:
    sev, host, eid = p.get("severity", ""), p.get("host", ""), p["eventid"]
    return {
        "ts": ts,
        "kind": "alarm",
        "eventid": eid,
        "host": host,
        "severity": sev,
        "subject": f"[NOC alarm] {sev} on {host} ({eid})",
        "body": (f"New problem {eid} on {host} "
                 f"(severity {sev}). Check in Zabbix; "
                 f"incident thread: {eid}."),
    }


def decide(sweep_result: dict[str, Any],
           outbox_path: str | Path | None = None,
           min_severity: str = DEFAULT_MIN_SEVERITY,
           cooldown_s: float = DEFAULT_COOLDOWN_S,
           now: float | None = None) -> dict[str, Any]:
    """Apply the gates to a sweep result. Return alarms+digest.

    Cooldown persists between runs only if there is `outbox_path` (no mailbox
    means no place to remember); with `outbox_path=None` it only rules within
    the call.
    """
    ts = time.time() if now is None else now
    threshold = rank(min_severity)
    if threshold is None:
        raise ValueError(f"invalid threshold: {min_severity!r}")
    alarms, digest = [], []
    cpath = _cooldown_path(outbox_path)
    cooled = _load_cooldown(cpath) if any(
        sweep_result.get(k) for k in ("new",)) else {}
    dirty = False
    for p in sweep_result.get("new", []):
        r = rank(p.get("severity", ""))
        if r is None:
            digest.append({"kind": "unknown-severity", **p})
            continue
        if r < threshold:
            digest.append({"kind": "below-threshold", **p})
            continue
        last = cooled.get(p["eventid"])
        if last is not None and ts - last < cooldown_s:
            digest.append({"kind": "cooldown", **p})
            continue
        alarms.append(_alarm_record(p, ts))
        cooled[p["eventid"]] = ts
        dirty = True
    for p in sweep_result.get("recovered", []):
        digest.append({"kind": "recovered", **p})
    # RECURRENT: deliberate silence. Not even digest.
    if alarms and outbox_path is not None:
        out = Path(outbox_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(out):  # serializes with outbox pruning (C2)
            with out.open("a", encoding="utf-8") as fh:
                for a in alarms:
                    fh.write(json.dumps(a, ensure_ascii=False) + "\n")
    if dirty:
        _save_cooldown(cpath, cooled)
    return {"alarms": alarms, "digest": digest}
