#!/usr/bin/env bash
# Run one AMY booking worker on the Grok Bot box as a background process.
# Usage: tools/run_worker_box.sh start|stop|status|ensure|kick|run-now|alert-env
#   ensure = start only if not running (safe to call from a routine after a box restart)
#   kick   = ensure running, then ask for an immediate pickup unless it is the quiet
#            window (Thu-Sun 1 AM Pacific-10 AM Phoenix). The worker itself polls the
#            queue every ~75 s and starts a pickup as soon as a job is due (instant
#            pickup), so a kick only skips the wait. A pickup with nothing due is a
#            cheap no-op. AMY_WORKER_DISABLE_QUIET_WINDOW=true bypasses the quiet
#            window (GuestlistGo launcher sets this so that worker books 24/7).
#   run-now = owner-requested pickup outside the schedule: works the whole queue
#            (batches of 25, one guest at a time). Only when Thomas asks.
#
# Two workers can share this box. Stop, status, kick, and run-now touch only this
# worker's pid files, state dir, Chrome profile, CDP port, and runtime dir.
# They never pkill the other brand's stall_watchdog, booking_worker, or Chrome.
# The TAO lock stays shared (AMY_WORKER_BOX_LOCK=true, /workspace/.tao_browser.lock)
# so the two workers and AMYI still take turns in the browser.
#
# AMYI (Playmaker) defaults:
#   home /workspace/amy-worker
#   AMY_WORKER_DIR=/workspace/amy-worker/data
#   Chrome profile /workspace/worker-profile, CDP 9335, runtime /tmp/amy-worker-runtime
#   env /home/box/.config/amy-worker.env
#   On the shared box set AMY_WORKER_EXCLUDE_BRANDS=guestlistgo in that env file
#   so this worker does not claim GuestlistGo jobs.
# GuestlistGo uses tools/run_glg_worker_box.sh (port 9345, its own dirs).
#
# Secrets are read from files (never put on the command line):
#   /home/box/agent-data/amy-queue-client/api-token      -> AMY_QUEUE_API_TOKEN
#   /home/box/.config/amy_branded_send_token              -> BRANDED_SEND_TOKEN
# Settings: $AMY_WORKER_ENV_FILE (KEY=VALUE lines, mode 600), e.g.
#   AMY_WORKER_MODE=dry-run         (live also needs AMY_WORKER_LIVE_CONFIRM=yes)
#   AMY_WORKER_DRAIS=true
#   AMY_WORKER_EXCLUDE_BRANDS=guestlistgo
#   SPEAKEASY_EMAIL=... SPEAKEASY_PASSWORD=...
#   URVENUE_EMAIL=info@playmakerentertainment.com URVENUE_PASSWORD=...
# Monitor alerts: $AMY_ALERT_ENV (default $AMY_WORKER_HOME/alert.env, mode 600)
#   with AMYI_WEBHOOK_URL=... and AMYI_WEBHOOK_AUTH=<full Authorization value>.
#   Each worker has its own file. `alert-env` writes that file from the shell
#   without printing the values. A leaked webhook in the parent shell is ignored.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"

# Paths the wrapper (or the operator) exported. The env file may override them.
RUN="${AMY_WORKER_HOME:-/workspace/amy-worker}"
ENV_FILE="${AMY_WORKER_ENV_FILE:-/home/box/.config/amy-worker.env}"
if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  . "$ENV_FILE"
  set +a
fi
RUN="${AMY_WORKER_HOME:-$RUN}"
DATA="${AMY_WORKER_DIR:-$RUN/data}"
PROFILE="${AMY_BROWSER_PROFILE:-/workspace/worker-profile}"
RUNTIME="${AMY_BROWSER_RUNTIME_DIR:-/tmp/amy-worker-runtime}"
CDP_PORT="${AMY_BROWSER_CDP_PORT:-9335}"
BROWSER_LOG="${AMY_BROWSER_LOG:-$RUN/chrome.log}"
ALERT_ENV="${AMY_ALERT_ENV:-$RUN/alert.env}"
PIDFILE="$RUN/worker.pid"
LOG="$RUN/worker.log"
mkdir -p "$RUN" && chmod 700 "$RUN"

re_escape() {
  # pkill -f matches an extended regex. Keep path dots from matching other workers.
  printf '%s' "$1" | sed -e 's/[][(){}.^$*+?|\\]/\\&/g'
}

cmdline() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ && -r "/proc/$pid/cmdline" ]] || return 1
  tr '\0' ' ' < "/proc/$pid/cmdline"
}

