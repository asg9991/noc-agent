"""House 3 rules: what is forbidden in writing and the write brake.

Three pieces, in order of use by the loop (T4):

- classify(): is this tool allowed? If not, does it look like a write or is
  it unknown?
- denied(): records the denial in the audit (T1) and notifies the hook.
- require_confirmation(): brake for future writes. Today everything arrives
  unconfirmed and is stopped; once the human modal exists, confirmed=True
  lets it through and audits WHO authorized it.

The forbidden list is NOT duplicated here: it references mcp/catalog.py
(single source). The alarm hook never opens the brake: if the hook breaks,
the denial still stands (fail-closed).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from mcp import catalog
from mcp.catalog import is_allowed

from l2agent.audit import log_decision

# Single source of the forbidden list: the same tuple the catalog validates.
_WRITE_MARKERS = catalog._WRITE_MARKERS

WRITE_ATTEMPT = "write_attempt"
UNKNOWN_TOOL = "unknown_tool"

DeniedHook = Callable[[dict[str, Any]], None] | None


def classify(name: Any) -> str | None:
    """None if curated; otherwise 'write_attempt' or 'unknown_tool'."""
    if is_allowed(name):
        return None
    lowered = name.lower() if isinstance(name, str) else ""
    if lowered == "raw_api_call" or any(m in lowered for m in _WRITE_MARKERS):
        return WRITE_ATTEMPT
    return UNKNOWN_TOOL


def _notify(hook: DeniedHook, record: dict[str, Any]) -> None:
    if hook is None:
        return
    try:
        hook(record)
    except Exception:
        pass  # fail-closed: a broken alarm never opens the brake


def denied(
    name: str,
    *,
    actor: str,
    channel: str,
    audit_path: str | Path,
    reason: str | None = None,
    on_denied: DeniedHook = None,
) -> dict[str, Any]:
    """Record a denial (result='denied'), notify the hook and return it."""
    record = log_decision(
        audit_path,
        actor=actor,
        action=name,
        channel=channel,
        result="denied",
        detail={"reason": reason or classify(name) or "manual"},
    )
    _notify(on_denied, record)
    return record


def require_confirmation(
    action: str,
    *,
    confirmed: bool = False,
    actor: str = "l2",
    channel: str = "lab",
    audit_path: str | Path,
    on_denied: DeniedHook = None,
) -> bool:
    """Write brake. Without confirmation: records, notifies and raises.

    With confirmed=True (future human modal): lets it through and audits the
    authorization. Every write authorization is recorded: who, what, when.
    No exceptions.
    """
    if confirmed:
        log_decision(
            audit_path,
            actor=actor,
            action=action,
            channel=channel,
            result="confirmed",
            detail={},
        )
        return True
    denied(action, actor=actor, channel=channel, audit_path=audit_path, on_denied=on_denied)
    raise PermissionError(f"Write {action!r} requires explicit confirmation")
