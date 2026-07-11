"""Command-line entrypoint for the Codex token-maxxer."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys

from . import rate_limit as rl_mod
from .core import run_loop


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="codex-maxxer",
        description="Keep a fresh Codex 5-hour usage window by pinging exactly at reset.",
    )
    p.add_argument(
        "--codex-home",
        default=os.environ.get("CODEX_HOME", rl_mod.CODEX_HOME),
        help="Codex home directory (default: $CODEX_HOME or ~/.config/codex).",
    )
    p.add_argument(
        "--ping-model",
        default="gpt-5.4-mini",
        help="Model to use for the minimal ping (default: gpt-5.4-mini).",
    )
    p.add_argument(
        "--state-dir",
        default=None,
        help="Directory for state.json (default: current directory).",
    )
    p.add_argument(
        "--status",
        action="store_true",
        help="Print the current 5-hour window status and exit (no ping sent).",
    )
    p.add_argument(
        "--once",
        action="store_true",
        help="Run a single cycle (ping if the window has reset) then exit.",
    )
    p.add_argument(
        "--max-cycles",
        type=int,
        default=None,
        help="Stop after this many pings (default: run forever).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Do everything except actually send the ping request.",
    )
    p.add_argument(
        "--bypass-approvals",
        action="store_true",
        help="Pass --dangerously-bypass-approvals-and-sandbox to the ping (use for unattended runs).",
    )
    p.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.status:
        status = rl_mod.get_primary_status(args.codex_home)
        if status is None:
            print(
                json.dumps(
                    {"error": "no local rate-limit record found; run a Codex session first"},
                    indent=2,
                )
            )
            return 1
        print(json.dumps(status.to_dict(), indent=2))
        return 0

    if args.once:
        run_loop(
            codex_home=args.codex_home,
            ping_model=args.ping_model,
            state_dir=args.state_dir,
            max_cycles=1,
            dry_run=args.dry_run,
            bypass_approvals=args.bypass_approvals,
        )
        return 0

    run_loop(
        codex_home=args.codex_home,
        ping_model=args.ping_model,
        state_dir=args.state_dir,
        max_cycles=args.max_cycles,
        dry_run=args.dry_run,
        bypass_approvals=args.bypass_approvals,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
