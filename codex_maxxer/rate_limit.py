"""Read Codex's five-hour usage-window status from the live app-server.

Codex v0.144+ no longer persists a ``codex.rate_limits`` record to its local
SQLite log, so scraping the log is dead. Instead the status is fetched live from
the Codex **app-server** ``account/rateLimits/read`` JSON-RPC API (cheap, and
does not consume the usage window). The :class:`CodexAppServer` client keeps a
persistent connection and also subscribes to ``account/rateLimits/updated`` push
notifications, so the state here is always current.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from . import app_server as _as

logger = logging.getLogger("codex_maxxer.rate_limit")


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
    source_ts: int  # epoch seconds of the reading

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


def get_primary_status(
    codex_home: str = "",
    client: "_as.CodexAppServer | None" = None,
    now: Optional[float] = None,
) -> Optional[WindowStatus]:
    """Return the current primary-window status from the app-server client.

    The client is the single source of truth (it caches ``account/rateLimits/read``
    and updates on ``account/rateLimits/updated``). There is no local-log fallback:
    if the client is unavailable the caller should treat ``None`` as "unknown"
    and retry, which is exactly what the scheduler does.
    """
    if client is None:
        raise ValueError(
            "get_primary_status requires a CodexAppServer client "
            "(use app_server.read_rate_limits_once for a one-shot read)"
        )
    return client.read_rate_limits()


def _window_status_from_app_server_result(result: dict) -> Optional[WindowStatus]:
    """Map an ``account/rateLimits/read`` (or ``/updated``) result into a status."""
    if not isinstance(result, dict):
        return None

    bucket = result.get("rateLimitsByLimitId", {}).get("codex")
    if not isinstance(bucket, dict):
        bucket = result.get("rateLimits")
    if not isinstance(bucket, dict):
        return None

    p = bucket.get("primary")
    s = bucket.get("secondary")

    p_ok = isinstance(p, dict) and isinstance(p.get("resetsAt"), int)
    s_ok = isinstance(s, dict) and isinstance(s.get("resetsAt"), int)

    selected = None
    if p_ok and s_ok:
        p_mins = int(p.get("windowDurationMins", 300))
        s_mins = int(s.get("windowDurationMins", 300))
        # Prefer the window closest to 5 hours (300 minutes)
        if abs(p_mins - 300) <= abs(s_mins - 300):
            selected = p
        else:
            selected = s
    elif p_ok:
        selected = p
    elif s_ok:
        selected = s

    if not selected:
        return None

    reset_at = selected.get("resetsAt")
    if not isinstance(reset_at, int):
        return None

    reached = bucket.get("rateLimitReachedType") or result.get("rateLimits", {}).get(
        "rateLimitReachedType"
    )
    now = int(time.time())
    return WindowStatus(
        limit_reached=bool(reached),
        used_percent=int(selected.get("usedPercent", 0)),
        reset_at=reset_at,
        window_minutes=int(selected.get("windowDurationMins", 300)),
        plan_type="unknown",
        credits=result.get("rateLimitResetCredits") or {},
        measured_at=now,
        source_ts=now,
    )
