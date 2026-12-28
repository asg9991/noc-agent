"""L2 agent entrypoint: House 3 in one process.

Usage:
  python -m l2agent.main "any alerts?" [--role operator] [--audit audit.jsonl]
  python -m l2agent.main --list-tools [--role technician]

Everything via env, nothing in argv or in the image:
  MCP_URL (default: lab hub), MCP_BEARER or /tmp/.mcp_bearer (600),
  LLM_BASE_URL (default: local Ollama), LLM_MODEL (required to run),
  LLM_API_KEY (optional, cloud only), LLM_MIN_INTERVAL_S (optional: proactive
  pacing between requests, e.g. 2 for the free tier; default 0 = off).
"""

from __future__ import annotations

import argparse
import os
import pwd
import sys

from agent.mcp_client import DEFAULT_MCP_URL, MCPClient
from l2agent.audit import log_decision
from l2agent.loop import MAX_ITERS, run_loop
from l2agent.model import DEFAULT_BASE_URL, ChatModel
from l2agent.tools import list_available


def _kernel_user() -> str | None:
    """Identity of the process's real owner (kernel), not a spoofable env.

    `$USER` is only a variable: `USER=intruder ./something` fakes it. The
    kernel authenticates the uid; with that the default actor can no longer
    be faked (P11). None if the uid is not in passwd (minimal containers).
    """
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return None


def build_client_from_env() -> MCPClient:
    return MCPClient(url=os.getenv("MCP_URL", DEFAULT_MCP_URL))


def _min_interval() -> float:
    raw = os.getenv("LLM_MIN_INTERVAL_S", "0")
    try:
        return float(raw)
    except ValueError:
        print(f"LLM_MIN_INTERVAL_S must be a number of seconds "
              f"(got: {raw!r})", file=sys.stderr)
        raise SystemExit(2)


def build_model_from_env(role: str) -> ChatModel:
    name = os.getenv("LLM_MODEL", "").strip()
    if not name:
        print(
            "Missing LLM_MODEL: the operator chooses the brain via env "
            "(e.g. LLM_MODEL=qwen3:8b with local Ollama).",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return ChatModel(
        base_url=os.getenv("LLM_BASE_URL", DEFAULT_BASE_URL),
        model=name,
        api_key=os.getenv("LLM_API_KEY", ""),
        role=role,
        min_interval_s=_min_interval(),
    )


def main(argv: list[str] | None = None, *,
         client: MCPClient | None = None,
         model: ChatModel | None = None) -> int:
    parser = argparse.ArgumentParser(description="noc-agent local L2 agent")
    parser.add_argument("goal", nargs="?", help="goal in natural language")
    parser.add_argument("--role", default="operator",
                        help="curated catalog role (operator|technician)")
    parser.add_argument("--audit", default="audit.jsonl",
                        help="path to the decisions JSONL log")
    parser.add_argument("--actor", default=None,
                        help="who is asking (audit identity, "
                             "architecture §7); default: NOC_ACTOR or the "
                             "kernel user (never $USER, spoofable)")
    parser.add_argument("--max-iters", type=int, default=MAX_ITERS)
    parser.add_argument("--list-tools", action="store_true",
                        help="show the curated menu and exit (no network, no model)")
    args = parser.parse_args(argv)
    if args.list_tools:
        print("\n".join(list_available(args.role)))
        return 0
    if not args.goal:
        parser.error("missing goal (or use --list-tools)")
    # Identity chain with recorded SOURCE (B-6): self-declared (--actor/
    # NOC_ACTOR) stays distinguishable from authenticated (kernel).
    if args.actor:
        actor, actor_source = args.actor, "cli"
    elif os.getenv("NOC_ACTOR", "").strip():
        actor, actor_source = os.getenv("NOC_ACTOR").strip(), "env"
    elif _kernel_user():
        actor, actor_source = _kernel_user(), "kernel"
    else:
        actor, actor_source = "cli", "fallback"
    # The trace is written BEFORE building the model/client (B-5): a failed
    # L2 attempt due to configuration is also a routing decision and must
    # stay in the audit (same as handle_l2).
    log_decision(
        args.audit, actor=actor, action="route", channel="lab",
        result="L2",
        detail={"handler": "run_loop", "text": args.goal[:200],
                "actor_source": actor_source},
    )
    the_client = client if client is not None else build_client_from_env()
    the_model = model if model is not None else build_model_from_env(args.role)
    print(run_loop(args.goal, model=the_model, client=the_client,
                   actor=actor, audit_path=args.audit,
                   max_iters=args.max_iters))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
