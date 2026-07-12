"""Command-line entrypoint for the Codex token-maxxer."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys

from . import app_server as app_server_mod
from . import dispatch as dispatch_mod
from . import queue_config as qcfg
from . import rate_limit as rl_mod
from .core import CODEX_HOME, run_loop


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="codex-maxxer",
        description="Keep a fresh Codex 5-hour usage window by pinging exactly at reset.",
    )
    p.add_argument(
        "--codex-home",
        default=os.environ.get("CODEX_HOME", CODEX_HOME),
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
    # --- Queued multi-project prompts -------------------------------------
    p.add_argument(
        "--queue-config",
        default=None,
        help="TOML file declaring projects/prompts to run after each successful ping.",
    )
    p.add_argument(
        "--run-queue-once",
        action="store_true",
        help="Run the queued projects exactly once (immediately) and exit. Requires --queue-config.",
    )
    p.add_argument(
        "--validate-queue",
        action="store_true",
        help="Validate the --queue-config file and print the resolved plan, then exit.",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.status:
        client = app_server_mod.CodexAppServer(codex_home=args.codex_home)
        try:
            status = rl_mod.get_primary_status(args.codex_home, client=client)
        except Exception as exc:  # noqa: BLE001
            status = None
            err = str(exc)
        else:
            err = None
        finally:
            client.close()
        if status is None:
            print(
                json.dumps(
                    {
                        "error": "could not read rate-limit state from the Codex app-server",
                        "detail": err,
                    },
                    indent=2,
                )
            )
            return 1
        print(json.dumps(status.to_dict(), indent=2))
        return 0

    if args.validate_queue or args.run_queue_once:
        if not args.queue_config:
            print("--queue-config is required for --validate-queue / --run-queue-once", file=sys.stderr)
            return 2
        try:
            cfg = qcfg.load_queue_config(args.queue_config)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Queue config error: {exc}", file=sys.stderr)
            return 1

        plan = []
        for p in cfg.projects:
            resolved_prompts = [
                {
                    "text": ps.text,
                    "model": ps.model or p.model,
                    "skills": ps.skills if ps.skills is not None else p.skills,
                    "goal_mode": ps.goal_mode if ps.goal_mode is not None else p.goal_mode,
                }
                for ps in p.prompts
            ]
            plan.append(
                {
                    "name": p.name,
                    "priority": p.priority,
                    "path": p.path,
                    "runnable": p.is_runnable()[0],
                    "skip_reason": p.is_runnable()[1],
                    "prompts": len(p.prompts),
                    "goal_mode": p.goal_mode,
                    "skills": p.skills,
                    "model": p.model,
                    "prompt_details": resolved_prompts,
                }
            )
        print(json.dumps({"project_count": len(cfg.projects), "order": plan}, indent=2))
        if args.validate_queue:
            return 0

        # --run-queue-once: dispatch every runnable project immediately.
        client = app_server_mod.CodexAppServer(codex_home=args.codex_home)
        try:
            results = dispatch_mod.run_queue(
                cfg.runnable,
                client=client,
                codex_home=args.codex_home,
                dry_run=args.dry_run,
            )
        finally:
            client.close()
        print(dispatch_mod.summarize(results))
        return 0 if all(r.success for r in results if not r.skipped) else 1

    if args.once:
        run_loop(
            codex_home=args.codex_home,
            ping_model=args.ping_model,
            state_dir=args.state_dir,
            max_cycles=1,
            dry_run=args.dry_run,
            bypass_approvals=args.bypass_approvals,
            queue_config_path=args.queue_config,
        )
        return 0

    run_loop(
        codex_home=args.codex_home,
        ping_model=args.ping_model,
        state_dir=args.state_dir,
        max_cycles=args.max_cycles,
        dry_run=args.dry_run,
        bypass_approvals=args.bypass_approvals,
        queue_config_path=args.queue_config,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
