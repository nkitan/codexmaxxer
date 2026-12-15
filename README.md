# codex-maxxer

Keep a fresh Codex 5‑hour usage window by pinging _exactly_ at reset — and never
waste a single token checking the limit.

## What it does

Codex's rolling usage cap is a 5‑hour window (`rate_limits.primary`,
`window_minutes == 300`). When the window is exhausted it can't slide, so its
`reset_at` is stable. `codex-maxxer` watches that reset time and fires **one**
minimal request at the moment it arrives, which restarts the rolling timer —
keeping the window maximally available with minimal token spend.

The trick: it learns the reset time from the **live Codex app-server**
(`codex app-server`, stdio JSON-RPC) it keeps connected. Reading
`account/rateLimits/read` (plus `account/rateLimits/updated` push
notifications) costs **zero tokens**. The only token‑costing action is the
deliberate ping itself. (Older versions scraped Codex's local
`logs_*.sqlite`; Codex v0.144+ no longer persists rate-limit records there,
so that path is gone — the app-server is the single source of truth.)

## How it works

1. **Learn (free).** One persistent `codex app-server` connection reports the
   primary window's `limit_reached`, `used_percent` and `reset_at` via
   `account/rateLimits/read`, kept current by `account/rateLimits/updated`
   notifications. We care about `limit_reached` and `reset_at`.
2. **Aim.** Target the next ping at `reset_at` (plus a 60s grace delay). If
   you keep using Codex, the window slides; the app-server just reports the
   latest `reset_at` for free and we follow it.
3. **Ping (one token‑costing turn).** When the clock reaches `reset_at`, send a
   single tiny message (`Reply with exactly the single word: pong.`) as a
   turn on that same app-server connection. That (re)starts the 5‑hour timer.
4. **Repeat.** Re‑read the window state (free) to learn the new `reset_at`
   and loop.

Monitoring never spends tokens: it is the app-server's free rate-limit read,
never a ping sent just to "check" the limit. If the app-server is
temporarily unavailable the loop waits and retries rather than guessing.

## Requirements

