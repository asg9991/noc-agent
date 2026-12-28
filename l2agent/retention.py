"""Retention and rotation of artifacts with client data (P9).

Every artifact with plaintext client data has bounded lifetime (the
2026-09-10 audit flagged its absence as debt):

- `audit.jsonl`: decision history. Pruned by age (default window 90 days)
  and rotated by size (5 MiB per file, 5 rotated kept).
- `outbox.jsonl` (+ `.cooldown.json`): transport, not history — shorter
  window (30 days).
- `watch.db`: `sweeps` (heartbeat) are pruned by age; `observations` only
  when they are `inactive`. Hard rule: an active observation is never
  deleted (otherwise the problem would ring again as NEW).

Symlinks are never followed: a symlink artifact (or an impostor named like a
rotated file) is excluded from pruning, rotation, the cap and opening the
DB, and is reported as `skipped_symlinks`; its target stays intact.

Rotating does not rewrite history: the rotated file stays sealed with its
full content; age pruning removes only what policy expired. Lines without a
parseable `ts` are kept (deleting what is not understood would lose audit).

Operational procedure and cron: docs/internal/runbook-operativo.md. Offsite
state backup: P14 in the backlog.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from l2agent.audit import (assert_chain_intact, file_lock,
                           log_decision, rechain_lines, split_record_lines)
from l2agent.notify import _cooldown_path, _load_cooldown, _save_cooldown

DEFAULT_AUDIT_DAYS = 90.0
DEFAULT_OUTBOX_DAYS = 30.0
DEFAULT_DB_DAYS = 90.0
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_KEEP_ROTATED = 5

# Names emitted by rotation: <basename>.<UTC stamp>[-N]. The pattern is
# derived from the log name so a custom-named --audit also manages its
# rotated files (blocker S5h of the P9 verification). The capture groups
# feed `_rotated_key`: cap order is by (stamp, n) with NUMERIC n —
# lexicographic order put Z-10 before Z-2 (C4).
def _rotated_re(name: str) -> re.Pattern[str]:
    return re.compile(re.escape(name) + r"\.(\d{8}T\d{6}Z)(?:-(\d+))?\Z")


def _rotated_key(match: re.Match[str]) -> tuple[str, int]:
    return (match.group(1), int(match.group(2) or 0))


def _cutoff(now: float, max_age_days: float) -> float:
    return now - max_age_days * 86400.0


def _parse_iso(value: Any) -> float | None:
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _audit_ts(raw: str) -> float | None:
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return _parse_iso(obj.get("ts")) if isinstance(obj, dict) else None


def _outbox_ts(raw: str) -> float | None:
    try:
        obj = json.loads(raw)
        return float(obj["ts"]) if isinstance(obj, dict) else None
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def _write_lines_atomic(path: Path, lines: list[str]) -> None:
    """Atomic write: mkstemp + os.replace (a crash does not truncate)."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name,
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("".join(line + "\n" for line in lines))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)  # atomic
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _prune_jsonl(path: Path, cutoff: float,
                 ts_of: Callable[[str], float | None],
                 rechain: bool = False,
                 lock: bool = True) -> tuple[int, int]:
    """Rewrite the file without expired lines. (kept, dropped).

    The read-filter-write cycle runs under `file_lock` (C2: a line appended
    mid-way is not lost) and the write is atomic via mkstemp+os.replace (a
    crash does not truncate history). `lock=False` when the caller already
    holds the lock for the log family.
    """
    if path.is_symlink():
        # Defense in depth: never read or rewrite through a symlink — its
        # target lives outside the managed scope.
        return 0, 0
    kept = dropped = 0
    out: list[str] = []

    def _work() -> None:
        nonlocal kept, dropped
        raw_lines = split_record_lines(path.read_text(encoding="utf-8"))
        for raw in raw_lines:
            ts = ts_of(raw)
            if ts is not None and ts < cutoff:
                dropped += 1
                continue
            kept += 1
            out.append(raw)
        if dropped:
            # A-1: validation runs over the COMPLETE pre-prune chain — gaps
            # created by pruning itself are legitimate; prior tampering
            # (fake hash / missing link) blocks re-hashing.
            if rechain:
                assert_chain_intact(raw_lines)
            new = rechain_lines(out) if rechain else out
            _write_lines_atomic(path, new)

    if lock:
        with file_lock(path):
            _work()
    else:
        _work()
    return kept, dropped


