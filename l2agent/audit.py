"""L2 agent decision log (architecture §2: full audit).

Every loop decision is one JSON line: who asked what, when, from which
channel and with what result. Append-only: it is appended, never rewritten.
Each line is also chained to the previous one (`prev_hash` / `entry_hash`,
light hash-chain): modifying, deleting or inserting a past line breaks the
chain and `--verify` detects it. Without a log there is no agent: only a
black box.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


@contextmanager
def file_lock(path: str | Path) -> Iterator[None]:
    """Cooperative per-file lock (sidecar `<path>.lock`, exclusive flock).

    Used by writers (`log_decision`, outbox) and pruning/rotation to
    serialize the read-modify-write cycle: without it, a line appended during
    pruning is lost in the rewrite. The lock lives in a sidecar because the
    rewrite replaces the data file's inode.
    """
    lock_path = Path(str(path) + ".lock")
    # O_NOFOLLOW (R2): a symlink planted in the sidecar is never followed —
    # failing is better than writing outside the managed scope.
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def split_record_lines(text: str) -> list[str]:
    """Split JSONL only on "\\n" (S2/A3): `str.splitlines()` also cuts on
    U+2028/U+2029/U+0085 and would split legitimate records in two — which
    `verify_audit` would read as tampering and `routing_report` would lose."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # trailing newline
    return lines


