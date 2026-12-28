"""Hands of the L2 agent: narrow surface over the MCP hub.

The loop never calls MCPClient directly: it goes through here. Three
guarantees:

1. Curated tools only: the mcp_client gate (PermissionError) stops the rest
   before touching the network. Denied calls propagate loudly: it is a
   programming error or a prompt leak, it must be visible.
2. Compacted output with a limit always (token doctrine, lever #2):
   lists are truncated and report what was left out.
3. Transport errors normalized to text: the loop reasons over strings,
   not exceptions. Transient failures (hub down) are reported, not fatal.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from mcp.catalog import tools_for

from l2agent.errors import classify, result_for

MAX_RESULTS = 50  # hard limit per call; the loop may request fewer
MAX_CHARS = 4000  # ceiling of text returned per call (tokens)


class ToolClient(Protocol):
    def call_tool(self, name: str, args: dict[str, Any] | None = ...) -> Any: ...


def list_available(role: str) -> list[str]:
    """Curated names for a role ('operator' | 'technician'). No schemas."""
    return tools_for(role)


def run(
    client: ToolClient, name: str, args: dict[str, Any] | None = None, *, limit: int = MAX_RESULTS
) -> str:
    """Run a curated tool and return compact text for the loop."""
    try:
        result = client.call_tool(name, dict(args or {}))
    except PermissionError:
        raise  # the gate speaks loudly: not normalized or hidden
    except Exception as exc:
        # The class travels in the prefix: the loop reads it without parsing text.
        # Unclassified errors keep "error:" (old contract intact).
        return f"{result_for(classify(exc))}: {exc}"
    if isinstance(result, list) and len(result) > limit:
        shown = result[:limit]
        rest = len(result) - limit
        return (
            json.dumps(shown, ensure_ascii=False)
            + f"\n…({rest} more left out: request with filters or a smaller limit)"
        )
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    if len(text) > MAX_CHARS:
        return (text[:MAX_CHARS]
                + f"\n…({len(text) - MAX_CHARS} characters left out: output truncated)")
    return text
