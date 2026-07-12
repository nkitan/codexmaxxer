"""Unit tests for the queue feature (config parsing, ordering, dispatch).

These run with the standard library only (no third-party deps), so they work
with a bare ``python -m unittest`` and never invoke the real ``codex`` binary.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from codex_maxxer import codex_run as cr
from codex_maxxer import dispatch as d
from codex_maxxer import queue_config as qc


class _FakeTurn:
    """Minimal stand-in for ``app_server.TurnResult``."""

    def __init__(
        self,
        success=True,
        exhausted=False,
        stdout="",
        stderr="",
        returncode=0,
        interrupted=False,
        duration_seconds=0.0,
    ) -> None:
        self.success = success
        self.exhausted = exhausted
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode
        self.interrupted = interrupted
        self.duration_seconds = duration_seconds
        self.error: str | None = None


class _FakeClient:
    """Stand-in for ``app_server.CodexAppServer`` whose ``run_turn`` is scriptable."""

    def __init__(self, respond=None) -> None:
        self.calls: list[dict] = []
        self.respond = respond or (lambda **_kw: _FakeTurn())

    def run_turn(
        self,
        prompt,
        *,
        cwd=None,
        model=None,
        sandbox=None,
        approval_policy=None,
        timeout=None,
        goal_mode=None,
        json_schema=None,
        resume=None,
        skills=None,
    ) -> _FakeTurn:
        self.calls.append(
            {
                "prompt": prompt,
                "cwd": cwd,
                "model": model,
                "sandbox": sandbox,
                "approval_policy": approval_policy,
                "timeout": timeout,
                "goal_mode": goal_mode,
                "json_schema": json_schema,
                "resume": resume,
                "skills": skills,
            }
        )
        return self.respond(
            prompt=prompt,
            cwd=cwd,
            model=model,
            sandbox=sandbox,
            approval_policy=approval_policy,
            timeout=timeout,
            goal_mode=goal_mode,
            json_schema=json_schema,
            resume=resume,
            skills=skills,
        )

    def close(self) -> None:  # pragma: no cover - not exercised here
        pass


TOML = """
[defaults]
model = "gpt-5.4"
bypass_approvals = true
timeout_seconds = 600

[projects.low]
path = "/tmp/low"
priority = 10
prompts = ["low prompt one"]

[projects.high]
path = "/tmp/high"
priority = 100
goal_mode = true
skills = ["customize-opencode"]
prompts = ["high prompt one", "high prompt two"]