def prune_audit(path: str | Path, *,
                max_age_days: float = DEFAULT_AUDIT_DAYS,
                max_bytes: int = DEFAULT_MAX_BYTES,
                keep_rotated: int = DEFAULT_KEEP_ROTATED,
                now: float | None = None) -> dict[str, Any]:
    """Prune the audit log by age and rotate it by size."""
    ts_now = time.time() if now is None else now
    if keep_rotated < 1:
        # keep 0 would destroy everything not expired (including what was
        # just rotated): the minimum cap is 1 — the newly rotated file
        # always survives.
        raise ValueError("keep_rotated must be >= 1")
    if max_age_days < 0:
        # S3: a negative window would place the cutoff in the future and
        # delete everything current — the library protects just like the CLI.
        raise ValueError("max_age_days must be >= 0")
    cutoff = _cutoff(ts_now, max_age_days)
    p = Path(path)
    rotated_re = _rotated_re(p.name)
    kept = dropped = files_removed = 0
    # A symlink (live log or rotated-named) points to data outside the
    # managed scope: excluded from all sets and reported.
    skipped: set[str] = set()

    files: list[Path] = []
    if p.is_symlink():
        skipped.add(p.name)
    elif p.exists():
        files.append(p)
    if p.parent.exists():
        entries = sorted((f for f in p.parent.iterdir()
                          if rotated_re.match(f.name)),
                         key=lambda f: _rotated_key(rotated_re.match(f.name)))
        skipped.update(f.name for f in entries if f.is_symlink())
        files += [f for f in entries if not f.is_symlink()]
    rotated_name = None
    cap_removed: list[str] = []
    # One lock per log family (live + rotated): writers of the live log
    # serialize with the whole prune (C2) without per-rotated-file sidecars.
    # With no files to touch, not even the lock sidecar is created (pure
    # no-op: a run over an absent state writes nothing).
    has_work = bool(files) or any(rotated_re.match(f.name)
                                  for f in p.parent.iterdir()) \
        if p.parent.exists() else bool(files)
    if has_work:
        with file_lock(p):
            for f in files:
                k, d = _prune_jsonl(f, cutoff, _audit_ts, rechain=True,
                                    lock=False)
                kept += k
                dropped += d
                if f != p and not f.is_symlink() and f.stat().st_size == 0:
                    f.unlink()
                    files_removed += 1

            if (not p.is_symlink() and p.exists()
                    and p.stat().st_size > max_bytes):
                stamp = datetime.fromtimestamp(
                    ts_now, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                target = p.parent / f"{p.name}.{stamp}"
                n = 1
                # not even an orphan symlink is overwritten at the destination
                while target.exists() or target.is_symlink():
                    target = p.parent / f"{p.name}.{stamp}-{n}"
                    n += 1
                p.rename(target)
                rotated_name = target.name

            if p.parent.exists():
                rotated = sorted(
                    (f for f in p.parent.iterdir()
                     if rotated_re.match(f.name) and f.is_file()
                     and not f.is_symlink()),
                    key=lambda f: _rotated_key(rotated_re.match(f.name)))
                # Numeric (stamp, n) order: the first are the OLDEST. The
                # newly rotated file is the last (newest) and with keep>=1 it
                # always survives its own run (C4/C6) — except non-monotonic
                # clocks, and that is why the record does not name a
                # destroyed segment as live (R3).
                cap_removed: list[str] = []  # (reset on each run)
                for f in rotated[:max(0, len(rotated) - keep_rotated)]:
                    # lines of a file removed by the cap are no longer
                    # retained: the report reconciles with the final state
                    lines = len(split_record_lines(f.read_text(encoding="utf-8")))
                    kept -= lines
                    dropped += lines
                    f.unlink()
                    cap_removed.append(f.name)
                    files_removed += 1

    if dropped and not p.is_symlink():
        # Record of the authorized mutation (C3/R1): pruning re-anchors the
        # chain and documents it. Written ALWAYS when there were drops — also
        # when this same run rotated the live log (p no longer exists after
        # rename: log_decision recreates it) or when drops were only in
        # rotated files.
        rotated_live = (rotated_name
                        if rotated_name and rotated_name not in cap_removed
                        else None)  # R3: do not name destroyed segments
        log_decision(p, actor="retention", action="retention_prune",
                     channel="system", result="ok",
                     detail={"kept": kept, "dropped": dropped,
                             "files_removed": files_removed,
                             "rotated": rotated_live,
                             "cap_removed": cap_removed})

    return {"kept": kept, "dropped": dropped, "rotated": rotated_name,
            "files_removed": files_removed,
            "skipped_symlinks": sorted(skipped)}


def prune_outbox(path: str | Path, *,
                 max_age_days: float = DEFAULT_OUTBOX_DAYS,
                 max_bytes: int = DEFAULT_MAX_BYTES,
                 now: float | None = None) -> dict[str, Any]:
    """Prune the transport outbox and its cooldown state.

    Besides age, the queue is **bounded by size**: under flooding the oldest
    is dropped first (`overflow_dropped`) — the outbox is a queue, not a
    historical file; its natural limit is size, not rotation.
    """
    ts_now = time.time() if now is None else now
    if max_age_days < 0:
        raise ValueError("max_age_days must be >= 0")
    cutoff = _cutoff(ts_now, max_age_days)
    p = Path(path)
    # A symlink points outside the managed scope: never read or rewritten;
    # reported.
    skipped: set[str] = set()
    if p.is_symlink():
        skipped.add(p.name)
        kept, dropped = 0, 0
    else:
        kept, dropped = (0, 0) if not p.exists() else _prune_jsonl(
            p, cutoff, _outbox_ts)

    overflow_dropped = 0
    if not p.is_symlink() and p.exists() and p.stat().st_size > max_bytes:
        with file_lock(p):
            text = p.read_text(encoding="utf-8")
            lines = split_record_lines(text)
            # A4: never empty the queue — if a single line exceeds the cap it
            # is kept (losing the newest is worse than overflowing).
            while (len(lines) > 1
                   and len("".join(x + "\n" for x in lines)) > max_bytes):
                lines.pop(0)  # the queue is appended: first is oldest
                overflow_dropped += 1
            _write_lines_atomic(p, lines)

    cooldown_dropped = 0
    cpath = _cooldown_path(p)
    if cpath is not None and cpath.is_symlink():
        skipped.add(cpath.name)
    else:
        cooled = _load_cooldown(cpath)
        fresh = {k: v for k, v in cooled.items() if v >= cutoff}
        cooldown_dropped = len(cooled) - len(fresh)
        if cooldown_dropped:
            _save_cooldown(cpath, fresh)

    return {"kept": kept, "dropped": dropped,
            "cooldown_dropped": cooldown_dropped,
            "overflow_dropped": overflow_dropped,
            "skipped_symlinks": sorted(skipped)}


def prune_db(db_path: str | Path, *,
             max_age_days: float = DEFAULT_DB_DAYS,
             now: float | None = None) -> dict[str, Any]:
    """Prune old sweeps and old inactive observations from the watch DB.

    An `active` observation is never deleted: the baseline defines the
    NEW/RECURRENT taxonomy and deleting it would re-alarm live problems.
    """
    ts_now = time.time() if now is None else now
    if max_age_days < 0:
        raise ValueError("max_age_days must be >= 0")
    cutoff = _cutoff(ts_now, max_age_days)
    p = Path(db_path)
    if p.is_symlink():
        # sqlite3.connect would follow the symlink and run DELETE/VACUUM on
        # the target DB: excluded without opening and reported.
        return {"sweeps_dropped": 0, "observations_dropped": 0,
                "skipped_symlinks": [p.name]}
    if not p.exists():
        return {"sweeps_dropped": 0, "observations_dropped": 0,
                "skipped_symlinks": []}
    conn = sqlite3.connect(p)
    try:
        sweeps = conn.execute(
            "DELETE FROM sweeps WHERE ts < ?", (cutoff,)).rowcount
        obs = conn.execute(
            "DELETE FROM observations WHERE status = 'inactive'"
            " AND last_seen < ?", (cutoff,)).rowcount
        conn.commit()
        if sweeps or obs:
            conn.execute("VACUUM")
    finally:
        conn.close()
    return {"sweeps_dropped": sweeps, "observations_dropped": obs,
            "skipped_symlinks": []}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m l2agent.retention",
        description="Prune and rotate artifacts with client data (P9).")
    parser.add_argument("--audit", default="audit.jsonl",
                        help="audit JSONL log")
    parser.add_argument("--outbox", default="outbox.jsonl",
                        help="transport JSONL outbox")
    parser.add_argument("--db", default="watch.db",
                        help="watch SQLite baseline")
    parser.add_argument("--days", type=float, default=DEFAULT_AUDIT_DAYS,
                        help="audit retention window (days)")
    parser.add_argument("--outbox-days", type=float,
                        default=DEFAULT_OUTBOX_DAYS,
                        help="outbox retention window (days)")
    parser.add_argument("--db-days", type=float, default=DEFAULT_DB_DAYS,
                        help="DB retention window (days)")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES,
                        help="size that triggers audit rotation")
    parser.add_argument("--outbox-max-bytes", type=int,
                        default=DEFAULT_MAX_BYTES,
                        help="maximum outbox size (bounded queue)")
    parser.add_argument("--keep", type=int, default=DEFAULT_KEEP_ROTATED,
                        help="rotated files kept")
    parser.add_argument("--now", type=float, default=None,
                        help="reference epoch (tests or deterministic cron)")
    args = parser.parse_args(argv)
    for flag, val in (("--days", args.days), ("--outbox-days", args.outbox_days),
                      ("--db-days", args.db_days), ("--max-bytes", args.max_bytes),
                      ("--outbox-max-bytes", args.outbox_max_bytes),
                      ("--keep", args.keep)):
        if val < 0:
            parser.error(f"{flag} cannot be negative")
    if args.keep < 1:
        parser.error("--keep must be >= 1 (the freshly rotated file always "
                     "survives its own run)")
    # S4: each artifact is processed in isolation — a corrupt one does not
    # skip the others nor swallow the report (maintenance evidence is law).
    def _run(label: str, fn) -> dict[str, Any]:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 — the report rules
            return {"error": f"{type(exc).__name__}: {exc}"}

    report = {
        "audit": _run("audit", lambda: prune_audit(
            args.audit, max_age_days=args.days,
            max_bytes=args.max_bytes, keep_rotated=args.keep,
            now=args.now)),
        "outbox": _run("outbox", lambda: prune_outbox(
            args.outbox, max_age_days=args.outbox_days,
            max_bytes=args.outbox_max_bytes, now=args.now)),
        "db": _run("db", lambda: prune_db(
            args.db, max_age_days=args.db_days, now=args.now)),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if any("error" in v for v in report.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
