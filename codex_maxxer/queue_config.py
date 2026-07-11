"""Configuration schema for the multi-project prompt queue.

A single TOML file declares one or more *projects*. Each project has a working
directory, a numeric ``priority`` (higher runs first), one or more ``prompts``
to send to Codex sequentially, and optional ``goal_mode`` / ``skills`` toggles.
An optional ``[defaults]`` table supplies values for any field a project omits.

Example::

    [defaults]
    model = "gpt-5.4"
    bypass_approvals = true
    timeout_seconds = 1800

    [projects.webapp]
    path = "/srv/webapp"
    priority = 100
    goal_mode = true
    skills = ["customize-opencode"]
    prompts = [
        "Implement the dark mode feature end to end.",
        "Add integration tests for the auth flow.",
    ]

    [projects.api]
    path = "/srv/api"
    priority = 50
    prompts = ["Fix the pagination bug in the list endpoint."]

Parsing is strict about structure (so misconfiguration fails loudly) but lenient
about individual projects: a project whose ``path`` does not exist is skipped
with a warning rather than aborting the whole queue.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


@dataclass
class ProjectJob:
    """A single project to work on, with its prompts and Codex options."""

    name: str
    path: str
    priority: int = 0
    prompts: list[str] = field(default_factory=list)
    goal_mode: bool = False
    skills: list[str] = field(default_factory=list)
    resume: Optional[str] = None
    model: Optional[str] = None
    sandbox: str = "workspace-write"
    bypass_approvals: bool = False
    timeout_seconds: float = 1800.0
    max_retries: int = 0
    extra_args: list[str] = field(default_factory=list)

    @property
    def cwd(self) -> str:
        return self.path

    def is_runnable(self) -> tuple[bool, str]:
        """Return (ok, reason) describing whether this job can run."""
        if not self.prompts:
            return False, "no prompts configured"
        p = Path(self.path)
        if not p.exists():
            return False, f"path does not exist: {self.path}"
        if not p.is_dir():
            return False, f"path is not a directory: {self.path}"
        return True, ""


@dataclass
class QueueConfig:
    """Parsed, validated, priority-ordered queue."""

    projects: list[ProjectJob]
    raw: dict = field(default_factory=dict)

    @property
    def runnable(self) -> list[ProjectJob]:
        out: list[ProjectJob] = []
        for p in self.projects:
            ok, _ = p.is_runnable()
            if ok:
                out.append(p)
        return out


def _as_str(value: object, field_name: str, project: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(
            f"project '{project}': '{field_name}' must be a string, got {type(value).__name__}"
        )
    return value


def _as_str_list(value: object, field_name: str, project: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(
            f"project '{project}': '{field_name}' must be a list of strings"
        )
    return [str(v) for v in value]


def _as_bool(value: object, field_name: str, project: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(f"project '{project}': '{field_name}' must be a boolean")
    return value


def _as_int(value: object, field_name: str, project: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"project '{project}': '{field_name}' must be an integer")
    return int(value)


def _as_float(value: object, field_name: str, project: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"project '{project}': '{field_name}' must be a number")
    return float(value)


def _parse_project(name: str, raw: dict, defaults: dict) -> ProjectJob:
    def g(key, default):
        return raw.get(key, defaults.get(key, default))

    return ProjectJob(
        name=name,
        path=_as_str(g("path", None), "path", name) or "",
        priority=_as_int(g("priority", 0), "priority", name, 0),
        prompts=_as_str_list(g("prompts", []), "prompts", name),
        goal_mode=_as_bool(g("goal_mode", False), "goal_mode", name, False),
        skills=_as_str_list(g("skills", []), "skills", name),
        resume=_as_str(g("resume", None), "resume", name),
        model=_as_str(g("model", None), "model", name),
        sandbox=_as_str(g("sandbox", "workspace-write"), "sandbox", name) or "workspace-write",
        bypass_approvals=_as_bool(
            g("bypass_approvals", False), "bypass_approvals", name, False
        ),
        timeout_seconds=_as_float(
            g("timeout_seconds", 1800), "timeout_seconds", name, 1800.0
        ),
        max_retries=_as_int(g("max_retries", 0), "max_retries", name, 0),
        extra_args=_as_str_list(g("extra_args", []), "extra_args", name),
    )


def load_queue_config(path: str | os.PathLike) -> QueueConfig:
    """Parse and validate a queue config file.

    Raises ``FileNotFoundError`` if the file is missing and ``ValueError`` on any
    structural problem. Projects are returned sorted by priority (descending),
    ties broken by name for deterministic ordering.
    """
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"queue config not found: {path}")

    with p.open("rb") as fh:
        data = tomllib.load(fh)

    if "projects" not in data or not isinstance(data["projects"], dict):
        raise ValueError(
            f"{p}: missing required [projects] table with at least one entry"
        )

    defaults = data.get("defaults", {})
    if not isinstance(defaults, dict):
        raise ValueError(f"{p}: [defaults] must be a table")

    projects: list[ProjectJob] = []
    for name, raw in data["projects"].items():
        if not isinstance(raw, dict):
            raise ValueError(f"{p}: [projects.{name}] must be a table")
        projects.append(_parse_project(name, raw, defaults))

    projects.sort(key=lambda job: (-job.priority, job.name))
    return QueueConfig(projects=projects, raw=data)
