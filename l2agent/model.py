"""Pluggable L2 brain: speaks OpenAI-compatible over httpx.

The operator chooses the provider via env (local Ollama, cloud, whatever):
LLM_BASE_URL, LLM_MODEL, optional LLM_API_KEY. No new SDK: httpx is already a
repo dependency. The day you change providers, you change env, not code
(doctrine: configuration, not refactoring).

The model decides in JSON: {"thought": ..., "action": {"tool", "args"} | null,
"answer": ... | null}. temperature=0: here we decide, we do not create.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable

import httpx

from mcp.catalog import load_catalog

DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"  # local Ollama, OpenAI-compatible endpoint

# Families that speak native tool dialect (tool_calls channel instead of
# JSON-in-text). The gateway rejects them with 400 unless `tools` is sent
# (seen live with gpt-oss-20b: "tool choice is none, but model called
# a tool"). Opt-in by name; explicit override in the constructor.
NATIVE_TOOL_MODELS = ("gpt-oss",)

# Reasoning consumes completion budget: native models request a higher cap.
NATIVE_MAX_TOKENS = 2048

# Retry on 429: the free tier throttles, it does not fail (probe #50 confirmed).
# The `retry-after` header rules; without it, growing bounded backoff.
MAX_RETRIES = 2
DEFAULT_BACKOFF_S = 2.0
MAX_BACKOFF_S = 60.0


def _backoff_s(resp: httpx.Response, attempt: int) -> float:
    """Wait before retrying: `retry-after` if present, otherwise growing backoff."""
    try:
        wait = float(resp.headers.get("retry-after", ""))
    except ValueError:
        wait = DEFAULT_BACKOFF_S * (attempt + 1)
    return max(0.0, min(wait, MAX_BACKOFF_S))


def _menu(role: str) -> str:
    """The menu the model sees: names + why, no schemas (tokens)."""
    entries = load_catalog()["roles"][role]
    return "\n".join(f"- {e['name']}: {e.get('why', '')}" for e in entries)


def system_prompt(role: str) -> str:
    return (
        "You are the decision engine of a read-only NOC agent. "
        "Respond ONLY with JSON: "
        '{"thought": "...", "action": {"tool": "...", "args": {...}} or null, '
        '"answer": "..." or null}. '
        "With an action you request ONE tool; with an answer you close. "
        "Answer only with data from the observations; if there is no data, say so.\n"
        f"Available tools:\n{_menu(role)}"
    )


def native_system_prompt(role: str) -> str:
    """Variant for tool-native models: tools travel in `tools`, not in text.
    JSON-in-text gets in the way here (the gateway rejects it)."""
    return (
        "You are the decision engine of a read-only NOC agent. "
        "You request data with native tools (ONE per turn); when you have "
        "what you need, you close by answering in plain, direct text. "
        "Answer only with data from the observations; if there is no data, say so."
    )


def native_tools_payload(role: str) -> list[dict[str, Any]]:
    """Curated catalog in OpenAI function-calling format.

    No per-tool schemas (the catalog has none): generic object.
    The real gate remains tools.run + allowlist on our side.
    """
    return [
        {"type": "function",
         "function": {"name": e["name"],
                      "description": e.get("why") or e["name"],
                      "parameters": {"type": "object", "properties": {}}}}
        for e in load_catalog()["roles"][role]
    ]


def parse_step(text: str) -> dict[str, Any]:
    """Extract the JSON step tolerating markdown fences. Anything else: ValueError."""
    t = text.strip()
    if t.startswith("```"):
        t = "\n".join(t.split("\n")[1:])
        if t.rstrip().endswith("```"):
            t = t.rstrip()[: -len("```")]
    try:
        step = json.loads(t.strip())
    except json.JSONDecodeError:
        raise ValueError(f"model did not return JSON: {text[:200]}")
    if not isinstance(step, dict) or "action" not in step:
        raise ValueError(f"step missing 'action': {text[:200]}")
    return step


def render_history(history: list[dict[str, Any]], keep: int = 6) -> str:
    """Last turns in plain text for the prompt (short memory)."""
    parts = []
    for h in history[-keep:]:
        action = h.get("action")
        if action:
            parts.append(
                f"Thought: {h.get('thought', '')}\n"
                f"Action: {action.get('tool')} {action.get('args') or {}}\n"
                f"Observation: {h.get('observation', '')}"
            )
        else:
            parts.append(f"Thought: {h.get('thought', '')}")
    return "\n---\n".join(parts)


class ChatModel:
    """Thin adapter over any OpenAI-compatible endpoint."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        model: str = "",
        api_key: str = "",
        role: str = "operator",
        timeout: float = 60.0,
        max_tokens: int | None = None,  # None: 2048 native, 512 text
        transport: httpx.BaseTransport | None = None,
        native_tools: bool | None = None,  # None: auto by family
        min_interval_s: float = 0.0,  # proactive pacing between requests (0: off)
        sleep: Callable[[float], None] = time.sleep,  # injectable in tests
    ) -> None:
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.api_key = api_key
        self.role = role
        self.timeout = timeout
        self.native_tools = (
            any(tag in model.lower() for tag in NATIVE_TOOL_MODELS)
            if native_tools is None else native_tools
        )
        self.max_tokens = (NATIVE_MAX_TOKENS if self.native_tools else 512
                           if max_tokens is None else max_tokens)
        self.usage_total = {"prompt_tokens": 0, "completion_tokens": 0}  # pilot
        self._transport = transport
        self._min_interval_s = max(0.0, float(min_interval_s))
        self._last_request_at: float | None = None
        self._sleep = sleep

    def _pace(self) -> None:
        """Proactive pause between requests: never faster than `min_interval_s`."""
        if self._min_interval_s <= 0 or self._last_request_at is None:
            return
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < self._min_interval_s:
            self._sleep(self._min_interval_s - elapsed)

    def decide(self, goal: str, history: list[dict[str, Any]]) -> dict[str, Any]:
        user = goal
        if history:
            user += "\n\nHistory:\n" + render_history(history)
        body = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": self.max_tokens,
            "messages": [
                {"role": "system", "content": self._system()},
                {"role": "user", "content": user},
            ],
        }
        if self.native_tools:
            body["tools"] = native_tools_payload(self.role)
            body["tool_choice"] = "auto"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        cm = (httpx.Client(transport=self._transport) if self._transport is not None
              else httpx.Client(timeout=self.timeout))
        with cm as http:
            for attempt in range(MAX_RETRIES + 1):
                self._pace()
                self._last_request_at = time.monotonic()
                resp = http.post(self.url, json=body, headers=headers)
                if resp.status_code != 429 or attempt == MAX_RETRIES:
                    break
                self._sleep(_backoff_s(resp, attempt))
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage") or {}
        self.usage_total["prompt_tokens"] += int(usage.get("prompt_tokens", 0))
        self.usage_total["completion_tokens"] += int(usage.get("completion_tokens", 0))
        message = data["choices"][0]["message"]
        if self.native_tools:
            return self._native_step(message)
        return parse_step(message["content"])

    def _system(self) -> str:
        return native_system_prompt(self.role) if self.native_tools \
            else system_prompt(self.role)

    @staticmethod
    def _native_step(message: dict[str, Any]) -> dict[str, Any]:
        """Translate a tool-native response into the loop step.

        With tool_calls: the first is the action (the loop does ONE per turn).
        Without tool_calls: the text is the direct final answer.
        """
        calls = message.get("tool_calls") or []
        if calls:
            fn = calls[0].get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                raise ValueError(f"non-JSON arguments: {fn.get('arguments')!r}")
            thought = (message.get("content") or "").strip() \
                or f"requests {fn.get('name')}"
            return {"thought": thought,
                    "action": {"tool": fn.get("name"), "args": args},
                    "answer": None}
        content = (message.get("content") or "").strip()
        if not content:
            raise ValueError("empty native response: neither text nor tool_calls")
        return {"thought": content, "action": None, "answer": content}
