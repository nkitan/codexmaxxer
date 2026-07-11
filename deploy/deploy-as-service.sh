#!/usr/bin/env bash
#
# Deploy codex-maxxer as a systemd service.
#
# All paths are derived from the environment at deploy time -- nothing is
# hardcoded. The service unit is generated from codex-maxxer.service by
# substituting the resolved values into the __PLACEHOLDER__ tokens.
#
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TEMPLATE="$SCRIPT_DIR/codex-maxxer.service"
UNIT_NAME="codex-maxxer.service"
UNIT_PATH="/etc/systemd/system/$UNIT_NAME"

# --- service user -----------------------------------------------------------
# Prefer the invoking (non-root) user when deployed via sudo; fall back to the
# current user, then to the numeric uid.
SERVICE_USER="${SUDO_USER:-${USER:-$(id -un)}}"

# --- project directory ------------------------------------------------------
# The repo root is the parent of this deploy/ directory.
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"

# --- python interpreter -----------------------------------------------------
PYTHON_BIN="$(command -v python3)"
if [[ -z "$PYTHON_BIN" ]]; then
  echo "ERROR: python3 not found on PATH." >&2
  exit 1
fi

# --- codex binary -> its directory (so the service PATH can find it) --------
CODEX_BIN="$(command -v codex || true)"
if [[ -z "$CODEX_BIN" ]]; then
  echo "ERROR: 'codex' not found on PATH. Install it or add it to PATH." >&2
  exit 1
fi
CODEX_BIN_DIR="$(cd "$(dirname "$CODEX_BIN")" && pwd)"

# --- codex home -------------------------------------------------------------
# Honour $CODEX_HOME if set, else the standard default under the service
# user's home (resolved via getent, not $HOME, which may be /root under sudo).
if [[ -n "${CODEX_HOME:-}" ]]; then
  CODEX_HOME_RESOLVED="$CODEX_HOME"
else
  USER_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"
  CODEX_HOME_RESOLVED="${USER_HOME}/.config/codex"
fi

# --- log file ---------------------------------------------------------------
# Written by the service itself (via StandardOutput=append:), so it works even
# when journald is configured with Storage=none.
LOG_FILE="$PROJECT_DIR/codex-maxxer.log"

# --- optional flags ---------------------------------------------------------
BYPASS="--bypass-approvals"
QUEUE_CONFIG=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --user)        SERVICE_USER="$2"; shift 2;;
    --project-dir) PROJECT_DIR="$2"; shift 2;;
    --codex-home)  CODEX_HOME_RESOLVED="$2"; shift 2;;
    --log-file)    LOG_FILE="$2"; shift 2;;
    --queue-config) QUEUE_CONFIG="--queue-config $2"; shift 2;;
    --no-bypass)   BYPASS=""; shift;;
    -h|--help)
      grep '^#' "$0" | sed 's/^#\s\?//'
      exit 0;;
    *) echo "ERROR: unknown argument: $1" >&2; exit 1;;
  esac
done

# --- sanity checks ----------------------------------------------------------
if ! id "$SERVICE_USER" &>/dev/null; then
  echo "ERROR: service user '$SERVICE_USER' does not exist." >&2
  exit 1
fi
if [[ ! -d "$PROJECT_DIR/codex_maxxer" ]]; then
  echo "ERROR: $PROJECT_DIR does not look like the project root (no codex_maxxer/)." >&2
  exit 1
fi

# --- render the unit --------------------------------------------------------
TMP_UNIT="$(mktemp)"
sed -e "s|__USER__|$SERVICE_USER|g" \
    -e "s|__WORKING_DIR__|$PROJECT_DIR|g" \
    -e "s|__PYTHON__|$PYTHON_BIN|g" \
    -e "s|__CODEX_BIN_DIR__|$CODEX_BIN_DIR|g" \
    -e "s|__CODEX_HOME__|$CODEX_HOME_RESOLVED|g" \
    -e "s|__LOG_FILE__|$LOG_FILE|g" \
    -e "s|__BYPASS__|$BYPASS|g" \
    -e "s|__QUEUE_CONFIG__|$QUEUE_CONFIG|g" \
    "$TEMPLATE" > "$TMP_UNIT"

echo "Deploying with:"
echo "  user        : $SERVICE_USER"
echo "  project     : $PROJECT_DIR"
echo "  python      : $PYTHON_BIN"
echo "  codex bin   : $CODEX_BIN_DIR"
echo "  codex home  : $CODEX_HOME_RESOLVED"
echo "  log file    : $LOG_FILE"
echo "  bypass-approvals: ${BYPASS:-no}"
echo "  queue-config: ${QUEUE_CONFIG:-none}"

sudo cp "$TMP_UNIT" "$UNIT_PATH"
rm -f "$TMP_UNIT"

# --- install logrotate config (keeps the log small on the SBC) ---------------
LOGROTATE_TEMPLATE="$SCRIPT_DIR/codex-maxxer.logrotate"
LOGROTATE_PATH="/etc/logrotate.d/codex-maxxer"
if [[ -f "$LOGROTATE_TEMPLATE" ]]; then
  TMP_ROTATE="$(mktemp)"
  sed -e "s|__LOG_FILE__|$LOG_FILE|g" "$LOGROTATE_TEMPLATE" > "$TMP_ROTATE"
  sudo cp "$TMP_ROTATE" "$LOGROTATE_PATH"
  rm -f "$TMP_ROTATE"
fi

sudo systemctl daemon-reload
sudo systemctl enable --now codex-maxxer

echo
echo "Service enabled and started. Follow logs with:"
echo "  tail -f $LOG_FILE"
