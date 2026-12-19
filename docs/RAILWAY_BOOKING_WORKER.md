# Railway booking worker (books queued jobs with no desktop)

`booking_worker.py` runs as a **second Railway service** built from this same
repo/image. It never touches the queue database directly; it uses the AMY
service's authenticated HTTPS API (`/queue/*`, `/send-branded`).

## Pickup schedule (Thomas, Dec 5 2026, America/Phoenix): instant pickup
* The worker polls the queue every ~75 s (`AMY_WORKER_SWEEP_SECONDS`, default 75;
  two cheap GETs: queued + retry jobs due) and starts a pickup the moment a job is
  due, any day, any hour, EXCEPT the quiet window **Thu-Sun from 1:00 AM Pacific
  until 10:00 AM Phoenix** (no polling, no pickups; jobs that arrive then start at
  10:00 AM Phoenix). 1:00 AM America/Los_Angeles is converted via zoneinfo, so the
  window opens at 2:00 AM Phoenix in winter (PST) and 1:00 AM Phoenix in summer
  (PDT). Mon-Wed has no quiet window. This replaces the Nov 9 slot schedule and
  the 15-minute sweep. `AMY_WORKER_DISABLE_QUIET_WINDOW=true` (or `1`) bypasses
  the quiet window for polling and `kick`. Default false, so AMYI's Playmaker
  worker is unchanged. `tools/run_glg_worker_box.sh` sets it true so GuestlistGo
  books 24/7.
* An empty poll launches no browser and logs nothing; idle shows only in the 10-min
  heartbeat. A pickup that handled 0 of the due jobs backs the poll off for 10 min.
  A "retry" job (list not posted / closed) is due at the next top of the hour, as before.