def _canonical(record: dict[str, Any]) -> bytes:
    """Canonical form of a line for hashing (without its own entry_hash)."""
    payload = {k: v for k, v in record.items() if k != "entry_hash"}
    return json.dumps(payload, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def _entry_hash(record: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(record)).hexdigest()


def _tail_hash(p: Path) -> str:
    """entry_hash of the last line ("" if none or the line is legacy)."""
    try:
        last = ""
        with p.open(encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    last = line
        if not last:
            return ""
        record = json.loads(last)
        if isinstance(record, dict):
            return str(record.get("entry_hash", ""))
        return ""
    except (OSError, json.JSONDecodeError):
        return ""


def log_decision(
    path: str | Path,
    *,
    actor: str,
    action: str,
    channel: str,
    result: str,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a decision to the JSONL log and return the written record.

    The line is chained to the previous one (light hash-chain). Assumes a
    single writing process (the L2 loop); the file lock protects against the
    race between threads of the same process.
    """
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),  # when, UTC, ISO-8601
        "actor": actor,  # who (channel user or technician)
        "action": action,  # what (tool used or decision made)
        "channel": channel,  # from where (lab, mail, discord...)
        "result": result,  # short result: ok | error | denied...
        "detail": detail or {},  # rest: parameters, reason, counts
    }
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(p):  # serializes with pruning and other writers
        fd = os.open(p, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.fchmod(fd, 0o600)  # strict permissions (P25), legacy too
            record["prev_hash"] = _tail_hash(p)
            record["entry_hash"] = _entry_hash(record)
            os.write(fd, (json.dumps(record, ensure_ascii=False) + "\n")
                     .encode("utf-8"))
        finally:
            os.close(fd)
    return record


def assert_chain_intact(lines: list[str]) -> None:
    """A-1: validate the COMPLETE pre-prune chain and fail on tampering.

    The legitimate/tampered discriminator is the chain BEFORE pruning: a
    healthy file validates in full (gaps created by pruning itself do not
    count). Fails on tampered content (entry_hash != recompute) or a missing
    link (deletion or reorder). Junk/legacy lines do not count — they are not
    chainable; verify_audit still flags them.
    """
    prev = ""
    for raw in lines:
        if not raw.strip():
            continue  # A-2: verify_audit skips it without resetting the anchor
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue  # junk: kept, not laundered
        if isinstance(record, dict) and "entry_hash" in record:
            if record.get("entry_hash") != _entry_hash(record):
                raise ValueError(
                    "broken chain (tampered content): retention refuses to "
                    "re-hash — investigate with --verify")
            if record.get("prev_hash") != prev:
                raise ValueError(
                    "broken chain (missing link: deleted or reordered): "
                    "retention refuses to re-hash — investigate with --verify")
            prev = str(record["entry_hash"])
        else:
            prev = ""


def rechain_lines(lines: list[str]) -> list[str]:
    """Re-anchor the integrity chain over the retained lines.

    Authorized migration (retention deletes lines and the next link would be
    broken). Tampering validation happens beforehand in
    `assert_chain_intact` (on the complete pre-prune chain) — here it only
    re-anchors. Junk/legacy lines are kept as-is.
    """
    out: list[str] = []
    prev = ""
    for raw in lines:
        if not raw.strip():
            out.append(raw)  # A-2: verify_audit skips it without resetting the
            continue         # anchor — same semantics here
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            out.append(raw)  # junk: kept, verify still flags it
            continue
        if isinstance(record, dict) and "entry_hash" in record:
            record["prev_hash"] = prev
            record["entry_hash"] = _entry_hash(record)
            prev = str(record["entry_hash"])
            out.append(json.dumps(record, ensure_ascii=False))
        else:
            out.append(raw)
            prev = ""
    return out


def verify_audit(path: str | Path) -> dict[str, Any]:
    """Verify the integrity chain of the log.

    Returns {"ok", "sealed", "unsealed", "broken_line"}: `ok` is False if
    there is a modified, deleted or inserted line (the first problematic one
    goes in `broken_line`, 1-based). Unsealed lines are only accepted as a
    legacy prefix: an unsealed one after a sealed one is injection.
    """
    result: dict[str, Any] = {"ok": True, "sealed": 0, "unsealed": 0,
                              "broken_line": None}
    p = Path(path)
    if not p.exists():
        return result
    expected_prev = ""
    sealed_seen = False
    for n, raw in enumerate(split_record_lines(
            p.read_text(encoding="utf-8")), 1):
        if not raw.strip():
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            result.update(ok=False, broken_line=n)
            return result
        if not isinstance(record, dict):
            result.update(ok=False, broken_line=n)  # corrupt/injected line
            return result
        if "entry_hash" not in record:
            if sealed_seen:
                result.update(ok=False, broken_line=n)  # injection
                return result
            result["unsealed"] += 1
            expected_prev = ""
            continue
        if (record.get("prev_hash") != expected_prev
                or record.get("entry_hash") != _entry_hash(record)):
            result.update(ok=False, broken_line=n)
            return result
        expected_prev = str(record["entry_hash"])
        result["sealed"] += 1
        sealed_seen = True
    return result


def seal_audit(path: str | Path) -> dict[str, Any]:
    """Seal the history: chains each line with the previous and hashes it.

    Migration for legacy files (lines without integrity). Refuses if the
    already sealed chain is broken: sealing would cover up tampering.
    Rewrites atomically preserving all content.
    """
    p = Path(path)
    v = verify_audit(p)
    if not v["ok"]:
        raise ValueError(
            f"broken chain at line {v['broken_line']}: sealing would cover up "
            "tampering — investigate before continuing")
    if not p.exists() or v["sealed"] == 0 and v["unsealed"] == 0:
        return v
    lines = [x for x in split_record_lines(p.read_text(encoding="utf-8"))
             if x.strip()]
    sealed: list[str] = []
    prev = ""
    for raw in lines:
        record = json.loads(raw)
        record["prev_hash"] = prev
        record["entry_hash"] = _entry_hash(record)
        prev = str(record["entry_hash"])
        sealed.append(json.dumps(record, ensure_ascii=False))
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("".join(x + "\n" for x in sealed))
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)  # atomic
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return verify_audit(p)


def routing_report(path: str | Path, *,
                   since: str | None = None) -> dict[str, Any]:
    """Distribution of routing decisions (architecture §5).

    Aggregates the log's `action="route"` traces by level (L0/L1/L2),
    handler and actor — input for the monthly cost report: how much traffic
    each cheap level resolved before falling to L2.

    `since` filters by ISO date (prefix of the record's `ts`), e.g.
    "2026-11-01" for the current month.
    """
    levels: dict[str, int] = {}
    handlers: dict[str, int] = {}
    actors: dict[str, int] = {}
    total = 0
    p = Path(path)
    if not p.exists():
        return {"total": 0, "levels": {}, "handlers": {}, "actors": {}}
    for raw in split_record_lines(p.read_text(encoding="utf-8")):
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict) or record.get("action") != "route":
            continue
        ts = str(record.get("ts", ""))
        if since and ts < since:
            continue
        total += 1
        level = str(record.get("result", "?"))
        levels[level] = levels.get(level, 0) + 1
        detail = record.get("detail") or {}
        handler = str(detail.get("handler", "?")) if isinstance(
            detail, dict) else "?"
        handlers[handler] = handlers.get(handler, 0) + 1
        actor = str(record.get("actor", "?"))
        actors[actor] = actors.get(actor, 0) + 1
    return {"total": total, "levels": levels,
            "handlers": handlers, "actors": actors}


def main(argv: list[str] | None = None) -> int:
    """CLI: per-level report (default), --verify or --seal on the log."""
    import argparse
    parser = argparse.ArgumentParser(
        prog="python -m l2agent.audit",
        description="L2 agent audit: per-level report (§5) or "
                    "integrity (P25).")
    parser.add_argument("path", help="decisions JSONL log")
    parser.add_argument("--since", default=None,
                        help="minimum ISO date (e.g. 2026-11-01)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--verify", action="store_true",
                      help="verify the integrity chain; exit 0 intact,"
                           " 2 unsealed, 1 tampered")
    mode.add_argument("--seal", action="store_true",
                      help="seal legacy history (refuses if the chain is "
                           "broken)")
    args = parser.parse_args(argv)
    if args.since and (args.verify or args.seal):
        import sys
        print("error: --since only applies to the per-level report",
              file=sys.stderr)
        return 1
    if args.verify:
        result = verify_audit(args.path)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if not result["ok"]:
            return 1
        return 2 if result["unsealed"] else 0
    if args.seal:
        try:
            result = seal_audit(args.path)
        except ValueError as exc:
            print(f"seal rejected: {exc}")
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps(routing_report(args.path, since=args.since),
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
