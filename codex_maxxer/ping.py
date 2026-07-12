"""Send a minimal Codex message to start a fresh five-hour usage window.

This is the *only* token-costing action in the maxxer's normal loop, and it is
performed deliberately exactly when the previous window has reset, in order to
(re)start the rolling 5-hour timer. Everything else reads the live window state
for free from the persistent Codex app-server connection.
"""

from __future__ import annotations

import logging
import tempfile
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Optional

from . import app_server as _as

logger = logging.getLogger("codex_maxxer.ping")

PING_PROMPT = "Reply with exactly the single word: pong."

DEFAULT_PING_SANDBOX = "read-only"


@dataclass
class PingResult:
    success: bool
    stdout: str
    stderr: str
    returned_limit_reached: bool  # True if Codex still reports the window exhausted
    duration_seconds: float
    reset_at: Optional[int] = None  # epoch seconds (None for a successful ping)

    @property
    def still_exhausted(self) -> bool:
        return self.returned_limit_reached


def send_ping(
    model: Optional[str] = None,
    timeout: float = 180.0,
    codex_home: str = "",
    bypass_approvals: bool = False,
    client: "_as.CodexAppServer | None" = None,
) -> PingResult:
    """Run a tiny Codex turn to open/restart the usage window.

    Uses the persistent app-server connection (``client``); if none is supplied a
    short-lived connection is opened just for this ping. The turn runs in a temp
    dir with a read-only sandbox because it only needs to emit one word.
    """
    workdir = tempfile.mkdtemp(prefix="codex_maxxer_")
    try:
        own_client = client is None
        srv = client if client is not None else _as.CodexAppServer(codex_home=codex_home)
        try:
            result = srv.run_turn(
                PING_PROMPT,
                cwd=workdir,
                model=model,
                sandbox=DEFAULT_PING_SANDBOX,
                approval_policy="never" if bypass_approvals else "on-request",
                timeout=timeout,
            )
        finally:
            if own_client:
                srv.close()

        return PingResult(
            success=result.success,
            stdout=result.text,
            stderr=result.error or "",
            returned_limit_reached=result.exhausted,
            duration_seconds=result.duration_seconds,
            reset_at=None,
        )
    finally:
        try:
            import shutil

            shutil.rmtree(workdir, ignore_errors=True)
        except OSError:
            pass