- Python **>= 3.13**
- The [`codex`](https://github.com/openai/codex) CLI on your `PATH`, recent
  enough to provide `codex app-server` with `account/rateLimits/read`
  (Codex v0.144+; older versions that only wrote `logs_*.sqlite` are not
  supported any more)
- A Codex home directory (default: `~/.config/codex`, or `$CODEX_HOME`)

## Installation

With [`uv`](https://docs.astral.sh/uv/):

```bash
uv sync
```

Or install from the project root:

```bash
pip install -e .
```

This exposes the `codex-maxxer` console script.

## Usage

```bash
# Run forever, pinging exactly at each window reset
codex-maxxer

# Just show the current window status and exit (no ping sent)
codex-maxxer --status

# Run a single cycle (ping if the window has reset) then exit
codex-maxxer --once

# Dry run: do everything except send the real ping
codex-maxxer --dry-run

# Use a specific codex home / model
codex-maxxer --codex-home ~/.config/codex --ping-model gpt-5.4-mini
```

### Options

| Flag | Description |
| --- | --- |
| `--codex-home` | Codex home directory (default: `$CODEX_HOME` or `~/.config/codex`). |
| `--ping-model` | Model used for the minimal ping (default: `gpt-5.4-mini`). |
| `--state-dir` | Directory for `state.json` (default: current directory). |
| `--status` | Print the current 5‑hour window status and exit (no ping). |
| `--once` | Run a single cycle then exit. |
| `--max-cycles` | Stop after this many pings (default: run forever). |
| `--dry-run` | Do everything except actually send the ping. |
| `--bypass-approvals` | Run the ping turn with approval policy `never` (for unattended runs). |
| `--queue-config <file>` | TOML file of projects/prompts to run after each successful ping. |
| `--validate-queue` | Validate the queue config and print the resolved plan, then exit. |
| `--run-queue-once` | Run the queued projects once, immediately, then exit. |
| `-v`, `--verbose` | Enable debug logging. |

> **Note on `--bypass-approvals`:** it sets the ping turn's approval policy to
> `never` so the tool can run unattended (the ping keeps its read-only
> sandbox). Only use it where you fully trust the prompt — by design the ping
> prompt is fixed and trivial.

## Queued multi-project prompts

`codex-maxxer` can also drive real work for you. After it has **confirmed that
the usage window reset** (via the app-server's rate-limit state) **and**
received a **successful `pong`**, it releases a queue of prompts to Codex — one
project at a time, in priority order, with each prompt sent as its own Codex
turn on the same app-server connection.

Define the queue in a simple TOML file (see
[`codex-queue.example.toml`](./codex-queue.example.toml)):

```toml
[defaults]
model = "gpt-5.4"
bypass_approvals = true
timeout_seconds = 1800

[projects.webapp]          # runs FIRST (highest priority)
path = "/srv/projects/webapp"
priority = 100
goal_mode = true           # enables Codex's --enable goals feature
skills = ["customize-opencode"]
  prompts = [
      "Implement the dark mode feature end to end.",
      { prompt = "Write integration tests for the auth flow.", model = "gpt-5.4-mini" },
  ]

[projects.api]             # runs SECOND
path = "/srv/projects/api"
priority = 50
# Continue an existing session instead of starting fresh: "last" resumes the
# newest session recorded in this project directory; a session/thread UUID
# targets one specific conversation.
resume = "last"
prompts = ["Fix the pagination bug in the list endpoint."]
```

Then point the maxxer at it:

```bash
codex-maxxer --queue-config ./codex-queue.example.toml
```

### How it behaves

- **Priority order only.** Projects are sorted by `priority` (descending);
  ties are broken by name for determinism. Lower-priority work never starts
  until higher-priority projects have been attempted.
- **Gated on a real reset + pong.** Jobs are dispatched *only* when the window
  has actually reset **and** the ping returned successfully (not still
  `limit reached`). If the ping reports the window is still exhausted, the
  queue is skipped for that cycle.
- **One cycle per reset.** Completion is tracked per reset epoch, so each
  project runs at most once per fresh 5‑hour window. Projects that fail are
  retried on the next cycle; a project that succeeds is not re-run.
- **Goal mode & skills.** `goal_mode = true` passes `--enable goals` to Codex;
  `skills` are injected as `@skill` mentions prepended to each prompt.
- **Per-prompt overrides.** Any prompt may be a table with a `prompt` (or
  `text`) field plus optional `model`, `skills` and `goal_mode` overrides that
  win over the project/`[defaults]` values for just that turn:

  ```toml
  prompts = [
      "Use the project defaults.",
      { prompt = "Use a cheaper model + a skill for this turn.", model = "gpt-5.4-mini", skills = ["customize-opencode"], goal_mode = true },
  ]
  ```
- **Resume a session.** Set `resume = "last"` (or a specific session/thread
  UUID) on a project to continue an existing Codex session instead of starting
  a new one; the queued prompts are sent into that resumed session in order.
- **Robust by default.** A failure in one project (or one prompt) never aborts
  the queue — the next project is attempted. Per-prompt `max_retries` controls
  automatic retries; every invocation is wrapped so crashes are reported as a
  failed result rather than killing the loop.

### Queue commands

| Flag | Description |
| --- | --- |
| `--queue-config <file>` | Enable the queue; run it after each successful ping. |
| `--validate-queue` | Parse the config, print the resolved run order, and exit (no Codex calls). |
| `--run-queue-once` | Run all runnable projects exactly once, immediately, then exit. |
| `--dry-run` | With any of the above, exercise the logic without invoking Codex. |

Example:

```bash
# Preview the resolved plan (priority order, runnable checks)
codex-maxxer --queue-config ./codex-queue.example.toml --validate-queue

# Run the queue once, right now, without waiting for a reset
codex-maxxer --queue-config ./codex-queue.example.toml --run-queue-once
```

## State

`codex-maxxer` writes a small `state.json` (last ping time, target reset time,
cycle count, last status) into the state directory. It is git‑ignored and safe
to delete.

## Running as a service (Linux / systemd)

The `deploy/` folder contains a systemd unit, a logrotate config, and a helper
script that renders the unit from placeholders:

```bash
sudo ./deploy/deploy-as-service.sh
```

Useful flags: `--user`, `--project-dir`, `--codex-home`, `--log-file`,
`--no-bypass`. The service auto‑restarts, logs to a file (so it works even when
journald is set to `Storage=none`), and is capped to 512 MB / low CPU weight for
small single‑board machines.

## Project layout

```
codex_maxxer/
    __main__.py     # CLI entrypoint / argument parsing
    core.py         # scheduling loop (learn → aim → ping → repeat)
    app_server.py   # persistent `codex app-server` JSON-RPC client (rate limits + turns)
    rate_limit.py   # window status from the app-server (account/rateLimits/*)
    ping.py         # send the single minimal "pong" turn via the app-server
    dispatch.py     # priority-ordered, fault-tolerant job runner (via app-server)
    queue_config.py # parse/validate the TOML project-prompt queue
    codex_run.py    # legacy direct `codex exec` runner + command builder;
                    # not used by the current loop (kept, with tests, for reference)
deploy/             # systemd unit, logrotate, and deploy helper
```

## License

See [LICENSE](./LICENSE).
