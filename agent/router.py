"""L0/L1/L2 router per cost doctrine (docs/architecture.md).

L0: exact rules (0 tokens) -> direct handlers.
L1: simple keyword classifier -> SAME L0 handler.
L2: local l2agent (loop + curated catalog); without LLM_MODEL configured
    it warns instead of breaking.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Protocol

from l2agent.audit import log_decision
from l2agent.guardrails import DeniedHook
from l2agent.loop import run_loop
from l2agent.main import build_client_from_env, build_model_from_env
from l2agent.model import ChatModel
from l2agent.tools import ToolClient


class ZabbixReader(Protocol):
    def get_version(self) -> str: ...
    def get_problems(self, limit: int = ...) -> list[dict[str, Any]]: ...
    def get_hosts(self, limit: int = ...) -> list[dict[str, Any]]: ...


L2_NO_MODEL = (
    "L2 needs a brain: set LLM_MODEL (and optionally LLM_BASE_URL) "
    "and retry. Without a model there is no agent, only a stub."
)


def _count(items: list, limit: int) -> str:
    """If the fetch reached the limit, the number is a SAMPLE, not the total."""
    return f"{len(items)}+" if len(items) >= limit else str(len(items))


def handle_estado(client: ZabbixReader) -> str:
    version = client.get_version()
    problems = client.get_problems(limit=100)
    hosts = client.get_hosts(limit=100)
    return (
        f"Zabbix {version} | hosts: {_count(hosts, 100)} | "
        f"active problems: {_count(problems, 100)}"
    )


def handle_ack(client: ZabbixReader) -> str:
    problems = client.get_problems(limit=5)
    if not problems:
        return "No active problems to ack."
    names = "; ".join(p.get("name", "?") for p in problems[:5])
    return (
        f"There are {_count(problems, 5)} recent problem(s). "
        f"Manual ACK required via Zabbix UI. E.g.: {names}"
    )


def handle_l2(
    text: str,
    *,
    model: ChatModel | None = None,
    client: ToolClient | None = None,
    role: str = "operator",
    audit_path: str = "audit.jsonl",
    on_denied: DeniedHook = None,
    actor: str = "",
    channel: str = "",
) -> str:
    """Real L2: the goal runs through the loop with the curated catalog.

    Without injection (production/CLI): model and client come from env.
    Without LLM_MODEL it does not break: it says what is missing. In tests
    fakes are injected. `actor`/`channel` are the real origin identity
    (architecture §7): they reach run_loop and stay in every audit record.
    They are mandatory: fabricating an identity by default falsifies the
    audit (B-7).
    """
    if not actor or not channel:
        raise TypeError("actor and channel are required: identity comes from "
                        "the authenticated channel, never from a default")
    log_decision(
        audit_path, actor=actor, action="route", channel=channel,
        result="L2",
        detail={"handler": "run_loop", "text": text[:200]},
    )
    try:
        the_model = model if model is not None else build_model_from_env(role)
        the_client = client if client is not None else build_client_from_env()
    except SystemExit:
        return L2_NO_MODEL
    return run_loop(
        text, model=the_model, client=the_client,
        actor=actor, channel=channel,
        audit_path=audit_path, on_denied=on_denied,
    )


Handler = Callable[[ZabbixReader], str]

# L0: exact commands (normalized: strip + lower).
L0_EXACT: dict[str, Handler] = {
    "estado": handle_estado,
    "ack": handle_ack,
}

# L1: keywords -> L0 handler (same handler, no LLM). Matching is by WHOLE
# WORD without accents (accented variants normalize and match), never by
# substring: "backup" does not contain "ack" nor "station" contain "estado".
_ACENTOS = str.maketrans("áéíóúüñÁÉÍÓÚÜÑ", "aeiouunAEIOUUN")


def _words(text: str) -> set[str]:
    """Lowercase words, without accents or punctuation."""
    limpio = text.translate(_ACENTOS).lower()
    return set(re.findall(r"[a-z0-9]+", limpio))


L1_KEYWORDS: list[tuple[frozenset[str], Handler]] = [
    (frozenset({"problema", "problemas", "alerta", "alertas", "ack"}), handle_ack),
    (frozenset({"estado", "version", "versions", "versiones",
                "host", "hosts", "salud"}), handle_estado),
]

# Status queries that do not name the word "estado":
# "how is zabbix doing?", "how are the servers doing?".
_ESTADO_RE = re.compile(r"\bcomo esta(?:s|n)?\b")


def route_l0(text: str) -> Handler | None:
    return L0_EXACT.get(text.strip().lower())


def classify_l1(text: str) -> Handler | None:
    words = _words(text)
    matches = [(k, h) for k, h in L1_KEYWORDS if words & k]
    if matches:
        # Tie between families ("status of the problems" matches both):
        # DECLARED priority toward the status summary — the safe generic
        # answer; the ACK guide is instructional (A-4).
        for _keywords, handler in matches:
            if handler is handle_estado:
                return handler
        return matches[0][1]
    if _ESTADO_RE.search(text.translate(_ACENTOS).lower()):
        return handle_estado
    return None


def route(text: str, client: ZabbixReader,
          actor: str = "", channel: str = "",
          role: str = "operator", on_denied: DeniedHook = None,
          audit_path: str = "audit.jsonl") -> tuple[str, str]:
    """Return (level, answer). Levels: L0 | L1 | L2.

    `actor`/`channel` identify the real origin (channel user) and are
    propagated to the audit. Every routing decision is recorded with its
    level (architecture §5 -> monthly level distribution report); the L2
    decision is recorded by `handle_l2` (so it also covers direct callers).
    """
    if not actor or not channel:
        raise TypeError("actor and channel are required: identity comes from "
                        "the authenticated channel, never from a default")
    handler = route_l0(text)
    if handler is not None:
        _log_route(audit_path, actor, channel, "L0", handler.__name__, text)
        return ("L0", handler(client))
    handler = classify_l1(text)
    if handler is not None:
        _log_route(audit_path, actor, channel, "L1", handler.__name__, text)
        return ("L1", handler(client))
    return ("L2", handle_l2(text, actor=actor, channel=channel,
                            role=role, on_denied=on_denied,
                            audit_path=audit_path))


def _log_route(audit_path: str, actor: str, channel: str,
               level: str, handler_name: str, text: str) -> None:
    log_decision(
        audit_path, actor=actor, action="route", channel=channel,
        result=level,
        detail={"handler": handler_name, "text": text[:200]},
    )
