"""Low-level runner for invoking the Codex CLI non-interactively.

This module centralises every direct invocation of the ``codex`` binary so that
both the minimal "pong" ping (see :mod:`codex_maxxer.ping`) and the queued
project jobs (see :mod:`codex_maxxer.dispatch`) share one well-tested code
path. It is intentionally free of scheduling/queue concerns.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Optional, Sequence

logger = logging.getLogger("codex_maxxer.codex_run")

# When we run queued jobs we must not use an ephemeral, throwaway directory: the
# agent should operate inside the real project tree. The ping, by contrast, uses
# a temp dir + read-only sandbox because it only needs to emit one word.
DEFAULT_PING_SANDBOX = "read-only"
DEFAULT_JOB_SANDBOX = "workspace-write"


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
    """Extract a reset timestamp from a 'try again at 6:01 AM' style message."""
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


def build_codex_command(
    *,
    prompt: str,
    cwd: str,
    model: Optional[str] = None,
    bypass_approvals: bool = False,
    goal_mode: bool = False,
    skills: Sequence[str] = (),
    resume: Optional[str] = None,
    extra_args: Sequence[str] = (),
    sandbox: str = DEFAULT_JOB_SANDBOX,
    ephemeral: bool = True,
) -> list[str]:
    """Assemble the ``codex exec`` command line for a single turn.

    Skills are injected as ``@name`` mentions (Codex's unified mention system
    resolves files, directories, plugins and skills), and goal mode is enabled
    via the ``--enable goals`` feature flag. When ``resume`` is set it must be
    either the literal ``"last"`` (resume the newest session in ``cwd``) or a
    specific session/thread id; the turn then continues that session instead of
    starting fresh. Everything is data-driven so the exact CLI shape can evolve
    in one place.
    """
    binary = _codex_binary()
    cmd: list[str] = [
        binary,
        "exec",
        "--skip-git-repo-check",
        "-C",
        cwd,
        "-s",
        sandbox,
    ]
    # Resuming implies we want the session to persist on disk, so never combine
    # it with --ephemeral.
    if ephemeral and not resume:
        cmd.append("--ephemeral")
    if bypass_approvals:
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    if goal_mode:
        cmd += ["--enable", "goals"]
    if model:
        cmd += ["-m", model]
    if extra_args:
        cmd.extend(extra_args)

    mention = " ".join(f"@{s.strip().lstrip('@')}" for s in skills if s.strip())
    full_prompt = f"{mention} {prompt}".strip() if mention else prompt

    if resume:
        cmd.append("resume")
        if resume == "last":
            cmd.append("--last")
        else:
            cmd.append(resume)
    cmd.append(full_prompt)
    return cmd


@dataclass
class CodexRunResult:
    """Outcome of a single ``codex exec`` invocation."""

    success: bool
    stdout: str
    stderr: str
    returncode: int
    duration_seconds: float
    exhausted: bool  # True if Codex still reports the usage window exhausted
    reset_at: Optional[int] = None  # epoch seconds parsed from a limit message

    @property
    def still_exhausted(self) -> bool:
        return self.exhausted


def run_codex_turn(
    *,
    prompt: str,
    cwd: str,
    codex_home: str = os.environ.get("CODEX_HOME", ""),
    model: Optional[str] = None,
    timeout: float = 1800.0,
    bypass_approvals: bool = False,
    goal_mode: bool = False,
    skills: Sequence[str] = (),
    resume: Optional[str] = None,
    extra_args: Sequence[str] = (),
    sandbox: str = DEFAULT_JOB_SANDBOX,
    ephemeral: bool = True,
) -> CodexRunResult:
    """Execute one Codex turn and return a structured result.

    Network/Codex failures are captured (never raised) so callers can decide
    how to handle them; timeouts return ``success=False`` with whatever output
    was captured.
    """
    cmd = build_codex_command(
        prompt=prompt,
        cwd=cwd,
        model=model,
        bypass_approvals=bypass_approvals,
        goal_mode=goal_mode,
        skills=skills,
        resume=resume,
        extra_args=extra_args,
        sandbox=sandbox,
        ephemeral=ephemeral,
    )

    env = dict(os.environ)
    if codex_home and os.path.isdir(codex_home):
        env["CODEX_HOME"] = codex_home
    elif codex_home:
        logger.warning(
            "CODEX_HOME %s does not exist; not overriding it so codex uses its default home.",
            codex_home,
        )

    started = time.time()
    logger.info("Running codex: %s", " ".join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=cwd,
        )
        stdout, stderr = proc.stdout or "", proc.stderr or ""
        exhausted = _looks_exhausted(stdout + stderr)
        success = proc.returncode == 0 and not exhausted
        if not success:
            if stderr.strip():
                logger.warning("codex stderr:\n%s", stderr.strip())
            if stdout.strip():
                logger.warning("codex stdout:\n%s", stdout.strip())
        reset_at = _parse_reset_time(stdout + "\n" + stderr)
        if exhausted and reset_at:
            logger.info(
                "Parsed reset time from limit message: %s",
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(reset_at)),
            )
        return CodexRunResult(
            success=success,
            stdout=stdout,
            stderr=stderr,
            returncode=proc.returncode,
            duration_seconds=time.time() - started,
            exhausted=exhausted,
            reset_at=reset_at,
        )
    except subprocess.TimeoutExpired as e:
        logger.warning("codex turn timed out after %.1fs", timeout)
        stdout = (e.stdout or "") if isinstance(e.stdout, str) else ""
        stderr = (e.stderr or "") if isinstance(e.stderr, str) else ""
        return CodexRunResult(
            success=False,
            stdout=stdout,
            stderr=stderr,
            returncode=-1,
            duration_seconds=time.time() - started,
            exhausted=_looks_exhausted(stdout + stderr),
            reset_at=_parse_reset_time(stdout + "\n" + stderr),
        )
    except Exception as exc:  # noqa: BLE001 - we surface as a failure result
        logger.exception("Unexpected error running codex: %s", exc)
        return CodexRunResult(
            success=False,
            stdout="",
            stderr=f"{type(exc).__name__}: {exc}",
            returncode=-1,
            duration_seconds=time.time() - started,
            exhausted=False,
            reset_at=None,
        )
