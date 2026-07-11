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
| `-v`, `--verbose` | Enable debug logging. |

> **Note on `--bypass-approvals`:** it disables Codex's approval/sandbox prompts
> so the tool can run unattended. Only use it where you fully trust the prompt —
> by design the ping prompt is fixed and trivial.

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
    ping.py         # send the single minimal Codex turn
deploy/             # systemd unit, logrotate, and deploy helper
```

## License

See [LICENSE](./LICENSE).
