"""Send a minimal Codex message to start a fresh five-hour usage window.

This is the *only* token-costing action in the maxxer's normal loop, and it is
performed deliberately exactly when the previous window has reset, in order to
(re)start the rolling 5-hour timer. Everything else reads the local logs DB for
free. The actual subprocess work is delegated to :mod:`codex_maxxer.codex_run`.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from dataclasses import dataclass
from typing import Optional

from . import codex_run as cr

logger = logging.getLogger("codex_maxxer.ping")

PING_PROMPT = "Reply with exactly the single word: pong."


@dataclass
class PingResult:
    success: bool
    stdout: str
    stderr: str
    returned_limit_reached: bool  # True if Codex still reports the window exhausted
    duration_seconds: float
    reset_at: Optional[int] = None  # epoch seconds parsed from a "try again at ..." message

    @property
    def still_exhausted(self) -> bool:
        return self.returned_limit_reached


def send_ping(
    model: Optional[str] = None,
    timeout: float = 180.0,
    codex_home: str = os.environ.get("CODEX_HOME", ""),
    bypass_approvals: bool = False,
) -> PingResult:
    """Run a tiny Codex turn to open/restart the usage window.

    Uses ``codex exec`` in an ephemeral, git-free, sandbox-restricted temp dir
    so the only side effect is the single minimal request that (re)starts the
    rolling 5-hour window.
    """
    workdir = tempfile.mkdtemp(prefix="codex_maxxer_")
    try:
        result = cr.run_codex_turn(
            prompt=PING_PROMPT,
            cwd=workdir,
            codex_home=codex_home,
            model=model,
            timeout=timeout,
            bypass_approvals=bypass_approvals,
            sandbox=cr.DEFAULT_PING_SANDBOX,
            ephemeral=True,
        )
    finally:
        try:
            import shutil

            shutil.rmtree(workdir, ignore_errors=True)
        except OSError:
            pass

    return PingResult(
        success=result.success,
        stdout=result.stdout,
        stderr=result.stderr,
        returned_limit_reached=result.exhausted,
        duration_seconds=result.duration_seconds,
        reset_at=result.reset_at,
    )
