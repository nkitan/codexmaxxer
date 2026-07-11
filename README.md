# codex-maxxer

Keep a fresh Codex 5‑hour usage window by pinging _exactly_ at reset — and never
waste a single token checking the limit.

## What it does

Codex's rolling usage cap is a 5‑hour window (`rate_limits.primary`,
`window_minutes == 300`). When the window is exhausted it can't slide, so its
`reset_at` is stable. `codex-maxxer` watches that reset time and fires **one**
minimal request at the moment it arrives, which restarts the rolling timer —
keeping the window maximally available with minimal token spend.

The trick: it learns the reset time by reading Codex's **local** logs database
(SQLite). That read costs **zero tokens** and makes **no network request**. The
only token‑costing action is the deliberate ping itself.

## How it works

1. **Learn (free).** Read the local `logs_*.sqlite` for the freshest
   `codex.rate_limits.primary` record. We care about `limit_reached` and
   `reset_at`.
2. **Aim.** Target the next ping at `reset_at`. If you keep using Codex, the
   window slides; we just re‑read the (free) local log and follow the latest
   `reset_at`.
3. **Ping (one token‑costing turn).** When the clock reaches `reset_at`, send a
   single tiny message (`Reply with exactly the single word: pong.`). That
   (re)starts the 5‑hour timer.
4. **Repeat.** Re‑read the log to learn the new `reset_at` and loop.

Monitoring is always a local SQLite query — this tool never polls Codex just to
"check" the limit.

## Requirements

- Python **>= 3.13**
- The [`codex`](https://github.com/openai/codex) CLI on your `PATH`
- A Codex home directory with a `logs_*.sqlite` (default: `~/.config/codex`, or
  `$CODEX_HOME`)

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
| `--bypass-approvals` | Pass `--dangerously-bypass-approvals-and-sandbox` to the ping (for unattended runs). |
| `--queue-config <file>` | TOML file of projects/prompts to run after each successful ping. |
| `--validate-queue` | Validate the queue config and print the resolved plan, then exit. |
| `--run-queue-once` | Run the queued projects once, immediately, then exit. |
| `-v`, `--verbose` | Enable debug logging. |

> **Note on `--bypass-approvals`:** it disables Codex's approval/sandbox prompts
> so the tool can run unattended. Only use it where you fully trust the prompt —
> by design the ping prompt is fixed and trivial.

## Queued multi-project prompts

`codex-maxxer` can also drive real work for you. After it has **confirmed that
the usage window reset** (by reading the local logs) **and** received a
**successful `pong`**, it releases a queue of prompts to Codex — one project at
a time, in priority order, with each prompt sent as its own Codex turn.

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
      { prompt = "Use a cheaper model + a skill for this turn.",
        model = "gpt-5.4-mini",
        skills = ["customize-opencode"],
        goal_mode = true },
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
    rate_limit.py   # read window status from the local Codex logs DB
    ping.py         # send the single minimal "pong" turn
    codex_run.py    # low-level, reusable codex exec runner (shared by ping + jobs)
    queue_config.py # parse/validate the TOML project-prompt queue
    dispatch.py     # priority-ordered, fault-tolerant job runner
deploy/             # systemd unit, logrotate, and deploy helper
```

## License

See [LICENSE](./LICENSE).
