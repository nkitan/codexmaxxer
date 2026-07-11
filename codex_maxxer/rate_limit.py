"""Read Codex's five-hour usage-window status from the local logs DB.

Codex writes a ``codex.rate_limits`` record (as a JSON payload inside a log
line) on every API response. The relevant window for the rolling usage cap is
``rate_limits.primary`` (``window_minutes == 300`` == 5 hours). It carries:

    limit_reached : bool   -- True when the window is exhausted
    used_percent  : int    -- percent of the window consumed
    reset_at      : int    -- unix epoch seconds when the window resets
    window_minutes: int    -- length of the window (300 for the 5h window)

Reading this is a *local* SQLite query: it costs **zero** tokens and issues no
network request to Codex. That is the whole point -- we monitor the reset time
without ever pinging Codex to "check" the limit.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from glob import glob
from typing import Optional

CODEX_HOME = os.environ.get("CODEX_HOME", os.path.expanduser("~/.config/codex"))


@dataclass
class WindowStatus:
    """Status of the primary (5-hour) usage window."""

    limit_reached: bool
    used_percent: int
    reset_at: int
    window_minutes: int
    plan_type: str
    credits: dict
    measured_at: int  # epoch seconds when this record was produced by Codex
    source_ts: int  # epoch seconds of the log line

    @property
    def exhausted(self) -> bool:
        return bool(self.limit_reached)

    @property
    def reported_usage(self) -> int:
        """Usage to record: 0% when exhausted (per the user's spec)."""
        return 0 if self.exhausted else self.used_percent

    @property
    def resets_in_seconds(self) -> float:
        return max(0.0, self.reset_at - time.time())

    def to_dict(self) -> dict:
        return {
            "plan_type": self.plan_type,
            "exhausted": self.exhausted,
            "used_percent": self.used_percent,
            "reported_usage": self.reported_usage,
            "reset_at": self.reset_at,
            "reset_at_iso": time.strftime(
                "%Y-%m-%dT%H:%M:%S%z", time.localtime(self.reset_at)
            ),
            "resets_in_seconds": round(self.resets_in_seconds),
            "window_minutes": self.window_minutes,
            "credits": self.credits,
        }


def _candidate_homes(codex_home: str = CODEX_HOME) -> list[str]:
    """Plausible locations of Codex's home dir, most specific first.

    ``codex_home`` (if it exists) wins, then common defaults across versions
    and OSes, then the ``CODEX_HOME`` env var if it differs.
    """
    homes: list[str] = []
    if codex_home and os.path.isdir(codex_home):
        homes.append(codex_home)
    for h in (
        os.path.expanduser("~/.config/codex"),
        os.path.expanduser("~/.codex"),
        os.path.expanduser("~/Library/Application Support/codex"),
        os.environ.get("CODEX_HOME", ""),
    ):
        if h and h not in homes and os.path.isdir(h):
            homes.append(h)
    return homes


def _latest_log_db(codex_home: str = CODEX_HOME) -> Optional[str]:
    """Return the most recently modified logs_*.sqlite across candidate homes."""
    best: Optional[tuple[float, str]] = None
    for home in _candidate_homes(codex_home):
        matches = glob(os.path.join(home, "logs_*.sqlite"))
        for path in matches:
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if best is None or mtime > best[0]:
                best = (mtime, path)
    return best[1] if best else None


def _extract_json(body: str) -> Optional[str]:
    """Pull the JSON object that contains the codex.rate_limits record.

    Log bodies look like ``... websocket event: {JSON}`` and may contain other
    braces, so we locate the record by its ``"type":"codex.rate_limits"`` marker
    and then walk braces (honouring strings) to find the matching close.
    """
    marker = '"type":"codex.rate_limits"'
    idx = body.find(marker)
    if idx == -1:
        return None
    start = body.rfind("{", 0, idx)
    if start == -1:
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(body)):
        c = body[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return body[start : i + 1]
    return None


def get_primary_status(
    codex_home: str = CODEX_HOME, now: Optional[float] = None
) -> Optional[WindowStatus]:
    """Return the freshest readable primary-window status, or None if unknown.

    Iterates the most recent log lines (newest first) and returns the first
    well-formed ``codex.rate_limits`` record. Returns None when Codex has never
    produced such a record (e.g. it has never been run, or logs were cleared).
    """
    now = time.time() if now is None else now
    db = _latest_log_db(codex_home)
    if not db:
        return None

    con = sqlite3.connect(db)
    try:
        rows = con.execute(
            "SELECT ts, feedback_log_body FROM logs "
            "WHERE feedback_log_body LIKE '%codex.rate_limits%' "
            "ORDER BY id DESC LIMIT 50"
        ).fetchall()
    finally:
        con.close()

    for source_ts, body in rows:
        js = _extract_json(body)
        if not js:
            continue
        try:
            rec = json.loads(js)
        except json.JSONDecodeError:
            continue
        rl = rec.get("rate_limits")
        if not isinstance(rl, dict):
            continue
        primary = rl.get("primary")
        if not isinstance(primary, dict):
            continue
        reset_at = primary.get("reset_at")
        if not isinstance(reset_at, int):
            continue
        return WindowStatus(
            limit_reached=bool(rl.get("limit_reached", False)),
            used_percent=int(primary.get("used_percent", 0)),
            reset_at=reset_at,
            window_minutes=int(primary.get("window_minutes", 300)),
            plan_type=rec.get("plan_type", "unknown"),
            credits=rec.get("credits") or {},
            measured_at=source_ts,
            source_ts=int(source_ts),
        )
    return None
