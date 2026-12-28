"""L2 error taxonomy: expired credential vs transient vs everything else.

The idea in one sentence: a 401 is never fixed by retrying (the credential
is still expired), a timeout sometimes is. If the agent cannot tell the
difference, it either retries uselessly or fails to cry out when a token
must be rotated.

Rules, in order:

1. HTTP code rules: 401/403 = credential, 429/5xx = transient.
2. If there is no code (plain exception), look for fingerprints in the text.
3. If there are no fingerprints, it is "unknown": nothing is invented
   (anti-hallucination also applies to errors).

Pure and network-free: an exception or text goes in, a string comes out.
Testable with fakes.
"""

from __future__ import annotations

import re

AUTH = "auth"
TRANSIENT = "transient"
UNKNOWN = "unknown"

AUTH_HINTS = (
    "not authorized",
    "unauthorized",
    "invalid token",
    "invalid api key",
    "invalid apikey",
    "authentication failed",
    "auth failed",
    "access denied",
    "forbidden",
)

TRANSIENT_HINTS = (
    "timed out",
    "timeout",
    "connection",
    "temporary",
    "temporarily",
    "unavailable",
    "too many requests",
    "network",
    "dns",
    "reset by peer",
    "broken pipe",
)

# Codes as WHOLE TOKENS: "build 4014" is not a 401 nor "5000" a 500.
_AUTH_CODE_RE = re.compile(r"\b(?:401|403)\b")
_TRANSIENT_CODE_RE = re.compile(r"\b(?:429|50[0234])\b")


def classify(exc: BaseException | str) -> str:
    """Classify a failure: 'auth' | 'transient' | 'unknown'."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return AUTH
    if status == 429 or (isinstance(status, int) and 500 <= status < 600):
        return TRANSIENT
    text = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    lowered = text.lower()
    if _AUTH_CODE_RE.search(lowered) or any(h in lowered for h in AUTH_HINTS):
        return AUTH
    if (_TRANSIENT_CODE_RE.search(lowered)
            or any(h in lowered for h in TRANSIENT_HINTS)):
        return TRANSIENT
    return UNKNOWN


def result_for(kind: str) -> str:
    """Map class to audit result: error_auth | error_transient | error."""
    return {"auth": "error_auth", "transient": "error_transient"}.get(kind, "error")
