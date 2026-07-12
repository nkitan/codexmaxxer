"""Priority-ordered, fault-tolerant runner for queued project jobs.

Given a list of :class:`ProjectJob` (already sorted by priority), this module
runs each project against Codex *sequentially* and in priority order, never
aborting the remaining queue when one project fails. Each prompt within a
project is itself run as its own Codex turn, retried up to ``max_retries`` times.

All Codex interaction is funnelled through a persistent :class:`CodexAppServer`
connection (passed in by the caller), so this module contains no subprocess
logic of its own.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Optional, Sequence

from .queue_config import ProjectJob

if TYPE_CHECKING:
    from . import app_server as _as

logger = logging.getLogger("codex_maxxer.dispatch")


@dataclass
class PromptResult:
    prompt: str
    success: bool
    duration_seconds: float
    attempt: int = 1
    error: Optional[str] = None
    dry_run: bool = False


@dataclass
class ProjectResult:
    name: str
    path: str
    success: bool
    skipped: bool = False
    skip_reason: str = ""
    prompts: list[PromptResult] = field(default_factory=list)
    attempts: int = 0
    error: Optional[str] = None

    @property
    def ran(self) -> bool:
        return not self.skipped


def dispatch_project(
    job: ProjectJob,
    *,
    client: "_as.CodexAppServer",
    codex_home: str = "",
    dry_run: bool = False,
) -> ProjectResult:
    """Run every prompt of ``job`` in order; return a structured result."""
    ok, reason = job.is_runnable()
    if not ok:
        logger.warning("Skipping project '%s': %s", job.name, reason)
        return ProjectResult(
            name=job.name,
            path=job.path,
            success=False,
            skipped=True,
            skip_reason=reason,
        )

    logger.info(
        "Dispatching project '%s' (priority=%s, prompts=%d, goal_mode=%s, skills=%s, resume=%s)",
        job.name,
        job.priority,
        len(job.prompts),
        job.goal_mode,
        job.skills,
        job.resume,
    )

    prompt_results: list[PromptResult] = []
    total_attempts = 0
    project_failed = False

    for ps in job.prompts:
        text = ps.text
        model = ps.model or job.model
        skills = ps.skills if ps.skills is not None else job.skills
        goal_mode = ps.goal_mode if ps.goal_mode is not None else job.goal_mode
        if dry_run:
            logger.info("[dry-run] would run codex in %s: %s", job.cwd, text[:120])
            prompt_results.append(
                PromptResult(prompt=text, success=True, duration_seconds=0.0, dry_run=True)
            )
            continue

        prompt_ok = False
        last_err: Optional[str] = None
        for attempt in range(1, job.max_retries + 2):
            total_attempts += 1
            try:
                res = client.run_turn(
                    text,
                    cwd=job.cwd,
                    model=model,
                    sandbox=job.sandbox,
                    approval_policy="never" if job.bypass_approvals else "on-request",
                    timeout=job.timeout_seconds,
                    goal_mode=goal_mode,
                    skills=skills,
                    resume=job.resume,
                )
            except Exception as exc:  # noqa: BLE001 - keep the queue alive
                last_err = f"{type(exc).__name__}: {exc}"
                logger.exception("Project '%s' prompt crashed: %s", job.name, exc)
            else:
                last_err = res.error
                if res.success:
                    prompt_ok = True
                    logger.info(
                        "Project '%s' prompt succeeded (attempt %d, %.1fs)",
                        job.name,
                        attempt,
                        res.duration_seconds,
                    )
                    prompt_results.append(
                        PromptResult(
                            prompt=text,
                            success=True,
                            duration_seconds=res.duration_seconds,
                            attempt=attempt,
                        )
                    )
                    break
                logger.warning(
                    "Project '%s' prompt failed (attempt %d/%d): %s",
                    job.name,
                    attempt,
                    job.max_retries + 1,
                    (res.error or "").strip()[:200],
                )
            if attempt <= job.max_retries:
                logger.info("Retrying project '%s' prompt (attempt %d)", job.name, attempt + 1)

        if not prompt_ok:
            project_failed = True
            prompt_results.append(
                PromptResult(
                    prompt=text,
                    success=False,
                    duration_seconds=0.0,
                    attempt=total_attempts,
                    error=last_err,
                )
            )

    success = (not project_failed) and any(r.success for r in prompt_results)
    result = ProjectResult(
        name=job.name,
        path=job.path,
        success=success,
        prompts=prompt_results,
        attempts=total_attempts,
        error=None if success else "one or more prompts failed",
    )
    if success:
        logger.info("Project '%s' completed successfully", job.name)
    else:
        logger.warning("Project '%s' did NOT complete successfully", job.name)
    return result


def run_queue(
    projects: Sequence[ProjectJob],
    *,
    client: "_as.CodexAppServer",
    codex_home: str = "",
    dry_run: bool = False,
    only: Optional[set[str]] = None,
) -> list[ProjectResult]:
    """Run ``projects`` in priority order; return one result per project.

    ``only`` restricts execution to the named projects (used to skip projects
    already completed in the current reset cycle). Projects are assumed to be
    pre-sorted; ordering is preserved.
    """
    results: list[ProjectResult] = []
    for job in projects:
        if only is not None and job.name not in only:
            logger.debug("Skipping already-completed project '%s'", job.name)
            continue
        results.append(
            dispatch_project(job, client=client, codex_home=codex_home, dry_run=dry_run)
        )
    return results


def summarize(results: Sequence[ProjectResult]) -> str:
    """One-line human summary of a batch of project results."""
    if not results:
        return "queue: no projects to run"
    ok = sum(1 for r in results if r.success and not r.skipped)
    skipped = sum(1 for r in results if r.skipped)
    failed = sum(1 for r in results if not r.success and not r.skipped)
    names = ", ".join(r.name for r in results if r.success and not r.skipped)
    return (
        f"queue: {ok} succeeded, {failed} failed, {skipped} skipped"
        + (f" -> {names}" if names else "")
    )
