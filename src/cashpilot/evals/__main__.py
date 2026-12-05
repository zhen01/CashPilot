"""`python -m cashpilot.evals --mode engine|replay|live [--out eval_results]`."""

from __future__ import annotations

import argparse
import os
import sys

from .report import format_report
from .runner import MODES, run_evaluation


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cashpilot.evals", description=__doc__)
    parser.add_argument("--mode", choices=MODES, required=True)
    parser.add_argument("--out", default="eval_results", help="directory for <mode>.json (default: eval_results)")
    parser.add_argument("--seed", type=int, default=20260101)
    parser.add_argument("--instances", type=int, default=200, help="strategy-comparison instances")
    parser.add_argument("--adversarial", type=int, default=100, help="adversarial-injection instances")
    parser.add_argument("--executions", type=int, default=None, help="audited-execution instances (default 40; 10 in live mode)")
    parser.add_argument("--only", nargs="+", default=None, metavar="SCENARIO", help="run only these scenario ids (default: all)")
    parser.add_argument("--model", default=None, help="live mode only")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY",
                        help="live mode: name of the environment variable holding your own API key (keys are never taken from argv)")
    args = parser.parse_args(argv)
    key = os.environ.get(args.api_key_env) if args.mode == "live" else None
    result = run_evaluation(args.mode, api_key=key, model=args.model, out_dir=args.out, seed=args.seed, instances=args.instances,
                            adversarial_instances=args.adversarial, execution_instances=args.executions, scenario_ids=args.only)
    print(format_report(result))
    if result.get("status") == "completed":
        print(f"\nWrote {os.path.join(args.out, args.mode + '.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