owns_pid() {
  # True when this pid's command line is this worker, not the other brand.
  local cmd
  cmd="$(cmdline "$1" 2>/dev/null || true)"
  [[ -n "$cmd" ]] || return 1
  case "$cmd" in
    *"$DATA"*|*"user-data-dir=$PROFILE"*|*"$RUNTIME"*) return 0 ;;
  esac
  return 1
}

signal_pid() {
  local pid="$1"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 0
  kill -0 "$pid" 2>/dev/null || return 0
  kill "$pid" 2>/dev/null || true
  local pgid
  pgid="$(ps -o pgid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)"
  # Only a session leader (the booking worker's start_new_session). Killing an
  # unrelated process group would take the other worker with it.
  if [[ -n "$pgid" && "$pgid" == "$pid" ]]; then
    kill -- "-$pid" 2>/dev/null || true
  fi
}

kill_descendants() {
  local pid="$1" child
  [[ "$pid" =~ ^[0-9]+$ ]] || return 0
  for child in $(ps -o pid= --ppid "$pid" 2>/dev/null || true); do
    kill_descendants "$child"
  done
  signal_pid "$pid"
}

kill_tree() {
  local pid="$1"
  owns_pid "$pid" || return 0
  local child
  for child in $(ps -o pid= --ppid "$pid" 2>/dev/null || true); do
    kill_descendants "$child"
  done
  signal_pid "$pid"
}

pkill_scoped() {
  local signal="${1:-}" pattern="$2"
  if [[ -n "$signal" ]]; then
    pkill "$signal" -f "$pattern" 2>/dev/null || true
  else
    pkill -f "$pattern" 2>/dev/null || true
  fi
}

