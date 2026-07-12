"""Persistent Codex app-server JSON-RPC client.

Wraps a single long-lived ``codex app-server`` process (stdio transport) and
exposes the two things the token-maxxer needs from Codex:

* live rate-limit state, via ``account/rateLimits/read`` and the
  ``account/rateLimits/updated`` push notifications (no polling, no subprocess
  spawned per check); and
* structured turn execution, via ``thread/start`` + ``turn/start``, whose
  ``turn/completed`` gives a real success/failure status and ``codexErrorInfo``
  instead of scraping ``codex exec`` stdout for "pong" / "usage limit" text.

The client correlates requests/responses by JSON-RPC id, routes server-initiated
notifications, and auto-restarts the underlying process if it dies.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Optional

from . import rate_limit as rl

logger = logging.getLogger("codex_maxxer.app_server")


class AppServerError(RuntimeError):
    """Raised when the app-server request fails or the connection is lost."""


def _codex_binary() -> str:
    path = shutil.which("codex")
    if not path:
        raise RuntimeError("codex binary not found on PATH")
    return path


def _sandbox_policy(sandbox: Optional[str]) -> dict:
    s = (sandbox or "workspace-write").lower()
    if s in ("read-only", "readonly"):
        return {"type": "readOnly"}
    if s in ("workspace-write", "workspacewrite"):
        return {"type": "workspaceWrite"}
    if "danger" in s or s in ("full", "none"):
        return {"type": "dangerFullAccess"}
    return {"type": "workspaceWrite"}


@dataclass
class TurnResult:
    """Outcome of a single Codex turn run through the app-server."""

    success: bool
    text: str = ""
    error: Optional[str] = None
    duration_seconds: float = 0.0
    exhausted: bool = False
    turn_id: Optional[str] = None
    thread_id: Optional[str] = None


class CodexAppServer:
    """A single persistent ``codex app-server`` connection over stdio."""

    def __init__(
        self,
        codex_home: str = "",
        request_timeout: float = 30.0,
        turn_timeout: float = 1800.0,
    ) -> None:
        self.codex_home = codex_home
        self._request_timeout = request_timeout
        self.turn_timeout = turn_timeout

        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, list]] = {}
        self._turn_waiters: dict[str, dict] = {}
        self._turn_text_buf: list[str] = []
        self._rate_limit_cache: Optional[rl.WindowStatus] = None
        self._dead = False

        self._start()

    # -- lifecycle -----------------------------------------------------------

    def _start(self) -> None:
        env = dict(os.environ)
        if self.codex_home and os.path.isdir(self.codex_home):
            env["CODEX_HOME"] = self.codex_home

        self._proc = subprocess.Popen(
            [_codex_binary(), "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env=env,
        )
        self._dead = False
        self._pending = {}
        self._turn_waiters = {}
        self._turn_text_buf = []

        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

        self.request(
            "initialize",
            {"clientInfo": {"name": "codex-maxxer", "version": "0.1.0"}},
        )
        self.notify("initialized", {})
        self._refresh_rate_limits()

    def _ensure_alive(self) -> None:
        with self._lock:
            alive = (
                self._proc is not None
                and self._proc.poll() is None
                and not self._dead
            )
        if not alive:
            self._restart()

    def _restart(self) -> None:
        try:
            if self._proc is not None:
                self._proc.kill()
        except Exception:
            pass
        try:
            if self._proc is not None:
                self._proc.wait(timeout=5)
        except Exception:
            pass
        self._start()

    def close(self) -> None:
        try:
            if self._proc is not None:
                self._proc.terminate()
        except Exception:
            pass

    def __enter__(self) -> "CodexAppServer":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- transport -----------------------------------------------------------

    def _send(self, msg: dict) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise AppServerError("app-server process is not running")
        self._proc.stdin.write(json.dumps(msg) + "\n")
        self._proc.stdin.flush()

    def request(self, method: str, params: Optional[dict] = None) -> dict:
        self._ensure_alive()
        with self._lock:
            rid = self._next_id
            self._next_id += 1
            event = threading.Event()
            box: list = [None, None]
            self._pending[rid] = (event, box)
        try:
            self._send({"method": method, "id": rid, "params": params or {}})
            if not event.wait(self._request_timeout):
                raise AppServerError(f"request {method!r} timed out")
            result, err = box
            if err is not None:
                if not isinstance(err, BaseException):
                    raise AppServerError(f"app-server error: {err!r}")
                raise err
            return result if result is not None else {}
        finally:
            with self._lock:
                self._pending.pop(rid, None)

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        self._ensure_alive()
        self._send({"method": method, "params": params or {}})

    def _read_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            for raw in self._proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if "method" not in obj and "id" in obj:
                    self._resolve_response(obj)
                elif "method" in obj:
                    self._route_notification(obj)
        except Exception:
            pass
        finally:
            self._mark_dead()

    def _resolve_response(self, obj: dict) -> None:
        rid = obj["id"]
        with self._lock:
            entry = self._pending.get(rid)
        if entry is None:
            return
        event, box = entry
        if "error" in obj:
            box[1] = AppServerError(str(obj["error"]))
        else:
            box[0] = obj.get("result")
        event.set()

    def _mark_dead(self) -> None:
        self._dead = True
        with self._lock:
            for event, box in self._pending.values():
                if box[1] is None:
                    box[1] = AppServerError("app-server connection closed")
                event.set()
            waiters = list(self._turn_waiters.values())
        for box in waiters:
            box["result"] = TurnResult(
                success=False, text="", error="app-server connection closed"
            )
            box["done"] = True
            box["event"].set()

    # -- notifications -------------------------------------------------------

    def _route_notification(self, obj: dict) -> None:
        method = obj.get("method", "")
        params = obj.get("params", {})
        if method == "account/rateLimits/updated":
            st = rl._window_status_from_app_server_result(params)
            if st is not None:
                self._rate_limit_cache = st
        elif method == "turn/completed":
            self._on_turn_completed(params)
        elif method == "item/agentMessage/delta":
            self._accumulate_text(params)
        elif method == "item/completed":
            self._accumulate_completed_text(params)

    def _accumulate_text(self, params: dict) -> None:
        delta = params.get("delta")
        if delta is None:
            delta = params.get("item", {}).get("delta")
        if isinstance(delta, str) and delta:
            self._turn_text_buf.append(delta)

    def _accumulate_completed_text(self, params: dict) -> None:
        item = params.get("item", {})
        if item.get("type") == "agentMessage":
            text = item.get("text")
            if isinstance(text, str) and text:
                self._turn_text_buf = [text]

    def _on_turn_completed(self, params: dict) -> None:
        turn = params.get("turn", {})
        turn_id = turn.get("id")
        if not turn_id or turn_id not in self._turn_waiters:
            return
        box = self._turn_waiters[turn_id]
        status = turn.get("status")
        err_obj = turn.get("error")
        text = "".join(self._turn_text_buf)
        exhausted = self._is_exhausted(err_obj, text)
        success = status == "completed" and err_obj is None
        box["result"] = TurnResult(
            success=success,
            text=text,
            error=_fmt_error(err_obj) if err_obj else None,
            exhausted=exhausted,
            turn_id=turn_id,
            thread_id=box.get("thread_id"),
        )
        box["done"] = True
        box["event"].set()

    @staticmethod
    def _is_exhausted(err_obj: Optional[dict], text: str) -> bool:
        blob = ""
        if err_obj:
            blob += json.dumps(err_obj).lower() + " "
        blob += (text or "").lower()
        return any(
            tok in blob
            for tok in (
                "usage limit",
                "rate limit",
                "quota",
                "429",
                "too many requests",
                "limit reached",
            )
        )

    # -- high level API ------------------------------------------------------

    def read_rate_limits(self) -> Optional[rl.WindowStatus]:
        """Return the latest known rate-limit state (cached + push-updated)."""
        return self._rate_limit_cache

    def _refresh_rate_limits(self) -> Optional[rl.WindowStatus]:
        try:
            result = self.request("account/rateLimits/read", {})
        except AppServerError as exc:
            logger.warning("account/rateLimits/read failed: %s", exc)
            return None
        st = rl._window_status_from_app_server_result(result)
        if st is not None:
            self._rate_limit_cache = st
        return st

    def run_turn(
        self,
        prompt: str,
        *,
        cwd: Optional[str] = None,
        model: Optional[str] = None,
        sandbox: str = "workspace-write",
        approval_policy: str = "on-request",
        timeout: Optional[float] = None,
        goal_mode: bool = False,
        skills: Optional[list[str]] = None,
        resume: Optional[str] = None,
        effort: Optional[str] = None,
    ) -> TurnResult:
        """Run one Codex turn and block until it completes.

        Creates (or resumes) a thread, starts a turn with ``prompt``, waits for
        ``turn/completed``, and returns a structured :class:`TurnResult`.
        """
        self._ensure_alive()
        timeout = timeout or self.turn_timeout
        started = time.time()

        thread_params: dict = {"sandboxPolicy": _sandbox_policy(sandbox)}
        if model:
            thread_params["model"] = model
        if cwd:
            thread_params["cwd"] = cwd
        if approval_policy:
            thread_params["approvalPolicy"] = approval_policy

        thread_id = None
        if resume:
            try:
                thread_id = self._resolve_resume_thread(resume, cwd)
            except Exception as exc:
                logger.warning(
                    "Could not resolve resume thread %r: %s. Falling back to fresh thread.",
                    resume,
                    exc,
                )
                resume = None

        if not thread_id:
            thread = self.request("thread/start", thread_params)
            thread_id = thread["thread"]["id"]

        input_items = [{"type": "text", "text": prompt}]
        for skill in skills or []:
            if skill:
                input_items.append(
                    {"type": "skill", "name": skill.split("/")[-1], "path": skill}
                )

        turn_params: dict = {"threadId": thread_id, "input": input_items}
        if model:
            turn_params["model"] = model
        if effort:
            turn_params["effort"] = effort

        if goal_mode:
            try:
                self.request(
                    "thread/goal/set",
                    {
                        "threadId": thread_id,
                        "objective": prompt,
                        "status": "active",
                    },
                )
            except AppServerError as exc:
                if "thread not found" in str(exc).lower() and resume:
                    logger.warning(
                        "Thread %s not found when setting goal. Falling back to fresh thread.",
                        thread_id,
                    )
                    thread = self.request("thread/start", thread_params)
                    thread_id = thread["thread"]["id"]
                    turn_params["threadId"] = thread_id
                    self.request(
                        "thread/goal/set",
                        {
                            "threadId": thread_id,
                            "objective": prompt,
                            "status": "active",
                        },
                    )
                else:
                    raise

        self._turn_text_buf = []
        try:
            start = self.request("turn/start", turn_params)
        except AppServerError as exc:
            if "thread not found" in str(exc).lower() and resume:
                logger.warning(
                    "Thread %s not found when starting turn. Falling back to fresh thread.",
                    thread_id,
                )
                thread = self.request("thread/start", thread_params)
                thread_id = thread["thread"]["id"]
                turn_params["threadId"] = thread_id
                if goal_mode:
                    self.request(
                        "thread/goal/set",
                        {
                            "threadId": thread_id,
                            "objective": prompt,
                            "status": "active",
                        },
                    )
                start = self.request("turn/start", turn_params)
            else:
                raise

        turn_id = start["turn"]["id"]

        box = {
            "done": False,
            "result": None,
            "thread_id": thread_id,
            "turn_id": turn_id,
            "event": threading.Event(),
        }
        with self._lock:
            self._turn_waiters[turn_id] = box
        try:
            if not box["event"].wait(timeout):
                raise AppServerError(
                    f"turn {turn_id} did not complete within {timeout}s"
                )
        finally:
            with self._lock:
                self._turn_waiters.pop(turn_id, None)

        result = box["result"] or TurnResult(
            success=False, text="", error="turn did not complete", turn_id=turn_id
        )
        result.text = result.text or "".join(self._turn_text_buf)
        result.duration_seconds = time.time() - started
        return result

    def _resolve_resume_thread(self, resume: str, cwd: Optional[str]) -> str:
        if resume == "last":
            listing = self.request(
                "thread/list", {"cwd": cwd, "limit": 1, "sortDirection": "desc"}
            )
            data = listing.get("data") or []
            if not data:
                raise AppServerError("resume=last but no prior thread found")
            return data[0]["id"]
        return resume


def _fmt_error(err_obj: dict) -> str:
    message = err_obj.get("message")
    code = err_obj.get("code")
    if message and code is not None:
        return f"{code}: {message}"
    return message or str(err_obj)


def read_rate_limits_once(codex_home: str = "") -> Optional[rl.WindowStatus]:
    """One-shot: open a connection, read rate limits, close it."""
    with CodexAppServer(codex_home=codex_home) as srv:
        return srv.read_rate_limits()
