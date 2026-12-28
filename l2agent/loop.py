"""L2 agent workflow: the loop observes -> thinks -> acts -> verifies.

The pattern is old and proven; only who thinks inside changes:

- ReAct (2022, LLM agents): Thought -> Action -> Observation, repeat.
- OODA (Boyd, aviation): Observe -> Orient -> Decide -> Act, repeat.
- Classic control (the thermostat): sensor -> comparator -> actuator, repeat.
- Your architecture §1: Monitor -> Notify -> Understand -> Assist -> Act.

Here "orient/decide" is filled by a model (injected as a callable: in lab a
scripted fake, in production the LLM). The rest is deterministic and
testable.

Three structural rules, no exceptions:

1. Iteration cap: every loop terminates (cost + blast radius bounded).
2. Anti-repetition: same action twice = stuck, it stops.
3. Anti-hallucination by construction: observations ONLY come from run()
   (real tool data); the model never generates an observation. If there is no
   data, the model sees it and says so.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from l2agent.audit import log_decision
from l2agent.errors import classify, result_for
from l2agent.guardrails import DeniedHook, classify as classify_tool, denied
from l2agent.tools import ToolClient, run as run_tool

MAX_ITERS = 5  # max turns per goal (termination + bounded cost)


class Model(Protocol):
    def decide(self, goal: str, history: list[dict[str, Any]]) -> dict[str, Any]:
        """Return {'thought': str, 'action': {'tool', 'args'} | None,
        'answer': str | None}. With an action it runs; with an answer it closes."""
        ...


def run_loop(
    goal: str,
    *,
    model: Model,
    client: ToolClient,
    actor: str = "l2",
    channel: str = "lab",
    audit_path: str,
    max_iters: int = MAX_ITERS,
    on_denied: DeniedHook = None,
) -> str:
    """Run the loop until an answer, the cap or stagnation. Returns text."""
    history: list[dict[str, Any]] = []
    seen: set[str] = set()

    # Lazy handshake: if the client knows how to initialize a session (real
    # MCP), it connects by itself. Test fakes do not have it and nothing
    # happens to them. If the handshake fails, it is classified like any
    # error: before, a 401 here crashed the loop without leaving an audit trace.
    init = getattr(client, "initialize", None)
    if callable(init):
        try:
            init()
        except Exception as exc:
            result = result_for(classify(exc))
            log_decision(audit_path, actor=actor, action="hub_handshake",
                         channel=channel, result=result,
                         detail={"error": str(exc)[:300], "error_kind": result})
            if result == "error_auth":
                return ("stopped with alarm: the hub rejected the credential "
                        "during the handshake (401/403 or invalid bearer); "
                        "rotate the token, don't retry blindly.")
            return f"stopped: no session with the hub ({result}): {str(exc)[:200]}"

    for _ in range(max_iters):
        try:
            step = model.decide(goal, history)
        except Exception as exc:
            # The model also has a credential (API key) and the network also
            # goes down: before, this crashed the loop without an audit trace.
            result = result_for(classify(exc))
            log_decision(audit_path, actor=actor, action="model_decide",
                         channel=channel, result=result,
                         detail={"error": str(exc)[:300], "error_kind": result})
            if result == "error_auth":
                return ("stopped with alarm: the model credential failed "
                        "(401/403 or invalid key); check the API key, "
                        "don't retry blindly.")
            return f"stopped: the model failed ({result}): {str(exc)[:200]}"
        thought = step.get("thought", "")
        action = step.get("action")
        if action is None:
            answer = step.get("answer") or "stopped: the model closed without a decision."
            usage = getattr(model, "usage_total", None) or {}
            log_decision(audit_path, actor=actor, action="final_response",
                         channel=channel, result="ok",
                         detail={"answer": answer[:500], "usage": usage})
            return answer
        tool = action.get("tool", "")
        args = action.get("args") or {}
        key = tool + ":" + json.dumps(args, sort_keys=True)
        if key in seen:
            return (
                f"stopped: the model is repeating action {tool} "
                "with the same parameters (possible loop)."
            )
        seen.add(key)
        reason = classify_tool(tool)
        if reason is not None:
            denied(tool, actor=actor, channel=channel, audit_path=audit_path,
                   reason=reason, on_denied=on_denied)
            observation = (
                f"denied ({reason}): tool {tool!r} is not allowed."
            )
            result = "denied"
        else:
            observation = run_tool(client, tool, args)
            if observation.startswith("error_auth:"):
                result = "error_auth"
                observation += (" (alarm: hub credential invalid or expired; "
                                "notify the operator, don't retry blindly.)")
            elif observation.startswith("error_transient:"):
                result = "error_transient"
            else:
                result = "error" if observation.startswith("error:") else "ok"
        detail: dict[str, Any] = {"args": args, "observation": observation[:500]}
        if result != "ok":
            detail["error_kind"] = result
        log_decision(audit_path, actor=actor, action=tool, channel=channel,
                     result=result, detail=detail)
        history.append({"thought": thought, "action": action,
                        "observation": observation})

    last = history[-1]["observation"][:200] if history else "no observations"
    return f"stopped at the {max_iters} iteration cap; last observation: {last}"