[projects.mid]
path = "/tmp/mid"
priority = 50
prompts = ["mid prompt one"]
"""


class QueueConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.path = Path(self.tmp) / "queue.toml"
        self.path.write_text(TOML)

    def test_parses_and_sorts_by_priority_desc(self) -> None:
        cfg = qc.load_queue_config(self.path)
        names = [p.name for p in cfg.projects]
        self.assertEqual(names, ["high", "mid", "low"])
        high = cfg.projects[0]
        self.assertTrue(high.goal_mode)
        self.assertEqual(high.skills, ["customize-opencode"])
        self.assertEqual(len(high.prompts), 2)

    def test_defaults_are_inherited(self) -> None:
        cfg = qc.load_queue_config(self.path)
        low = next(p for p in cfg.projects if p.name == "low")
        self.assertEqual(low.model, "gpt-5.4")
        self.assertTrue(low.bypass_approvals)
        self.assertEqual(low.timeout_seconds, 600.0)
        # project-level override wins
        self.assertFalse(low.goal_mode)

    def test_tie_broken_by_name(self) -> None:
        toml = """
        [projects.b]
        path = "/tmp/b"
        priority = 5
        prompts = ["x"]
        [projects.a]
        path = "/tmp/a"
        priority = 5
        prompts = ["x"]
        """
        p = Path(self.tmp) / "tie.toml"
        p.write_text(toml)
        cfg = qc.load_queue_config(p)
        self.assertEqual([j.name for j in cfg.projects], ["a", "b"])

    def test_missing_file_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            qc.load_queue_config(Path(self.tmp) / "nope.toml")

    def test_missing_projects_table_raises(self) -> None:
        p = Path(self.tmp) / "bad.toml"
        p.write_text("[defaults]\nmodel='x'\n")
        with self.assertRaises(ValueError):
            qc.load_queue_config(p)

    def test_bad_types_raise(self) -> None:
        p = Path(self.tmp) / "bad2.toml"
        p.write_text(
            "[projects.x]\npath='/tmp/x'\npriority='notint'\nprompts=['y']\n"
        )
        with self.assertRaises(ValueError):
            qc.load_queue_config(p)

    def test_runnable_excludes_missing_paths(self) -> None:
        # /tmp/low etc. do not exist, so nothing is runnable here.
        cfg = qc.load_queue_config(self.path)
        self.assertEqual(cfg.runnable, [])
        # A project with no prompts is not runnable either.
        p = Path(self.tmp) / "noprompt.toml"
        p.write_text("[projects.z]\npath='/tmp'\npriority=1\nprompts=[]\n")
        cfg = qc.load_queue_config(p)
        self.assertEqual(cfg.runnable, [])
        self.assertFalse(cfg.projects[0].is_runnable()[0])


class CommandBuilderTests(unittest.TestCase):
    def setUp(self) -> None:
        cr._codex_binary = lambda: "codex"  # type: ignore[assignment]

    def test_goal_and_skills_and_model(self) -> None:
        cmd = cr.build_codex_command(
            prompt="refactor",
            cwd="/repo",
            goal_mode=True,
            skills=["foo", "bar"],
            model="gpt-5.4",
            sandbox="workspace-write",
            ephemeral=False,
        )
        self.assertEqual(cmd[0], "codex")
        self.assertIn("exec", cmd)
        self.assertIn("--enable", cmd)
        self.assertIn("goals", cmd)
        self.assertIn("-m", cmd)
        self.assertIn("gpt-5.4", cmd)
        self.assertIn("-s", cmd)
        self.assertIn("workspace-write", cmd)
        self.assertNotIn("--ephemeral", cmd)
        # skills rendered as @mentions, prepended to the prompt
        prompt = cmd[-1]
        self.assertTrue(prompt.startswith("@foo @bar refactor"))

    def test_default_is_ephemeral_workspace_write(self) -> None:
        # Jobs default to a writable, ephemeral workspace; the ping overrides
        # sandbox explicitly (see ping.send_ping).
        cmd = cr.build_codex_command(prompt="pong", cwd="/tmp")
        self.assertIn("--ephemeral", cmd)
        self.assertIn("workspace-write", cmd)

    def test_resume_last_builds_resume_subcommand(self) -> None:
        cmd = cr.build_codex_command(
            prompt="continue", cwd="/repo", resume="last", ephemeral=True
        )
        self.assertIn("resume", cmd)
        self.assertIn("--last", cmd)
        # ephemeral must be suppressed when resuming (session must persist)
        self.assertNotIn("--ephemeral", cmd)
        # prompt is the trailing arg after resume --last
        self.assertEqual(cmd[-1], "continue")
        self.assertEqual(cmd[cmd.index("resume") + 2], "continue")

    def test_resume_with_session_id(self) -> None:
        cmd = cr.build_codex_command(
            prompt="go", cwd="/repo", resume="abc-123", goal_mode=True
        )
        idx = cmd.index("resume")
        self.assertEqual(cmd[idx + 1], "abc-123")
        self.assertEqual(cmd[idx + 2], "go")
        self.assertIn("goals", cmd)
        self.assertNotIn("--last", cmd)


class DispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.codex_home = self.tmp

    def _job(
        self, name: str, prompts: list[str], path_exists: bool = True
    ) -> qc.ProjectJob:
        p = Path(self.tmp) / name
        if path_exists:
            p.mkdir()
        return qc.ProjectJob(
            name=name,
            path=str(p),
            priority=1,
            prompts=[qc.PromptSpec(text=t) for t in prompts],
        )

    def test_dry_run_does_not_call_codex(self) -> None:
        client = _FakeClient()
        results = d.run_queue(
            [self._job("a", ["x"])], client=client, codex_home=self.codex_home, dry_run=True
        )
        self.assertEqual(client.calls, [])
        self.assertTrue(results[0].success)

    def test_ordering_preserved_and_failures_isolated(self) -> None:
        def respond(**kw):
            ok = not kw["prompt"].startswith("FAIL")
            return _FakeTurn(success=ok, stderr="" if ok else "boom")

        client = _FakeClient(respond)
        jobs = [
            self._job("first", ["hello"]),
            self._job("second", ["FAIL me"]),
            self._job("third", ["world"]),
        ]
        results = d.run_queue(jobs, client=client, codex_home=self.codex_home, dry_run=False)
        # All prompts attempted in order (including the failing one).
        self.assertEqual(
            [c["prompt"] for c in client.calls], ["hello", "FAIL me", "world"]
        )
        # Failure of one project does not stop the others.
        by_name = {r.name: r for r in results}
        self.assertTrue(by_name["first"].success)
        self.assertFalse(by_name["second"].success)
        self.assertTrue(by_name["third"].success)

    def test_only_filter_skips_completed(self) -> None:
        client = _FakeClient()
        jobs = [self._job("a", ["x"]), self._job("b", ["y"])]
        results = d.run_queue(
            jobs, client=client, codex_home=self.codex_home, dry_run=False, only={"b"}
        )
        self.assertEqual([r.name for r in results], ["b"])

    def test_unrunnable_project_is_skipped(self) -> None:
        client = _FakeClient()
        job = self._job("missing", ["x"], path_exists=False)
        res = d.dispatch_project(job, client=client, codex_home=self.codex_home)
        self.assertTrue(res.skipped)
        self.assertFalse(res.success)
        self.assertEqual(client.calls, [])

    def test_per_prompt_model_override(self) -> None:
        seen: list[tuple[str, object]] = []
        client = _FakeClient(
            lambda **kw: seen.append((kw["prompt"], kw["model"])) or _FakeTurn()
        )
        job = qc.ProjectJob(
            name="p",
            path=str(Path(self.tmp) / "p"),
            priority=1,
            model="gpt-5.4",
            prompts=[
                qc.PromptSpec(text="default model"),
                qc.PromptSpec(text="mini model", model="gpt-5.4-mini"),
            ],
        )
        Path(job.path).mkdir()
        d.dispatch_project(job, client=client, codex_home=self.codex_home)
        self.assertEqual(
            seen, [("default model", "gpt-5.4"), ("mini model", "gpt-5.4-mini")]
        )

    def test_per_prompt_model_parsed_from_toml(self) -> None:
        toml = """
        [projects.x]
        path = "/tmp/x"
        priority = 1
        prompts = [
            "plain",
            { prompt = "with model", model = "gpt-5.4-mini" },
            { text = "with text key" },
        ]
        """
        p = Path(self.tmp) / "per.toml"
        p.write_text(toml)
        cfg = qc.load_queue_config(p)
        specs = cfg.projects[0].prompts
        self.assertEqual(specs[0].text, "plain")
        self.assertIsNone(specs[0].model)
        self.assertEqual(specs[1].text, "with model")
        self.assertEqual(specs[1].model, "gpt-5.4-mini")
        self.assertEqual(specs[2].text, "with text key")
        self.assertIsNone(specs[2].model)

    def test_per_prompt_skills_and_goal_mode(self) -> None:
        seen: list[tuple[str, object, object]] = []
        client = _FakeClient(
            lambda **kw: seen.append((kw["prompt"], kw["skills"], kw["goal_mode"]))
            or _FakeTurn()
        )
        job = qc.ProjectJob(
            name="p",
            path=str(Path(self.tmp) / "p"),
            priority=1,
            model="gpt-5.4",
            goal_mode=True,
            skills=["base"],
            prompts=[
                qc.PromptSpec(text="inherit both"),
                qc.PromptSpec(text="override skills", skills=["only-this"]),
                qc.PromptSpec(text="toggle goal off", goal_mode=False),
            ],
        )
        Path(job.path).mkdir()
        d.dispatch_project(job, client=client, codex_home=self.codex_home)
        self.assertEqual(
            seen,
            [
                ("inherit both", ["base"], True),
                ("override skills", ["only-this"], True),
                ("toggle goal off", ["base"], False),
            ],
        )


if __name__ == "__main__":
    unittest.main()