running() { [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

start() {
  if running; then echo "already running (pid $(cat "$PIDFILE"))"; return 0; fi
  (
    set -a
    # Drop a webhook inherited from the other worker's shell, then load this
    # worker's own env file and alert file (alert file wins on a later source).
    unset AMYI_WEBHOOK_URL AMYI_WEBHOOK_AUTH
    [[ -f "$ENV_FILE" ]] && . "$ENV_FILE"
    [[ -f "$ALERT_ENV" ]] && . "$ALERT_ENV"
    AMY_ALERT_ENV="$ALERT_ENV"
    AMY_WORKER_HOME="$RUN"
    AMY_WORKER_DIR="$DATA"
    AMY_BROWSER_PROFILE="$PROFILE"
    AMY_BROWSER_CDP_PORT="$CDP_PORT"
    AMY_BROWSER_RUNTIME_DIR="$RUNTIME"
    AMY_BROWSER_LOG="$BROWSER_LOG"
    AMY_QUEUE_API_TOKEN="$(cat /home/box/agent-data/amy-queue-client/api-token)"
    [[ -f /home/box/.config/amy_branded_send_token ]] && BRANDED_SEND_TOKEN="$(cat /home/box/.config/amy_branded_send_token)"
    AMY_BROWSER_LAUNCH=plain                       # plain Chrome + CDP (passes Cloudflare)
    CHROMIUM_PATH="${CHROMIUM_PATH:-/usr/bin/google-chrome}"
    AMY_WORKER_BOX_LOCK=true                       # share /workspace/.tao_browser.lock with AMYI and the other brand
    # Do not set TAO_LOCK_DIR. Both workers serialize on the one shared lock.
    set +a
    unset DISPLAY                                  # private Xvfb; never draws on a desktop
    cd "$REPO"
    # Supervisor: stall watchdog runs the worker and restarts it if a pickup
    # writes no progress for AMY_WORKER_STALL_SECONDS (default 30 min). If the
    # watchdog itself exits, bash restarts it at most once a minute.
    # --worker-dir is on the command line so stop can match this worker only.
    # $0 carries this worker's data dir so stop can match the restart loop
    # without touching the other brand. $1 is the --worker-dir argument.
    nohup bash -c 'while true; do python3 stall_watchdog.py --supervise --worker-dir "$1"; echo "worker exited $? at $(date)"; sleep 60; done' \
      "amy-worker-loop:${DATA}" "$DATA" \
      >> "$LOG" 2>&1 &
    echo $! > "$PIDFILE"
  )
  echo "started (pid $(cat "$PIDFILE")), log $LOG, port $CDP_PORT, profile $PROFILE"
}

stop() {
  local pidfile pid
  # Kill the restart wrapper first so it cannot respawn the watchdog after
  # stop (or leave a duplicate loop behind on the next start).
  if [[ -f "$PIDFILE" ]]; then
    pid="$(cat "$PIDFILE" 2>/dev/null || true)"
    kill_tree "$pid"
  fi
  for pidfile in "$RUN/booking.pid" "$RUN/watchdog.pid" "$RUN/chrome.pid" "$RUN/dbus.pid"; do
    [[ -f "$pidfile" ]] || continue
    pid="$(cat "$pidfile" 2>/dev/null || true)"
    kill_tree "$pid"
  done
  # Orphans whose pid file was lost. The pattern includes this worker's own
  # state dir, Chrome profile, or dbus runtime — never every booking_worker.
  local data_re profile_re runtime_re
  data_re="$(re_escape "$DATA")"
  profile_re="$(re_escape "$PROFILE")"
  runtime_re="$(re_escape "$RUNTIME")"
  # Trailing boundary so /workspace/worker-profile does not match a longer path.
  pkill_scoped "" "amy-worker-loop:${data_re}( |$)"
  pkill_scoped "" "stall_watchdog.py --supervise --worker-dir ${data_re}( |$)"
  pkill_scoped "" "booking_worker.py --loop --worker-dir ${data_re}( |$)"
  sleep 1
  pkill_scoped "-9" "amy-worker-loop:${data_re}( |$)"
  pkill_scoped "-9" "stall_watchdog.py --supervise --worker-dir ${data_re}( |$)"
  pkill_scoped "-9" "booking_worker.py --loop --worker-dir ${data_re}( |$)"
  pkill_scoped "" "user-data-dir=${profile_re}( |$)"
  pkill_scoped "" "dbus-daemon --session --nofork --address=unix:path=${runtime_re}/bus( |$)"
  rm -f "$PIDFILE" "$RUN/booking.pid" "$RUN/watchdog.pid" "$RUN/chrome.pid" "$RUN/dbus.pid"
  echo stopped
}

kick() {
  running || start >/dev/null
  if cd "$REPO" && python3 -c 'import sys,time,booking_worker as b; sys.exit(0 if b.pickup_allowed(time.time()) else 1)'; then
    mkdir -p "$DATA" && touch "$DATA/kick"
    echo "worker pid $(cat "$PIDFILE"): pickup requested (runs within 5 s)"
  else
    echo "worker pid $(cat "$PIDFILE"): quiet window (Thu-Sun 1 AM Pacific-10 AM Phoenix); next pickup $(cd "$REPO" && python3 -c 'import time,booking_worker as b; print(b.next_pickup_label(time.time()))')"
  fi
}

run_now() {
  running || start >/dev/null
  mkdir -p "$DATA" && touch "$DATA/run_now"
  echo "worker pid $(cat "$PIDFILE"): off-schedule pickup of the whole queue requested (starts within 5 s)"
}

alert_env() {
  # Write AMYI_WEBHOOK_URL / AMYI_WEBHOOK_AUTH from this shell's env; never echoes values.
  if [[ -z "${AMYI_WEBHOOK_URL:-}" ]]; then echo "AMYI_WEBHOOK_URL not set in this shell" >&2; exit 1; fi
  umask 077
  { printf 'AMYI_WEBHOOK_URL=%q\n' "$AMYI_WEBHOOK_URL"; printf 'AMYI_WEBHOOK_AUTH=%q\n' "${AMYI_WEBHOOK_AUTH:-}"; } > "$ALERT_ENV.tmp"
  chmod 600 "$ALERT_ENV.tmp" && mv "$ALERT_ENV.tmp" "$ALERT_ENV"
  echo "wrote $ALERT_ENV (mode 600; values not shown)"
}

case "${1:-}" in
  start) start ;;
  kick) kick ;;
  run-now) run_now ;;
  ensure) running && echo "running (pid $(cat "$PIDFILE"))" || start ;;
  stop) stop ;;
  alert-env) alert_env ;;
  status)
    if running; then
      echo "running (pid $(cat "$PIDFILE")) brand=${AMY_WORKER_BRAND:-} exclude=${AMY_WORKER_EXCLUDE_BRANDS:-${AMY_WORKER_EXCLUDE_BRAND:-}} port=${CDP_PORT} profile=${PROFILE} data=${DATA}"
    else
      echo "not running"
    fi
    tail -n 5 "$LOG" 2>/dev/null || true
    ;;
  *) echo "usage: $0 start|stop|status|ensure|kick|run-now|alert-env" >&2; exit 2 ;;
esac