* The loop sleeps 5 s at a time and re-reads wall-clock Phoenix time every step (the
  box VM can pause). `tools/run_worker_box.sh kick` skips the wait (not in the quiet
  window). Each pickup claims ONE job at a time back to back until the queue is empty
  (max 25), so each job has its own one-hour lease, under the box lock. The night-ends
  1 AM Pacific rule (PR #130) is part of the booking rules and is unchanged.

## What it does per job (live mode)
1. `POST /queue/claim {"limit":1}` (server must have `AMY_QUEUE_WORKER_CLAIMS=true`).
2. Re-checks the source rules (`queue_service.source_policy`: past dates, held
   Shanequa/Ashley refs, JEWEL after Nov 21, same-day OMNIA Fri/Sat, mixed
   Drai's, >14 nights, missing consent/party) -> manual.
3. Each sign-up is booked. The worker never considers duplicates (Thomas,
   Nov 23 2026). The per-job ledger still skips a venue/night already booked
   for this job, so a crash/retry never resubmits the same order, and an
   uncertain write is never blindly retried. One guest email and one team
   email still go out per trip, per job. A bounced address is never retried.
   If TAO shows a success page with no order ID (the guest is already on
   that night's list), the night is recorded as booked ("TAO accepted, no
   order id" plus the page URL) and the confirmation is sent.
4. For each exact source venue x night:
   * already booked (worker ledger or server `progress`) -> reuse, never resubmit;
   * ledger says `submitting` with no order -> **uncertain**, never resubmitted;
   * not on TAO's live feed yet -> `retry` (next hour, max 3, then manual);
   * Cloudflare check not cleared after ~5 min of waiting (15 x 20 s reloads) -> manual;
   * list closed / not free / quantity missing -> manual;
   * fills the form through Playmaker's promoter link (`tao_portal`), writes
     `submitting` to the ledger, clicks Submit once, reads the order ID from
     `/orders/confirmation/<id>`, saves a screenshot + sha256, checkpoints
     `progress` on the server. No confirmation -> **uncertain**.
   * Drai's (Thomas, Nov 10 2026): never sign up on Speakeasy and never write
     `submitting` ledger state. Record the night as `email_only`, then send the
     existing Drai's guest confirmation ("You're on the list: Drai's After Hours …",
     door details, Speakeasy Tickets & VIP link) and team@ "Signed up: … - Drai's AH …"
     email, and complete with those guest/team receipts. TAO venues are unchanged.
5. Guest email ("You're on the Playmaker Entertainment guest list for <date>")
   and team email ("Signed up: <name> — <date>" to team@) via `/send-branded`
   (its 20/hour cap and resend guard stay). 429 -> waits up to
   `AMY_WORKER_EMAIL_WAIT_SECONDS` (900), then manual. "duplicate" -> manual
   (no fabricated message IDs). Jarvis's address is hard-blocked.
6. `complete` with evidence (order IDs, party, receipt IDs). Refused -> manual, "DO NOT rebook".

Unexpected errors -> uncertain if a submit had started, else manual. Never a retry loop.

## Stall watchdog (box supervisor)

If a pickup writes no heartbeat or ledger progress for 30 minutes
(`AMY_WORKER_STALL_SECONDS`, default 1800), `stall_watchdog.py --supervise`
kills the hung worker, releases a *worker-held* TAO lock, requeues claimed
jobs that were never submitted, finishes emails for jobs the ledger already
shows as booked (and never resubmits them), logs a `STALL_RESTART` line, and
appends one JSON object to `$AMY_WORKER_DIR/stall_events.jsonl`. It then
touches `run_now` so the skipped work runs immediately instead of waiting for
the next scheduled slot. A long healthy run that keeps making progress is
not treated as a stall.


## Server changes in this PR
* Claims hand out the **soonest event date first**; past-dated/policy-failing jobs
  are moved to manual during the claim and **no longer use up the claim**
  (also fixes the hourly AMYI pickup).
* `AMY_QUEUE_WORKER_CLAIMS=true`: claims allowed any minute (no :00–:09 window,
  no hourly batch). Default off = current AMYI hourly behavior.
* `progress` job action (checkpoint per-night bookings/receipts on an assigned job).
* `GET /queue/exceptions`: manual / submission_uncertain / awaiting_human / retry jobs
  with guest, venue, dates, reason and saved progress (no claim tokens).
* `tao_portal`: optional `AMY_BROWSER_PROXY`, `AMY_BROWSER_HEADLESS`, screenshot +
  pre-submit hook on `submit_registration`.

## Worker service variables
| Variable | Value |
|---|---|
| start command | `python booking_worker.py --loop` |
| `AMY_WORKER_MODE` | `dry-run` (default; read-only rehearsal, stops before Submit) / `live` |
| `AMY_WORKER_LIVE_CONFIRM` | `yes` (required for live) |
| `AMY_BASE_URL` | `https://amy-production-1616.up.railway.app` |
| `AMY_QUEUE_API_TOKEN` | same value as the AMY service (Railway reference variable) |
| `BRANDED_SEND_TOKEN` | same value as the AMY service (live only) |
| `AMY_WORKER_DIR` | `/data/worker` on a **volume** (ledger + screenshots) |
| `AMY_BROWSER_PROFILE` | `/data/worker/profile` (keeps Cloudflare clearance cookies) |
| `AMY_BROWSER_PROXY` | residential proxy URL if Cloudflare blocks Railway IPs |
| `SPEAKEASY_EMAIL`, `SPEAKEASY_PASSWORD` | Speakeasy Manager (`https://manager.spkeasy.com/login`) for LIV Nightclub and LIV Beach. After login the worker switches the sidebar to **FOOTFALL LLC** (Promoter groups). Optional `SPEAKEASY_LOGIN_URL` overrides the login page. Drai's is still email-only. Read-only: `python3 booking_worker.py --probe-speakeasy "LIV Nightclub" 2026-12-13` |
| `URVENUE_EMAIL` (default info@playmakerentertainment.com), `URVENUE_PASSWORD` | urvenue.me login for XS, Encore Beach Club (+ At Night). LIV is no longer booked here. The worker tries the UrGuestlist API first (`POST users/login`, `GET guestlist/dayview`, `POST guestlist/mylist` to add), then falls back to the browser on a pre-write API error. A guest is always added, even if already on the list. Set `URVENUE_API_DISABLE=true` to skip the API. Box worker: `/home/box/.config/amy-worker.env`. Missing password + expired session = pre-submit retry, no guest email. Optional `URVENUE_VENUE_IDS` JSON override. Read-only check: `python3 booking_worker.py --probe-urvenue "XS Nightclub" 2026-12-04` |
| `AMY_BROWSER_LAUNCH` | `plain`: start a normal Chrome and attach over CDP (needed for Cloudflare) |
| `AMY_WORKER_ALERTS` | `true` to email team@ (WATCHDOG_ALERT_TO) on each manual/uncertain stop |
| `AMY_SIGNUP_MODE` | must be unset |

AMY service: add `AMY_QUEUE_WORKER_CLAIMS=true` only at go-live, and pause AMYI's
hourly pickup at the same moment (both would otherwise share the in-flight job).

## Probe
`python booking_worker.py --probe` loads the promoter page and one form, reports
whether Cloudflare showed/cleared and which fields exist. No secrets, no guest
data, no fill, no submit.

## Gmail / Drai's intake
Already server-side: `main.py --loop` polls valeconsultingaz@gmail.com every
`AMY_POLL_SECONDS` for website, contact-form and "NEW POSH SIGNUP" mail (Drai's
included) and enqueues them in queue mode; Posh webhooks and the website form
enqueue directly. No new Gmail code was needed.

## Cloudflare findings (box tests, Nov 9 2026)
| Browser | Result |
|---|---|
| Playwright-launched Chrome, headless or headed, fresh or copied profile | stuck on "Just a moment…", even after Thomas clicked the check (re-challenged) |
| AMYI's desktop Chrome via CDP (new tab only) | promoter page + form load, no check |
| Plain `google-chrome --remote-debugging-port` (copied OR fresh profile) in a private Xvfb, attached via `connect_over_cdp` | check clears by itself in ~5 s; promoter page, form, all fields found |

So the fix is `AMY_BROWSER_LAUNCH=plain` (browser_host.py): Chrome started
normally, no Playwright automation flags. Nothing clicks or solves the check.
Untested from Railway's datacenter IPs.

## Two workers on one box

AMYI's Playmaker worker and a GuestlistGo worker share the queue and the TAO
lock, and nothing else.

| | Playmaker (AMYI) | GuestlistGo |
|---|---|---|
| launcher | `tools/run_worker_box.sh` | `tools/run_glg_worker_box.sh` |
| brand env | `AMY_WORKER_EXCLUDE_BRANDS=guestlistgo` | `AMY_WORKER_BRAND=guestlistgo` |
| quiet window | kept (Thu-Sun 1 AM Pacific-10 AM Phoenix) | `AMY_WORKER_DISABLE_QUIET_WINDOW=true` (24/7) |
| state | `/workspace/amy-worker` | `/workspace/guestlistgo-worker` |
| Chrome profile | `/workspace/worker-profile` | `/workspace/guestlistgo-worker-profile` |
| CDP | `9335` | `9345` |
| runtime | `/tmp/amy-worker-runtime` | `/tmp/glg-worker-runtime` |
| settings | `/home/box/.config/amy-worker.env` | `/home/box/.config/guestlistgo-worker.env` |
| alerts | `/workspace/amy-worker/alert.env` | `/workspace/guestlistgo-worker/alert.env` |

`stop` kills only that launcher's pid files, its restart-wrapper loop, and the
Chrome/dbus whose command line contains that worker's state dir, profile, or
runtime. The shared lock stays `/workspace/.tao_browser.lock`
(`AMY_WORKER_BOX_LOCK=true`).

When a GuestlistGo job is queued, Railway AMY POSTs
`GUESTLISTGO_WAKE_WEBHOOK_URL` (auth `GUESTLISTGO_WAKE_WEBHOOK_AUTH`) so the
GuestlistGo wake routine can `ensure` + `kick` immediately. Unset, slow, or
failing wake URLs never block intake. Playmaker's `AMYI_WEBHOOK_URL` is
unchanged.

Deploy order on the box:

1. Deploy this queue API to Railway first. An old API ignores `brand` /
   `exclude_brand` and will still hand an in-flight job to either worker.
2. Put `AMY_WORKER_EXCLUDE_BRANDS=guestlistgo` in
   `/home/box/.config/amy-worker.env` and restart AMYI
   (`tools/run_worker_box.sh stop` then `start`). Confirm `status` shows
   `exclude=guestlistgo` and port `9335`.
3. Write GuestlistGo's env file and its own alert webhook
   (`tools/run_glg_worker_box.sh alert-env` with the GuestlistGo webhook, not
   AMYI's). Then `tools/run_glg_worker_box.sh start`.
4. Confirm the two `status` commands show different pids, ports, and profiles.
   Stopping one must leave the other running.

Until step 2 is done, do not start the GuestlistGo worker. Until step 1 is
done, do not restart AMYI with the exclude filter (the old API would ignore it).

## Running on the Grok Bot box (recommended first)
`tools/run_worker_box.sh start|stop|status|ensure`
* Own Chrome + own profile (`/workspace/worker-profile`) in a private Xvfb; it
  never touches computerUse's Chrome or profile (`/home/box/chrome-profile/*`
  is refused by browser_host.py).
* `AMY_WORKER_BOX_LOCK=true`: each job holds `/workspace/.tao_browser.lock`
  (same lock as `/workspace/tao_lock.sh` / tools/browser_lock.py). If AMYI holds
  it for 20 min the job is released as `retry` (nothing submitted). AMYI's
  computerUse TAO/Speakeasy runs must take the same lock.
* Secrets come from files (queue token, branded-send token) and
  `/home/box/.config/amy-worker.env` (mode 600) for mode/Speakeasy creds.
* Background supervisor (nohup loop) restarts the worker if it exits. The box
  has no systemd or cron; after a box restart run `tools/run_worker_box.sh ensure`
  (one shell command, e.g. from AMYI's daily check). Log: `/workspace/amy-worker/worker.log`.
* Probes: `python booking_worker.py --probe` (TAO) and `--probe-speakeasy`
  (logs in, opens one list, adds nothing). `--probe-speakeasy "LIV Nightclub" 2026-12-13`
  switches to FOOTFALL LLC and reports that night's event without adding a guest.

### LIV / LIV Beach night terms (Nov 21 2026)

LIV and LIV Beach confirmations use Tom's "TOM's V (PME) GUESTLIST" format. The
per-night terms (event, M, F, guestlist cutoff, notes) come from a JSON file read
at send time: `LIV_NIGHT_RULES` (default `/home/box/agent-data/shared/liv-night-rules.json`).
Keys are `"LIV Nightclub|YYYY-MM-DD"` or `"LIV Beach|YYYY-MM-DD"` under `"nights"`;
see `liv_rules.py`. Nothing is guessed: a night with no entry shows the day and the
urvenue event title plus "Guestlist terms will be confirmed", and the worker writes a
`liv_rules_missing` note to `data/alerts.jsonl`.

### ZOUK confirmations (Nov 24 2026)

ZOUK website sign-ups are no longer notify-only. They go through normal intake
(queue job) and the worker, but nothing is submitted anywhere (ZOUK has no
booking platform): the night is recorded `system: email_only`, the guest gets
Tom's "Must show this at the door" confirmation (`worker_emails.zouk_guest_email`;
PME branding, or GuestlistGo branding from confirmations@guestlistgo.me for
guestlistgo.me sign-ups) and team@ gets "Add to ZOUK list: ..." asking the team
to add the guest to the ZOUK list with the venue. Event and terms come from
`zouk-night-rules.json` (`ZOUK|YYYY-MM-DD`: event, women, men, cutoff, drinks;
`notes` is internal and never shown to guests). With no entry for the night the
email uses Tom's default ("Everyone free entry until 1:25 AM or earlier"). Per
Tom's review (Nov 24 2026) there is no "confirmation text" block; the email says
"Show this email at the door with your ID." once. A `closed` / `no_list` night falls back through
DEFAULT_ROUTING (OMNIA first) like Drai's. Mixed ZOUK + other-venue requests go
to review.

### Ghostbar confirmations (Nov 24 2026)

Ghostbar Rooftop Lounge (Palms) works exactly like ZOUK ("Now next is GhostBar -
Very similar!"): website sign-ups go through normal intake into a queue job, the
worker records the night `system: email_only` (venue `Ghostbar`), the guest gets
the same gold "Must show this at the door" card (`worker_emails.ghostbar_guest_email`:
THOMAS VALE'S LIST / ACADEMY, "CONFIRMED on Thomas Vale's guest list", 9 PM to
1 AM, All free, "Arrive early with your entire group; dress code will be
enforced.") and team@ gets "Add to Ghostbar list: ...". GuestlistGo sign-ups get
the GuestlistGo version (no PME / Playmaker / Thomas Vale). Event and terms come
from `ghostbar-night-rules.json` if present (`Ghostbar|YYYY-MM-DD`: event, women,
men, cutoff, drinks, hours e.g. "9pm-1am"; `notes` internal); without an entry
the defaults above are used. A `closed` / `no_list` night falls back through
DEFAULT_ROUTING (OMNIA first). Mixed Ghostbar + other-venue requests go to
review. Shared code: `worker_emails.DOOR_VENUES` / `door_guest_email` /
`door_team_email`. No venue is notify-only any more.
