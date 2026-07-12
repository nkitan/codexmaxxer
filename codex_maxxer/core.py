"""Scheduler core for the Codex token-maxxer.

Strategy (token-minimal):
   1. Open ONE persistent connection to the Codex app-server. All monitoring is
      free: ``account/rateLimits/read`` (plus the ``account/rateLimits/updated``
      push notifications) tell us the current 5-hour window state -- including
      ``reset_at`` -- without spending any usage.
   2. Aim the next ping at ``reset_at`` -- the moment the window resets. When the
      window is exhausted the reset time is stable; when it is open we simply
      follow the latest ``reset_at`` (re-read for free, never by pinging).
   3. When the clock reaches ``reset_at`` (or the window is already open at
      startup / just cleared), send ONE minimal ping. That single message
      (re)starts the rolling 5-hour timer -- exactly the desired effect.
   4. Re-read the window state (free) to learn the new ``reset_at`` and repeat.

The same app-server connection also runs the queued project prompts, so there
is a single Codex integration point for both monitoring and execution.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Optional

from . import app_server as _as
from . import dispatch as dispatch_mod
from . import ping as ping_mod
from . import queue_config as qcfg
from . import rate_limit as rl_mod

logger = logging.getLogger("codex_maxxer.core")

STATE_FILE_NAME = "state.json"
SLEEP_CHUNK_SECONDS = 60
HEARTBEAT_SECONDS = 30 * 60

CODEX_HOME = os.environ.get("CODEX_HOME", os.path.expanduser("~/.config/codex"))

# Grace delay after the recorded reset time before pinging, so that an
# imprecise reset_at never causes us to ping a few seconds too early and still
# hit the lingering cap.
POST_RESET_DELAY_SECONDS = 60
# If the window reset has clearly passed but the ping still fails (still
# exhausted), retry this many additional times before giving up for the cycle.
MAX_RESET_RETRIES = 2


class _Stop:
    pass


_STOP = _Stop()


def _load_state(state_path: Path) -> dict:
    if state_path.exists():
        try:
            return json.loads(state_path.read_text())
        except json.JSONDecodeError:
            logger.warning("Corrupt state file %s; starting fresh", state_path)
    return {}


def _save_state(state_path: Path, state: dict) -> None:
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True))
    tmp.replace(state_path)


def describe_status(status: rl_mod.WindowStatus) -> str:
    usage = status.reported_usage
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(status.reset_at))
    state = "EXHAUSTED" if status.exhausted else "active"
    return (
        f"plan={status.plan_type} state={state} "
        f"usage={usage}% reset_at={when} "
        f"(in {int(status.resets_in_seconds)}s, window={status.window_minutes}min)"
    )


def _dispatch_queued_jobs(
    state: dict,
    state_path: Path,
    *,
    queue_config_path: str,
    codex_home: str,
    client: _as.CodexAppServer,
    dry_run: bool,
    cycle_key: int,
) -> None:
    """Release queued project prompts after a confirmed window reset.

    Projects are run in priority order through the shared app-server connection.
    Completion is tracked per *reset cycle* (keyed by the reset epoch we pinged)
    so that a project is only dispatched once per fresh window; failed projects
    are retried on the next cycle. In ``dry_run`` mode the queue is exercised but
    completion is never persisted.
    """
    try:
        cfg = qcfg.load_queue_config(queue_config_path)
    except (FileNotFoundError, ValueError) as exc:
        logger.error("Queue config error; skipping dispatch: %s", exc)
        return

    runnable = cfg.runnable
    if not runnable:
        logger.info("Queue config loaded but no runnable projects (check paths/prompts).")
        return

    qstate = state.setdefault("queue", {})
    if qstate.get("cycle_key") != cycle_key:
        qstate["cycle_key"] = cycle_key
        qstate["completed"] = []
        logger.info("New reset cycle %s: clearing completed-projects tracker.", cycle_key)

    completed = set(qstate.get("completed", []))
    to_run = [p for p in runnable if p.name not in completed]

    if not to_run:
        logger.info(
            "All %d queued project(s) already completed for this cycle; nothing to do.",
            len(runnable),
        )
        return

    logger.info(
        "Dispatching %d queued project(s) in priority order (dry_run=%s).",
        len(to_run),
        dry_run,
    )
    results = dispatch_mod.run_queue(
        to_run, client=client, codex_home=codex_home, dry_run=dry_run
    )

    for r in results:
        if r.success and not r.skipped:
            completed.add(r.name)

    summary = dispatch_mod.summarize(results)
    logger.info(summary)

    if dry_run:
        return

    qstate["completed"] = sorted(completed)
    qstate["last_dispatch"] = {
        "cycle_key": cycle_key,
        "at": int(time.time()),
        "summary": summary,
    }
    _save_state(state_path, state)


def run_loop(
    codex_home: str = CODEX_HOME,
    ping_model: Optional[str] = None,
    state_dir: Optional[str] = None,
    max_cycles: Optional[int] = None,
    dry_run: bool = False,
    bypass_approvals: bool = False,
    queue_config_path: Optional[str] = None,
) -> None:
    state_dir = state_dir or os.getcwd()
    state_path = Path(state_dir) / STATE_FILE_NAME
    state = _load_state(state_path)

    stop = {"flag": False}

    def _handler(_signum, _frame):
        logger.info("Received shutdown signal; exiting immediately.")
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)

    cycles = 0
    last_heartbeat = time.time()
    last_target: Optional[int] = None
    # Tracks whether the previous observation was exhausted, so we only fire an
    # immediate "restart" ping once when the window becomes available (startup,
    # or right after the limit clears) rather than on every loop while it stays open.
    last_exhausted: Optional[bool] = None

    logger.info(
        "Codex token-maxxer started (codex_home=%s, dry_run=%s)", codex_home, dry_run
    )

    client = _as.CodexAppServer(codex_home=codex_home)
    try:
        while not stop["flag"]:
            if max_cycles is not None and cycles >= max_cycles:
                logger.info("Reached max_cycles=%s; stopping.", max_cycles)
                break

            try:
                status = rl_mod.get_primary_status(codex_home, client=client)
            except Exception as exc:  # noqa: BLE001 - app-server is the only source
                logger.warning("Rate-limit read failed (%s); retrying shortly.", exc)
                status = None

            if status is None:
                # The app-server is the single source of truth; there is no local
                # log fallback. If it is temporarily unavailable we just wait and
                # retry rather than re-pinging to "learn" the reset time.
                logger.warning(
                    "Rate-limit state unknown (app-server unavailable); retrying in 30s."
                )
                _sleep_until(time.time() + 30, stop)
                continue

            now = time.time()
            target = int(status.reset_at)

            # If we are subject to a weekly limit but currently active (not exhausted),
            # fall back to a rolling 5-hour window from the last ping time so we ping
            # and dispatch the queue every 5 hours instead of waiting a full week.
            if status.window_minutes > 300 and not status.exhausted:
                last_ping = state.get("last_ping_at", 0)
                if last_ping:
                    target = int(last_ping + 300 * 60)
                else:
                    target = int(now)

            if status.exhausted:
                last_exhausted = True
            # When the window is open (limits available), restart the rolling 5h
            # timer by pinging now -- but only on the first open observation of a
            # window (startup, or right after the limit cleared). Once restarted,
            # the re-anchored reset_at is in the future, so the normal wait path
            # takes over and we don't ping again until that window resets.
            if (not status.exhausted) and last_exhausted is not False:
                target = int(now)

            if last_target != target:
                last_target = target
                status_desc = describe_status(status)
                if status.window_minutes > 300 and not status.exhausted:
                    fallback_when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(target))
                    status_desc += f" [weekly limit fallback: next ping targeted at {fallback_when} (in {int(target - now)}s)]"
                logger.info("Target reset time: %s", status_desc)

            if target <= now:
                # Window reset time reached (or we're restarting an open window).
                # Add a grace delay only when coming off an exhausted state, so an
                # imprecise reset_at doesn't ping seconds too early and still hit
                # the lingering cap.
                grace = 0 if not status.exhausted else POST_RESET_DELAY_SECONDS
                logger.info(
                    "Reset time reached -> waiting %ds grace before ping.", grace
                )
                _sleep_until(time.time() + grace, stop)
                if stop["flag"]:
                    break

                # (Re)start the 5h window. If the reset has clearly passed but the
                # ping still reports the window exhausted, retry a few times.
                logger.info("Sending ping to (re)start the 5h window.")
                new_status = status
                ping_success = False
                for attempt in range(1 + MAX_RESET_RETRIES):
                    if dry_run:
                        logger.info(
                            "[dry-run] would send ping now; skipping actual request."
                        )
                        new_status = status
                        ping_success = True
                    else:
                        ping_result = ping_mod.send_ping(
                            model=ping_model,
                            codex_home=codex_home,
                            bypass_approvals=bypass_approvals,
                            client=client,
                        )
                        new_status = (
                            rl_mod.get_primary_status(codex_home, client=client) or status
                        )
                        ping_success = ping_result.success and not ping_result.still_exhausted
                        if not ping_success:
                            logger.warning(
                                "Ping did not confirm a fresh window (still exhausted or "
                                "errored); attempt %d/%d.",
                                attempt + 1,
                                1 + MAX_RESET_RETRIES,
                            )
                            if attempt < MAX_RESET_RETRIES:
                                logger.info(
                                    "Retrying after %ds grace.", POST_RESET_DELAY_SECONDS
                                )
                                _sleep_until(time.time() + POST_RESET_DELAY_SECONDS, stop)
                                if stop["flag"]:
                                    break
                                continue
                    break
                if stop["flag"]:
                    break

                last_exhausted = False

                if not ping_success:
                    logger.warning(
                        "Giving up ping for this cycle after %d attempts; "
                        "skipping queued jobs this cycle. Backing off before retrying.",
                        1 + MAX_RESET_RETRIES,
                    )
                    state["last_ping_at"] = int(now)
                    state["last_status"] = new_status.to_dict()
                    _save_state(state_path, state)
                    # Don't re-anchor; keep the same (past) target so we retry the
                    # ping after a longer backoff rather than spinning every 60s.
                    _sleep_until(time.time() + 5 * 60, stop)
                    continue

                # Only after we have *confirmed* the limit reset and received a
                # successful pong do we release the queued prompts to Codex.
                if queue_config_path:
                    _dispatch_queued_jobs(
                        state,
                        state_path,
                        queue_config_path=queue_config_path,
                        codex_home=codex_home,
                        client=client,
                        dry_run=dry_run,
                        cycle_key=int(target),
                    )

                state["last_ping_at"] = int(now)
                state["last_reset_at"] = int(new_status.reset_at)
                state["next_target_at"] = int(new_status.reset_at)
                state["cycle_count"] = state.get("cycle_count", 0) + 1
                state["last_status"] = new_status.to_dict()
                _save_state(state_path, state)
                cycles += 1
                last_target = None  # force re-log after re-anchor
                # Small pause so we don't instantly re-ping if reset_at is still past.
                _sleep_until(time.time() + SLEEP_CHUNK_SECONDS, stop)
                continue

            # Wait for the target, re-reading the (free) window state each chunk so
            # a user-driven sliding window is followed without ever pinging to check.
            wake_at = min(target, now + SLEEP_CHUNK_SECONDS)
            _sleep_until(wake_at, stop)
            if time.time() - last_heartbeat >= HEARTBEAT_SECONDS:
                # Re-read so the heartbeat reflects the latest push-updated state.
                try:
                    hb = rl_mod.get_primary_status(codex_home, client=client)
                except Exception:  # noqa: BLE001
                    hb = status
                if hb is not None:
                    status = hb
                logger.info("Heartbeat: %s", describe_status(status))
                last_heartbeat = time.time()
    finally:
        client.close()

    logger.info("Codex token-maxxer stopped.")


def _sleep_until(wake_at: float, stop: dict) -> None:
    """Sleep until ``wake_at`` (seconds), waking every chunk to honour shutdown."""
    while time.time() < wake_at and not stop["flag"]:
        remain = wake_at - time.time()
        time.sleep(min(SLEEP_CHUNK_SECONDS, max(0.1, remain)))
