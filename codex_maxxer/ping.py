"""Send a minimal Codex message to start a fresh five-hour usage window.

This is the *only* action that costs tokens. It is performed deliberately,
exactly when the previous window has reset, in order to (re)start the rolling
5-hour timer. Everything else in this project reads the local logs DB for free.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import Optional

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


def _codex_binary() -> str:
    path = shutil.which("codex")
    if not path:
        raise RuntimeError("codex binary not found on PATH")
    return path


def _looks_exhausted(text: str) -> bool:
    t = text.lower()
    return any(
        tok in t
        for tok in (
            "limit reached",
            "usage limit",
            "quota",
            "429",
            "rate limit",
            "too many requests",
        )
    )


_RESET_RE = re.compile(
    r"try again at\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm))",
    re.IGNORECASE,
)


def _parse_reset_time(text: str) -> Optional[int]:
    """Extract a reset timestamp from a 'try again at 6:01 AM' style message.

    The time is local to the machine running codex (the same clock this tool
    uses), so we parse it with the local timezone.
    """
    m = _RESET_RE.search(text)
    if not m:
        return None
    raw = m.group(1).lower().replace(" ", "")
    try:
        parsed = time.strptime(raw, "%I:%M%p")
    except ValueError:
        try:
            parsed = time.strptime(raw, "%I%p")
        except ValueError:
            return None
    now = time.localtime()
    candidate = time.struct_time(
        (
            now.tm_year,
            now.tm_mon,
            now.tm_mday,
            parsed.tm_hour,
            parsed.tm_min,
            0,
            now.tm_wday,
            now.tm_yday,
            now.tm_isdst,
        )
    )
    epoch = time.mktime(candidate)
    if epoch <= time.time():
        epoch += 24 * 60 * 60
    return int(epoch)


def send_ping(
    model: Optional[str] = None,
    timeout: float = 180.0,
    codex_home: str = os.environ.get("CODEX_HOME", ""),
    bypass_approvals: bool = False,
) -> PingResult:
    """Run a tiny Codex turn to open/restart the usage window.

    Uses ``codex exec`` with an ephemeral, git-free, sandbox-restricted run so
    the only side effect is the single minimal request that (re)starts the
    rolling 5-hour window.
    """
    binary = _codex_binary()
    workdir = tempfile.mkdtemp(prefix="codex_maxxer_")

    cmd = [
        binary,
        "exec",
        "--skip-git-repo-check",
        "--ephemeral",
        "-C",
        workdir,
        "-s",
        "read-only",
        PING_PROMPT,
    ]
    if bypass_approvals:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    if model:
        cmd += ["-m", model]

    env = dict(os.environ)
    if codex_home and os.path.isdir(codex_home):
        env["CODEX_HOME"] = codex_home
    elif codex_home:
        logger.warning(
            "CODEX_HOME %s does not exist; not overriding it so codex uses its default home.",
            codex_home,
        )

    started = time.time()
    logger.info("Sending ping: %s", " ".join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=workdir,
        )
        stdout, stderr = proc.stdout or "", proc.stderr or ""
        success = proc.returncode == 0 and not _looks_exhausted(stdout + stderr)
        exhausted = _looks_exhausted(stdout + stderr)
        logger.info(
            "Ping finished rc=%s success=%s exhausted=%s",
            proc.returncode,
            success,
            exhausted,
        )
        if not success:
            if stderr.strip():
                logger.warning("Ping stderr:\n%s", stderr.strip())
            if stdout.strip():
                logger.warning("Ping stdout:\n%s", stdout.strip())
        reset_at = _parse_reset_time(stdout + "\n" + stderr)
        if exhausted and reset_at:
            logger.info(
                "Parsed reset time from limit message: %s",
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(reset_at)),
            )
        return PingResult(
            success=success,
            stdout=stdout,
            stderr=stderr,
            returned_limit_reached=exhausted,
            duration_seconds=time.time() - started,
            reset_at=reset_at,
        )
    except subprocess.TimeoutExpired as e:
        logger.warning("Ping timed out after %.1fs", timeout)
        stdout = (e.stdout or "") if isinstance(e.stdout, str) else ""
        stderr = (e.stderr or "") if isinstance(e.stderr, str) else ""
        return PingResult(
            success=False,
            stdout=stdout,
            stderr=stderr,
            returned_limit_reached=_looks_exhausted(stdout + stderr),
            duration_seconds=time.time() - started,
            reset_at=_parse_reset_time(stdout + "\n" + stderr),
        )
    finally:
        try:
            shutil.rmtree(workdir, ignore_errors=True)
        except OSError:
            pass
