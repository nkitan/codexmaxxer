"""Scheduler core for the Codex token-maxxer.

Strategy (token-minimal):
  1. Learn the current state by reading the LOCAL logs DB (costs 0 tokens).
     The 5-hour window is ``rate_limits.primary``; we care about
     ``limit_reached`` and ``reset_at``.
  2. Aim the next ping at ``reset_at`` -- the moment the window resets. When the
     window is exhausted it cannot slide, so ``reset_at`` is stable; when it is
     not exhausted the window may slide as the user works, and we simply follow
     the latest ``reset_at`` (re-read for free, never by pinging Codex).
  3. When the clock reaches ``reset_at``, send ONE minimal ping. That single
     message (re)starts the rolling 5-hour timer -- exactly the desired effect.
  4. Re-read the log (free) to learn the new ``reset_at`` and repeat.

We never poll Codex with requests just to "check" the limit; every monitoring
read is a local SQLite query.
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

from . import dispatch as dispatch_mod
from . import ping as ping_mod
from . import queue_config as qcfg
from . import rate_limit as rl_mod

logger = logging.getLogger("codex_maxxer.core")

STATE_FILE_NAME = "state.json"
SLEEP_CHUNK_SECONDS = 60
HEARTBEAT_SECONDS = 30 * 60

# Grace delay after the recorded reset time before pinging, so that an
# imprecise reset_at (e.g. parsed from "6:01 AM" text with no seconds) never
# causes us to ping a few seconds too early and still hit the lingering cap.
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


def _bootstrap_and_learn(
    codex_home: str, ping_model: Optional[str], bypass_approvals: bool = False
) -> Optional[rl_mod.WindowStatus]:
    """No local record exists yet: send one ping to generate a log entry.

    If the ping itself is rejected because the window is exhausted, the error
    message often carries the reset time (e.g. "try again at 6:01 AM"). When no
    local ``codex.rate_limits`` record can be read, fall back to that parsed
    time so we still learn when to aim the next ping.
    """
    logger.info("No local rate-limit record found; sending bootstrap ping to learn reset time.")
    result = ping_mod.send_ping(
        model=ping_model, codex_home=codex_home, bypass_approvals=bypass_approvals
    )
    status = rl_mod.get_primary_status(codex_home)
    if status is not None:
        return status
    if result.reset_at:
        now = int(time.time())
        return rl_mod.WindowStatus(
            limit_reached=result.returned_limit_reached,
            used_percent=100 if result.returned_limit_reached else 0,
            reset_at=result.reset_at,
            window_minutes=300,
            plan_type="unknown",
            credits={},
            measured_at=now,
            source_ts=now,
        )
    return None


def _dispatch_queued_jobs(
    state: dict,
    state_path: Path,
    *,
    queue_config_path: str,
    codex_home: str,
    dry_run: bool,
    cycle_key: int,
) -> None:
    """Release queued project prompts after a confirmed window reset.

    Projects are run in priority order. Completion is tracked per *reset cycle*
    (keyed by the reset epoch we pinged) so that a project is only dispatched
    once per fresh window; failed projects are retried on the next cycle.
    In ``dry_run`` mode the queue is exercised but completion is never persisted.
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
        to_run, codex_home=codex_home, dry_run=dry_run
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
    codex_home: str = rl_mod.CODEX_HOME,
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

    logger.info("Codex token-maxxer started (codex_home=%s, dry_run=%s)", codex_home, dry_run)

    while not stop["flag"]:
        if max_cycles is not None and cycles >= max_cycles:
            logger.info("Reached max_cycles=%s; stopping.", max_cycles)
            break

        status = rl_mod.get_primary_status(codex_home)
        if status is None:
            # The local logs DB has no rate_limits record. This is expected when
            # a ping is rejected by the usage limit (Codex writes no record in
            # that case). Reuse a reset time learned from a previous bootstrap
            # ping instead of re-pinging to re-learn it every cycle.
            saved_target = state.get("next_target_at")
            if isinstance(saved_target, int) and saved_target > int(time.time()):
                status = rl_mod.WindowStatus(
                    limit_reached=True,
                    used_percent=0,
                    reset_at=saved_target,
                    window_minutes=300,
                    plan_type="unknown",
                    credits={},
                    measured_at=saved_target,
                    source_ts=saved_target,
                )
            else:
                status = _bootstrap_and_learn(codex_home, ping_model, bypass_approvals)
                if status is not None:
                    # Persist the learned reset time so later cycles wait on it
                    # instead of re-pinging to re-learn it.
                    state["last_reset_at"] = int(status.reset_at)
                    state["next_target_at"] = int(status.reset_at)
                    _save_state(state_path, state)
        if status is None:
            logger.warning("Still cannot determine rate-limit state; retrying in 5 min.")
            _sleep_until(time.time() + 5 * 60, stop)
            continue

        target = int(status.reset_at)

        if last_target != target:
            last_target = target
            logger.info("Target reset time: %s", describe_status(status))

        now = time.time()
        if target <= now:
            # Window reset time reached. Add a grace delay so that if the
            # recorded reset_at was imprecise (e.g. parsed from a "6:01 AM" text
            # message with no seconds), we don't ping dozens of seconds too early
            # and still hit the lingering usage cap.
            logger.info(
                "Reset time reached -> waiting %ds grace before ping.",
                POST_RESET_DELAY_SECONDS,
            )
            _sleep_until(time.time() + POST_RESET_DELAY_SECONDS, stop)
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
                    )
                    new_status = rl_mod.get_primary_status(codex_home) or status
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

        # Wait for the target, re-reading the (free) local log each chunk so a
        # user-driven sliding window is followed without ever pinging to check.
        wake_at = min(target, now + SLEEP_CHUNK_SECONDS)
        _sleep_until(wake_at, stop)
        if time.time() - last_heartbeat >= HEARTBEAT_SECONDS:
            logger.info("Heartbeat: %s", describe_status(status))
            last_heartbeat = time.time()

    logger.info("Codex token-maxxer stopped.")


def _sleep_until(wake_at: float, stop: dict) -> None:
    """Sleep until ``wake_at`` (seconds), waking every chunk to honour shutdown."""
    while time.time() < wake_at and not stop["flag"]:
        remain = wake_at - time.time()
        time.sleep(min(SLEEP_CHUNK_SECONDS, max(0.1, remain)))
