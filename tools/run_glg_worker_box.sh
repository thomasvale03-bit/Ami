#!/usr/bin/env bash
# GuestlistGo booking worker on the same Grok Bot box as AMYI's Playmaker worker.
#
# Isolated from AMYI:
#   state      /workspace/guestlistgo-worker          (data, pids, log, alert.env)
#   Chrome     /workspace/guestlistgo-worker-profile  CDP port 9345
#   runtime    /tmp/glg-worker-runtime                (private dbus + XDG, not AMYI's)
#   brand      AMY_WORKER_BRAND=guestlistgo           (claims only GuestlistGo jobs)
#   settings   /home/box/.config/guestlistgo-worker.env
#   alerts     /workspace/guestlistgo-worker/alert.env
#              (its own webhook; never AMYI's AMYI_WEBHOOK_URL)
#
# Shared on purpose: /workspace/.tao_browser.lock (AMY_WORKER_BOX_LOCK=true).
# Both workers and AMYI's computerUse TAO runs take that one lock.
#
# Start this only after the queue API is deployed and AMYI's worker is running
# with AMY_WORKER_EXCLUDE_BRANDS=guestlistgo. Otherwise AMYI's unscoped claim
# can still take a GuestlistGo job.
#
# Usage: tools/run_glg_worker_box.sh start|stop|status|ensure|kick|run-now|alert-env
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
export AMY_WORKER_HOME="${AMY_WORKER_HOME:-/workspace/guestlistgo-worker}"
export AMY_WORKER_DIR="${AMY_WORKER_DIR:-$AMY_WORKER_HOME/data}"
export AMY_WORKER_BRAND="${AMY_WORKER_BRAND:-guestlistgo}"
# GuestlistGo books 24/7. Playmaker keeps the Thu-Sun quiet window (default off).
export AMY_WORKER_DISABLE_QUIET_WINDOW="${AMY_WORKER_DISABLE_QUIET_WINDOW:-true}"
export AMY_BROWSER_CDP_PORT="${AMY_BROWSER_CDP_PORT:-9345}"
export AMY_BROWSER_PROFILE="${AMY_BROWSER_PROFILE:-/workspace/guestlistgo-worker-profile}"
export AMY_BROWSER_RUNTIME_DIR="${AMY_BROWSER_RUNTIME_DIR:-/tmp/glg-worker-runtime}"
export AMY_BROWSER_LOG="${AMY_BROWSER_LOG:-$AMY_WORKER_HOME/chrome.log}"
export AMY_ALERT_ENV="${AMY_ALERT_ENV:-$AMY_WORKER_HOME/alert.env}"
export AMY_WORKER_ENV_FILE="${AMY_WORKER_ENV_FILE:-/home/box/.config/guestlistgo-worker.env}"
# A parent shell that just managed AMYI must not hand its webhook to this worker.
unset AMYI_WEBHOOK_URL AMYI_WEBHOOK_AUTH
exec "$HERE/run_worker_box.sh" "$@"
