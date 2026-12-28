"""L2 ceiling probe: N real runs measuring latency/usage/errors.

Lab-only. Everything via env (never secrets in argv): MCP_URL, MCP_BEARER,
LLM_BASE_URL, LLM_MODEL, LLM_API_KEY. Usage:
    set -a; source .env; set +a
    python scripts/sonda_techo.py [N=10]
Each run uses a fresh model (usage per run) and rotated goals
(realistic incident burst, not the same question xN).
"""

from __future__ import annotations

import statistics
import sys
from pathlib import Path
import time

# The probe runs as `python scripts/sonda_techo.py` from the repo root:
# scripts/ in sys.path[0] hides the root, so it is re-added.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from l2agent.loop import run_loop
from l2agent.main import build_client_from_env, build_model_from_env

GOALS = [
    "Are there active problems in Zabbix? Summarize by severity.",
    "Which hosts have high-severity problems right now?",
    "Is there anything unacknowledged (acknowledged=0) that looks urgent?",
]


def main(argv: list[str] | None = None) -> int:
    n = int((argv or [None])[0] or 10) if argv else 10
    client = build_client_from_env()
    lat, tin, tout, fails, json_fails, cortes = [], [], [], 0, 0, 0
    for i in range(n):
        model = build_model_from_env("operator")  # fresh: usage per run
        goal = GOALS[i % len(GOALS)]
        t0 = time.monotonic()
        try:
            answer = run_loop(goal, model=model, client=client,
                              audit_path="/tmp/sonda.jsonl",
                              max_iters=5)
            # The loop never crashes: the "stopped" returns (cap, repetition,
            # model down) are normal returns. For the probe they are failures
            # anyway: the goal was not met.
            ok = not answer.startswith("stopped")
            if not ok:
                cortes += 1
                print(f"[{i+1}/{n}] CUT: {answer[:120]}")
        except ValueError as exc:  # parse_step: the model gave no valid JSON
            ok = False
            json_fails += 1
            print(f"[{i+1}/{n}] JSON_FAILURE: {str(exc)[:120]}")
        except Exception as exc:  # noqa: BLE001 - the probe logs, does not hide
            ok = False
            print(f"[{i+1}/{n}] FAILURE: {type(exc).__name__}: {str(exc)[:120]}")
        dt = time.monotonic() - t0
        lat.append(dt)
        tin.append(model.usage_total["prompt_tokens"])
        tout.append(model.usage_total["completion_tokens"])
        fails += 0 if ok else 1
        print(f"[{i+1}/{n}] {dt:5.1f}s in={tin[-1]:5d} out={tout[-1]:4d} "
              f"{'ok' if ok else 'FAIL'}")
    print(f"\n--- {n} runs ---")
    print(f"latency  p50={statistics.median(lat):.1f}s "
          f"p95={sorted(lat)[max(0, int(n*0.95)-1)]:.1f}s max={max(lat):.1f}s")
    print(f"tokens    in_total={sum(tin)} out_total={sum(tout)} "
          f"in/run={sum(tin)//max(n,1)}")
    print(f"failures  {fails}/{n} (json: {json_fails}, cuts: {cortes})")
    print("ceiling: if p95 > 60s or failures from 429 > 0, the free tier limits the service.")
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
