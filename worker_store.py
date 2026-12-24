"""Durable queue only. No browser, vendor, email or webhook execution."""
from contextlib import contextmanager
from datetime import date
import json
import os
import re
from pathlib import Path
import secrets
import sqlite3
import time


class Conflict(ValueError):
    pass


def submitting_open(progress):
    """True when any venue/night still has a live submitting flag."""
    sub = (progress or {}).get('submitting') or {}
    if isinstance(sub, dict):
        return any(bool(v) for v in sub.values())
    return bool(sub)


def has_submission_record(progress, meta=None):
    """True when the job already has a booking record or saved evidence."""
    if (meta or {}).get('evidence'):
        return True
    bookings = (progress or {}).get('bookings') or {}
    if not isinstance(bookings, dict):
        return bool(bookings)
    return any(bool(v) for v in bookings.values())


def unresolved_submits(progress):
    """Venue|night keys whose submit was started but has no verified booking
    saved. Only these make a retry unsafe: a submit flag left behind on a
    night that DID book (order id saved) is resolved, not uncertain."""
    progress = progress or {}
    sub = progress.get('submitting') or {}
    booked = progress.get('bookings') or {}
    if not isinstance(sub, dict):
        return ['?'] if sub else []
    out = []
    for night, flag in sub.items():
        if not flag:
            continue
        rec = booked.get(night) if isinstance(booked, dict) else None
        if isinstance(rec, dict) and rec.get('verified') is True and (rec.get('order_id') or rec.get('system')):
            continue
        out.append(night)
    return out


# Self-healing recovery (Tom, Dec 5 2026 exemptions spec secs 2, 5, 6, 10).
# A lost worker claim is requeued with backoff when nothing is mid-submit
# (verified bookings are reused by the worker, never resubmitted); a claim
# lost mid-submit is escalated as submission_uncertain, never retried.
CLAIM_RECOVERY_MAX = 3
CLAIM_RECOVERY_BACKOFF = (300, 900, 2700)
# Booked, but the guest/team confirmation did not go out (e.g. HTTP 429
# send cap): retry the confirmation only, with backoff, then escalate.
CONFIRM_RETRY_BACKOFF = (600, 1800, 3600, 7200, 14400, 28800)
RETRY_IN_MIN, RETRY_IN_MAX = 60, 3600
AWAITING_CUSTOMER_RECHECK = 6 * 3600
CORRECTABLE_FIELDS = ('name', 'first_name', 'last_name', 'email', 'billing_zip', 'phone')
# Open states that the archive sweep may expire once the night is over.
ARCHIVABLE_STATES = ('manual', 'retry', 'queued', 'submission_uncertain', 'needs_review')
TERMINAL_STATES = ('done', 'closed', 'expired')


def _night_end_ts(night_iso):
    """Epoch seconds when a nightlife date is over: 1 AM Pacific next morning."""
    from datetime import datetime, time as dtime, timedelta
    from zoneinfo import ZoneInfo
    d = date.fromisoformat(night_iso)
    end = datetime.combine(d + timedelta(days=1), dtime(1, 0), tzinfo=ZoneInfo('America/Los_Angeles'))
    return end.timestamp()


def _submitted_ts(raw):
    """Best-effort epoch of the guest's sign-up (Posh ISO or website 'MM/DD/YYYY, h:mm:ss AM PT')."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    val = str((raw or {}).get('submitted_at') or '').strip()
    if not val:
        return None
    try:
        return datetime.fromisoformat(val.replace('Z', '+00:00')).timestamp()
    except ValueError:
        pass
    try:
        txt = val.replace(' PT', '').replace(' PST', '').replace(' PDT', '')
        return datetime.strptime(txt, '%m/%d/%Y, %I:%M:%S %p').replace(
            tzinfo=ZoneInfo('America/Los_Angeles')).timestamp()
    except ValueError:
        return None


def expiry_outcome(raw, meta):
    """Classify a past job for the audit trail and the executive summary."""
    bookings = Store.saved_bookings(meta or {})
    if bookings:
        from datetime import timedelta
        booked_nights = {b.get('date') for b in bookings}
        try:
            d, end = date.fromisoformat(raw['start_date']), date.fromisoformat(raw.get('end_date') or raw['start_date'])
            wanted = set()
            while d <= end:
                wanted.add(d.isoformat())
                d += timedelta(days=1)
        except (KeyError, TypeError, ValueError):
            wanted = set()
        return 'booked' if wanted and wanted <= booked_nights else 'partially_booked'
    if unresolved_submits((meta or {}).get('progress')):
        return 'uncertain'
    if ((meta or {}).get('progress') or {}).get('correction'):
        return 'no_guest_reply'
    start = (raw or {}).get('start_date')
    sub = _submitted_ts(raw)
    if start and sub is not None:
        try:
            if sub >= _night_end_ts(start):
                # Signed up after the night was already over: the source
                # (usually a recurring Posh event) still carries an old date.
                return 'signed_up_after_event'
        except ValueError:
            pass
    return 'missed'


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS queue_jobs (
                  ref TEXT PRIMARY KEY, raw TEXT NOT NULL, state TEXT NOT NULL,
                  created REAL NOT NULL, updated REAL NOT NULL, due REAL NOT NULL,
                  attempts INTEGER NOT NULL DEFAULT 0, claim_token TEXT,
                  lease_until REAL, metadata TEXT NOT NULL DEFAULT '{}',
                  reason TEXT NOT NULL DEFAULT '');
                CREATE TABLE IF NOT EXISTS queue_batches (slot TEXT PRIMARY KEY, refs TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS intake_receipts (
                  key TEXT PRIMARY KEY, source TEXT NOT NULL, payload TEXT NOT NULL,
                  state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                  created REAL NOT NULL, due REAL NOT NULL, lease_until REAL);
                CREATE TABLE IF NOT EXISTS legacy_reviews (
                  ref TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, decision TEXT NOT NULL,
                  reason TEXT NOT NULL, reviewed_at REAL NOT NULL);

            ''')
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA synchronous=FULL')
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def decode(row, *, token=False):
        if row is None:
            return None
        out = dict(row)
        for name in ('raw', 'metadata'):
            out[name] = json.loads(out[name])
        if not token:
            out.pop('claim_token', None)
        return out

    def enqueue(self, ref, raw, now=None, reason='', state=None):
        now = time.time() if now is None else now
        if state is None:
            state = 'manual' if reason else 'queued'
        with self.connect() as db:
            db.execute('''INSERT OR IGNORE INTO queue_jobs(ref,raw,state,created,updated,due,reason)
                          VALUES(?,?,?,?,?,?,?)''',
                       (ref, json.dumps(raw), state, now, now, now, reason))
        return self.get(ref)

    def get(self, ref):
        with self.connect() as db:
            return self.decode(db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone())

    def listing(self, state=None, limit=50):
        with self.connect() as db:
            if state:
                rows = db.execute('SELECT * FROM queue_jobs WHERE state=? ORDER BY created,ref LIMIT ?', (state, limit))
            else:
                rows = db.execute('SELECT * FROM queue_jobs ORDER BY created DESC,ref LIMIT ?', (limit,))
            return [self.decode(r) for r in rows]

    def status(self):
        with self.connect() as db:
            return {'counts': dict(db.execute('SELECT state,count(*) FROM queue_jobs GROUP BY state').fetchall()),
                    'execution': 'amyi-own-desktop-only', 'timezone': 'America/Phoenix'}

    @staticmethod
    def expire(db, now):
        """Lost worker claims / expired human pauses.

        Before Dec 5 2026 every lapsed lease went to manual, so a booked job
        whose worker crashed before the confirmation (e.g. Chris Melendez,
        OMNIA Dec 5) sat in the exemptions report with no email sent. Now:
        reconcile first, from the saved per-night progress --
          * a submit started with no verified result -> submission_uncertain
            (escalate; never resubmit);
          * otherwise requeue as retry with backoff (up to CLAIM_RECOVERY_MAX
            recoveries): the worker reuses every verified booking and sends
            only the missing confirmation(s);
          * after that, manual."""
        rows = db.execute("""SELECT * FROM queue_jobs WHERE state IN ('assigned','awaiting_human_verification')
                             AND lease_until<=?""", (now,)).fetchall()
        for row in rows:
            meta = json.loads(row['metadata'] or '{}')
            progress = meta.get('progress') or {}
            pending = unresolved_submits(progress)
            rec = list(meta.get('claim_recovery') or [])
            entry = {'at': now, 'previous_state': row['state'], 'previous_reason': row['reason']}
            if pending:
                state = 'submission_uncertain'
                reason = ('Worker claim expired mid-submit (' + ', '.join(pending) + '); reconcile with the '
                          'provider before any retry. Never resubmitted automatically')
                due = row['due']
            elif len(rec) < CLAIM_RECOVERY_MAX:
                state = 'retry'
                due = now + CLAIM_RECOVERY_BACKOFF[min(len(rec), len(CLAIM_RECOVERY_BACKOFF) - 1)]
                reason = ('Worker claim expired; recovered automatically (retry %d/%d). Verified bookings are '
                          'reused, never resubmitted' % (len(rec) + 1, CLAIM_RECOVERY_MAX))
            else:
                state = 'manual'
                due = row['due']
                reason = ('Desktop lease/human checkpoint expired %d times; outcome requires review'
                          % (len(rec) + 1))
            entry['outcome'] = state
            rec.append(entry)
            meta['claim_recovery'] = rec
            db.execute("""UPDATE queue_jobs SET state=?,reason=?,metadata=?,updated=?,due=?,claim_token=NULL,
                          lease_until=NULL WHERE ref=?""", (state, reason, json.dumps(meta), now, due, row['ref']))

    @staticmethod
    def archive_past(db, now, today=None):
        """Self-healing sweep: open jobs whose whole date range is over move to
        'expired' (kept forever for audit/commission reconciliation; dropped
        from the exceptions list and the evening report). Held refs are left
        alone. Returns the archived refs."""
        if today is None:
            from queue_service import booking_today
            today = booking_today(now)
        today_iso = today.isoformat() if hasattr(today, 'isoformat') else str(today)
        marks = ','.join('?' * len(ARCHIVABLE_STATES))
        rows = db.execute(f"""SELECT * FROM queue_jobs WHERE state IN ({marks})
                              AND COALESCE(json_extract(raw,'$.end_date'), json_extract(raw,'$.start_date'), '') <> ''
                              AND COALESCE(json_extract(raw,'$.end_date'), json_extract(raw,'$.start_date')) < ?""",
                          (*ARCHIVABLE_STATES, today_iso)).fetchall()
        try:
            from queue_service import HELD_REFS
        except Exception:  # noqa: BLE001
            HELD_REFS = frozenset()
        out = []
        for row in rows:
            raw = json.loads(row['raw'])
            if row['ref'].split(':')[0] in HELD_REFS or raw.get('form_ref') in HELD_REFS:
                continue
            meta = json.loads(row['metadata'] or '{}')
            meta['expired'] = {'at': now, 'previous_state': row['state'], 'previous_reason': row['reason'],
                               'outcome': expiry_outcome(raw, meta)}
            db.execute("""UPDATE queue_jobs SET state='expired',reason=?,metadata=?,updated=?,claim_token=NULL,
                          lease_until=NULL WHERE ref=?""",
                       ('Event date passed; archived (' + meta['expired']['outcome'] + ')',
                        json.dumps(meta), now, row['ref']))
            out.append(row['ref'])
        return out

    def claim(self, slot, now, *, allow_new, limit=10, brand=None, exclude_brands=(), active_only=False,
                 venue_group=None):
        """Claim up to `limit` runnable jobs.

        Candidates are ordered by soonest source event date (then arrival), so
        tonight's guests are booked before next month's. Jobs that fail the
        source policy (past date, held, JEWEL after Nov 21 ...) are moved to
        manual on the way and do NOT use up the claim: the next runnable job is
        handed out instead. A genderless Posh ticket on a tickets-only night
        is closed instead (already purchased; no booking and no email).
        `slot=None` (worker mode) records no hourly batch.

        With no brand filter there is one execution lane: a second caller gets
        the same in-flight jobs and does not claim another. With `brand` or
        `exclude_brands` the lane is per brand. An assigned Playmaker job is
        not returned to a GuestlistGo claim and does not block one, and the
        reverse. Jobs outside the filter stay queued for the other worker.
        `active_only` returns the in-scope assigned jobs (or nothing) and
        never claims a new job.
        """
        from worker_brand import batch_slot, in_scope
        exclude_brands = frozenset(exclude_brands or ())
        scoped = bool(brand or exclude_brands)
        slot = batch_slot(slot, brand, exclude_brands)

        # TAO / other-venue lanes (Tom, Dec 24 2026). A venue-group lane is a
        # lane of its own: an assigned TAO job does not block the other lane.
        lane_group = venue_group or None
        scoped = scoped or bool(lane_group)

        def matches(raw, metadata=None):
            if isinstance(raw, str):
                raw = json.loads(raw)
            if (brand or exclude_brands) and not in_scope(raw, brand, exclude_brands):
                return False
            if lane_group:
                from venue_group import job_group
                return job_group(raw, metadata) == lane_group
            return True

        if slot is not None and lane_group:
            slot = f"{slot}|venue:{lane_group}"

        with self.connect() as db:
            self.expire(db, now)
            active = db.execute(
                "SELECT * FROM queue_jobs WHERE state IN ('assigned','awaiting_human_verification') "
                "ORDER BY created,ref").fetchall()
            if scoped:
                active = [row for row in active if matches(row['raw'], row['metadata'])]
            if active:
                # In-scope lane is busy: hand back those jobs only, with tokens.
                return [self.decode(row, token=True) for row in active]
            if active_only:
                return []
            if slot is not None:
                old = db.execute('SELECT refs FROM queue_batches WHERE slot=?', (slot,)).fetchone()
                if old:
                    refs = json.loads(old['refs'])
                    return [self.decode(db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone(), token=True) for ref in refs]
            if not allow_new:
                raise Conflict('New jobs are claimed only in the hourly pickup window (:00 through :09 Phoenix)')
            self.revive_stranded_unposted(db, now)
            self.archive_past(db, now)
            rows = db.execute("""SELECT * FROM queue_jobs WHERE state IN ('queued','retry') AND due<=?
                ORDER BY COALESCE(json_extract(raw,'$.start_date'),'9999-12-31'),created,ref""", (now,)).fetchall()
            from queue_service import TICKETS_ALREADY_PURCHASED, source_policy, booking_today
            today = booking_today(now)
            refs = []
            for row in rows:
                if len(refs) >= limit:
                    break
                ref = row['ref']
                raw = json.loads(row['raw'])
                if not matches(raw, row['metadata']):
                    # Leave the other brand / venue group queued. Do not spend the claim.
                    continue
                reason = source_policy(ref, raw, today)
                if reason == TICKETS_ALREADY_PURCHASED:
                    # Already holding a ticket. Close without booking, email,
                    # or a manual-review alert. Do not spend the claim.
                    db.execute("""UPDATE queue_jobs SET state='closed',reason=?,updated=?,claim_token=NULL,
                                  lease_until=NULL WHERE ref=?""", (reason, now, ref))
                    continue
                if reason:
                    db.execute("UPDATE queue_jobs SET state='manual',reason=?,updated=? WHERE ref=?", (reason, now, ref))
                    continue
                refs.append(ref)
                db.execute("""UPDATE queue_jobs SET state='assigned',claim_token=?,lease_until=?,
                              attempts=attempts+1,updated=? WHERE ref=?""", (secrets.token_urlsafe(32), now + 3600, now, ref))
            if slot is not None:
                db.execute('INSERT INTO queue_batches VALUES(?,?)', (slot, json.dumps(refs)))
            return [self.decode(db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone(), token=True) for ref in refs]

    # Exact reason the worker writes when a list is simply not posted yet.
    UNPOSTED_REASON = 'guest list not posted on TAO yet; nothing submitted'
    UNPOSTED_REASON_URVENUE = 'guest list not posted on urvenue yet; nothing submitted'

    def revive_stranded_unposted(self, db, now):
        """Before Nov 19 2026 a not-yet-posted list used the 3-claim retry limit,
        so future requests (e.g. LAVO Brunch Dec 5/12/19) were parked as manual
        and never re-checked even after TAO posted the list. Put those back in
        retry so the live feed is read again: only future-dated jobs whose
        reason is exactly "not posted", with nothing submitted or booked.
        Returns the revived refs."""
        from queue_service import PHOENIX
        from datetime import datetime
        today = datetime.fromtimestamp(now, PHOENIX).date().isoformat()
        rows = db.execute("""SELECT * FROM queue_jobs WHERE state='manual' AND (reason LIKE ? OR reason LIKE ?)
            AND COALESCE(json_extract(raw,'$.start_date'),'') > ?""",
                          ('%' + self.UNPOSTED_REASON + '%', '%' + self.UNPOSTED_REASON_URVENUE + '%', today)).fetchall()
        revived = []
        for row in rows:
            raw, meta = json.loads(row['raw']), json.loads(row['metadata'] or '{}')
            progress = meta.get('progress') or {}
            if submitting_open(progress) or has_submission_record(progress, meta) or meta.get('revived'):
                continue
            meta['revived'] = {'from_reason': row['reason'], 'at': now}
            db.execute("""UPDATE queue_jobs SET state='retry',attempts=0,due=?,updated=?,metadata=?,
                          reason=? WHERE ref=? AND state='manual'""",
                       (now, now, json.dumps(meta), 'Revived: list not posted earlier; re-checking TAO', row['ref']))
            revived.append(row['ref'])
        return revived

    def exceptions(self, limit=100, now=None):
        """Jobs a person must look at: manual, uncertain submits, and paused or
        retry-pending work. Newest first. No claim tokens."""
        with self.connect() as db:
            if now is not None:
                # Self-heal on every review read (the HTTP handler passes now):
                # recover lapsed claims and archive past events first.
                self.expire(db, now)
                self.archive_past(db, now)
            rows = db.execute("""SELECT * FROM queue_jobs WHERE state IN
                ('manual','submission_uncertain','awaiting_human_verification','retry')
                ORDER BY updated DESC,ref LIMIT ?""", (limit,)).fetchall()
            return [self.decode(r) for r in rows]

    def stall_requeue(self, ref, now, reason=''):
        """Watchdog: put an in-flight or manual job that was never submitted
        back on the queue, due immediately, so a catch-up run can claim it.
        Jobs with any submitting/booking/evidence progress are refused."""
        reason = (reason or 'Stall watchdog: never submitted')[:1000]
        with self.connect() as db:
            self.expire(db, now)
            row = db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone()
            if row is None:
                raise Conflict('Unknown job')
            if row['state'] not in ('assigned', 'manual', 'awaiting_human_verification'):
                raise Conflict('Only an in-flight or manual job can be stall-requeued')
            meta = json.loads(row['metadata'] or '{}')
            progress = meta.get('progress') or {}
            if unresolved_submits(progress) or has_submission_record(progress, meta):
                raise Conflict('Job has submission progress; manual review required')
            meta['stall_requeue'] = {'at': now, 'previous_reason': row['reason'], 'previous_state': row['state']}
            db.execute(
                "UPDATE queue_jobs SET state='queued',reason=?,metadata=?,updated=?,due=?,claim_token=NULL,lease_until=NULL WHERE ref=?",
                (reason, json.dumps(meta), now, now, ref))
        return self.get(ref)


    def owner_requeue(self, ref, approval, now, start_date=None, end_date=None, clear_unsubmitted=False):
        """Owner-approved: put ONE manual, retry, or submission_uncertain job
        back to queued. Only for a job that was never actually submitted (no
        booking record or evidence), so it can never cause a rebook of
        completed work. The approval is recorded.

        Optional start_date/end_date correct a held job whose source date was
        a recurring-series guess, and clear the review flag so the worker can
        book the real night.

        clear_unsubmitted=True (after a TAO-dashboard check found no order)
        drops a bogus submitting flag on a submission_uncertain job whose
        click never registered.
        """
        approval = str(approval or '').strip()
        if not approval:
            raise Conflict('owner approval (message id) required')
        new_start = str(start_date or '').strip() or None
        new_end = str(end_date or '').strip() or new_start
        if new_start:
            try:
                start_d, end_d = date.fromisoformat(new_start), date.fromisoformat(new_end)
            except ValueError:
                raise Conflict('start_date and end_date must be YYYY-MM-DD')
            if end_d < start_d:
                raise Conflict('end_date precedes start_date')
        with self.connect() as db:
            row = db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone()
            if row is None:
                raise Conflict('Unknown job')
            # Owner may also pull a pre-submit retry job forward (Thomas, Nov 15
            # 2026: list opened tonight, don't wait for the hourly retry).
            if row['state'] not in ('manual', 'retry', 'submission_uncertain', 'expired'):
                raise Conflict('Only a manual, retry, submission_uncertain or expired job can be requeued')
            meta = json.loads(row['metadata'] or '{}')
            progress = meta.get('progress') or {}
            if has_submission_record(progress, meta):
                raise Conflict('Job has submission progress; manual review required')
            if submitting_open(progress):
                if not clear_unsubmitted:
                    raise Conflict('Job has a submitting flag; pass clear_unsubmitted after confirming no TAO order')
                cleared = [k for k, v in (progress.get('submitting') or {}).items() if v]
                progress['submitting'] = {}
                meta['progress'] = progress
            else:
                cleared = []
            raw = json.loads(row['raw'])
            record = {'approval': approval[:200], 'at': now, 'previous_reason': row['reason'],
                      'previous_state': row['state']}
            if cleared:
                record['cleared_submitting'] = cleared
            if new_start:
                record['corrected_dates'] = {
                    'from': [raw.get('start_date'), raw.get('end_date')],
                    'to': [new_start, new_end],
                }
                raw['start_date'] = new_start
                raw['end_date'] = new_end
                raw.pop('_action_needed', None)
                raw.pop('_missing_required', None)
            meta['owner_requeue'] = record
            db.execute(
                "UPDATE queue_jobs SET raw=?,state='queued',reason=?,metadata=?,updated=?,due=?,claim_token=NULL WHERE ref=?",
                (json.dumps(raw), 'Owner requeue ' + approval[:200], json.dumps(meta), now, now, ref))
        return self.get(ref)

    def owner_add_night(self, parent_ref, approval, now, venue, date_str, skip_emails=True):
        """Owner-approved: enqueue ONE additional venue/date for an existing
        request without reopening the parent job or rebooking its other nights.

        The child job is queued immediately. Confirmation email is deferred
        (skip_emails) so one complete guest confirmation can go out later.
        Marquee Dayclub is not added on the child job.
        """
        approval = str(approval or "").strip()
        if not approval:
            raise Conflict("owner approval (message id) required")
        venue_in = str(venue or "").strip()
        date_in = str(date_str or "").strip()
        if not venue_in or not date_in:
            raise Conflict("venue and date (YYYY-MM-DD) required")
        try:
            night = date.fromisoformat(date_in)
        except ValueError:
            raise Conflict("date must be YYYY-MM-DD")
        from config import rules
        venue = rules.normalize_venue_name(venue_in)
        if not rules.is_known_vegas_venue(venue):
            raise Conflict("Unsupported venue")
        with self.connect() as db:
            row = db.execute("SELECT * FROM queue_jobs WHERE ref=?", (parent_ref,)).fetchone()
            if row is None:
                raise Conflict("Unknown job")
            raw = json.loads(row["raw"])
            try:
                start, end = date.fromisoformat(raw["start_date"]), date.fromisoformat(raw["end_date"])
            except (KeyError, TypeError, ValueError):
                raise Conflict("Parent job is missing a valid date range")
            if night < start or night > end:
                raise Conflict("Add-night date is outside the parent request range")
            slug = re.sub(r"[^a-z0-9]+", "", venue.lower())[:16]
            child_ref = f"{parent_ref}-add-{night.strftime('%Y%m%d')}-{slug}"
            existing = db.execute("SELECT * FROM queue_jobs WHERE ref=?", (child_ref,)).fetchone()
            if existing:
                if existing["state"] in ("queued", "retry"):
                    return self.decode(existing)
                raise Conflict(f"Add-night job already exists ({existing['state']})")
            child_raw = dict(raw)
            child_raw["venues"] = [venue]
            child_raw["start_date"] = night.isoformat()
            child_raw["end_date"] = night.isoformat()
            child_raw.pop("itinerary", None)
            meta = {
                "parent_ref": parent_ref,
                "add_night": {"venue": venue, "date": night.isoformat()},
                "skip_marquee": True,
                "skip_emails": bool(skip_emails),
                "owner_add_night": {
                    "approval": approval[:200],
                    "at": now,
                    "parent_ref": parent_ref,
                    "venue": venue,
                    "date": night.isoformat(),
                },
            }
            insert_sql = (
                "INSERT INTO queue_jobs(ref,raw,state,created,updated,due,reason,metadata) "
                "VALUES(?,?,?,?,?,?,?,?)"
            )
            db.execute(
                insert_sql,
                (child_ref, json.dumps(child_raw), "queued", now, now, now,
                 "Owner add-night " + approval[:200], json.dumps(meta)),
            )
        return self.get(child_ref)


    def owner_complete(self, ref, approval, now):
        """Owner-approved: mark ONE manual job done from the verified receipts
        the worker already saved when completion was refused. No booking and
        no email happens here. The saved evidence must pass the same
        validate_completion check a live completion would (exact requested
        venue/date receipts, party counts, order ids, guest+team email ids), so
        a venue fallback (e.g. Hakkasan->JEWEL) is still refused."""
        approval = str(approval or '').strip()
        if not approval:
            raise Conflict('owner approval (message id) required')
        with self.connect() as db:
            row = db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone()
            if row is None:
                raise Conflict('Unknown job')
            if row['state'] != 'manual':
                raise Conflict('Only a manual job can be owner-completed')
            meta = json.loads(row['metadata'] or '{}')
            evidence = (meta.get('resolution') or {}).get('evidence')
            if not isinstance(evidence, dict):
                raise Conflict('No saved worker receipts on this job')
            from queue_service import validate_completion
            checked = validate_completion(json.loads(row['raw']), {'evidence': evidence})
            meta['evidence'] = evidence
            meta['venue_changes'] = checked['venue_changes']
            meta['completed_at'] = now
            meta['owner_complete'] = {'approval': approval[:200], 'at': now, 'previous_reason': row['reason']}
            db.execute("UPDATE queue_jobs SET state='done',reason=?,metadata=?,updated=?,claim_token=NULL WHERE ref=?",
                       ('Completed from saved receipts (owner ' + approval[:200] + ')', json.dumps(meta), now, ref))
        return self.get(ref)

    def owner_close(self, ref, approval, now, reason=''):
        """Owner-approved: mark ONE open job closed in the queue only.
        Never books, never emails, and never touches TAO, urvenue or Posh.
        Existing metadata and evidence are kept intact."""
        approval = str(approval or '').strip()
        if not approval:
            raise Conflict('owner approval (message id) required')
        reason = (reason or '').strip()[:1000]
        if not reason:
            raise Conflict('reason required')
        allowed = ('manual', 'retry', 'submission_uncertain', 'needs_review', 'queued', 'expired')
        with self.connect() as db:
            row = db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone()
            if row is None:
                raise Conflict('Unknown job')
            if row['state'] == 'closed':
                return self.decode(row)
            if row['state'] not in allowed:
                raise Conflict('Only a manual, retry, submission_uncertain, needs_review, queued or expired job can be closed')
            meta = json.loads(row['metadata'] or '{}')
            meta['owner_close'] = {'approval': approval[:200], 'at': now,
                                   'previous_state': row['state'], 'previous_reason': row['reason']}
            db.execute(
                "UPDATE queue_jobs SET state='closed',reason=?,metadata=?,updated=?,claim_token=NULL,lease_until=NULL WHERE ref=?",
                (reason, json.dumps(meta), now, ref))
        return self.get(ref)

    def owner_correct(self, ref, approval, now, fields):
        """Owner-approved: apply the guest's corrected details (reply to the
        correction email) to an UNBOOKED job and queue it now. Only the
        listed contact fields change; the original values are kept in
        metadata for audit. Never books or emails by itself."""
        approval = str(approval or '').strip()
        if not approval:
            raise Conflict('owner approval (message id) required')
        if not isinstance(fields, dict) or not fields:
            raise Conflict('fields object required')
        bad = [k for k in fields if k not in CORRECTABLE_FIELDS]
        if bad:
            raise Conflict('only ' + ', '.join(CORRECTABLE_FIELDS) + ' can be corrected')
        with self.connect() as db:
            row = db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone()
            if row is None:
                raise Conflict('Unknown job')
            if row['state'] not in ('retry', 'manual', 'queued', 'expired'):
                raise Conflict('Only a retry, manual, queued or expired job can be corrected')
            meta = json.loads(row['metadata'] or '{}')
            progress = meta.get('progress') or {}
            if unresolved_submits(progress) or has_submission_record(progress, meta):
                raise Conflict('Job has submission progress; manual review required')
            raw = json.loads(row['raw'])
            old = {k: raw.get(k) for k in fields}
            for k, v in fields.items():
                raw[k] = str(v or '').strip()
            if ('first_name' in fields or 'last_name' in fields) and 'name' not in fields:
                raw['name'] = ' '.join(x for x in (raw.get('first_name'), raw.get('last_name')) if x)
            meta.setdefault('owner_correct', []).append({'approval': approval[:200], 'at': now, 'old': old,
                                                         'previous_state': row['state']})
            db.execute("""UPDATE queue_jobs SET raw=?,state='queued',reason=?,metadata=?,updated=?,due=?,attempts=0,
                          claim_token=NULL,lease_until=NULL WHERE ref=?""",
                       (json.dumps(raw), 'Guest details corrected (owner ' + approval[:200] + '); queued',
                        json.dumps(meta), now, now, ref))
        return self.get(ref)

    def all_jobs(self, states=None):
        """Every job (optionally only these states), oldest first. No claim tokens."""
        with self.connect() as db:
            if states:
                marks = ','.join('?' * len(states))
                rows = db.execute(f'SELECT * FROM queue_jobs WHERE state IN ({marks}) ORDER BY created,ref',
                                  tuple(states)).fetchall()
            else:
                rows = db.execute('SELECT * FROM queue_jobs ORDER BY created,ref').fetchall()
            return [self.decode(r) for r in rows]

    def set_meta(self, ref, key, value):
        """Record bookkeeping (e.g. the flag alert result) without a state change."""
        with self.connect() as db:
            row = db.execute('SELECT metadata FROM queue_jobs WHERE ref=?', (ref,)).fetchone()
            if row is None:
                raise Conflict('Unknown job')
            meta = json.loads(row['metadata'] or '{}')
            meta[key] = value
            db.execute('UPDATE queue_jobs SET metadata=? WHERE ref=?', (json.dumps(meta), ref))

    @staticmethod
    def saved_bookings(meta):
        """Verified booking records the worker saved (final evidence, the
        refused-completion evidence, or per-night progress checkpoints)."""
        out, seen = [], set()
        sources = [(meta.get('evidence') or {}).get('bookings'),
                   ((meta.get('resolution') or {}).get('evidence') or {}).get('bookings'),
                   list(((meta.get('progress') or {}).get('bookings') or {}).values())]
        for records in sources:
            for rec in records or []:
                if not isinstance(rec, dict) or rec.get('verified') is not True:
                    continue
                key = rec.get('order_id') or (rec.get('venue'), rec.get('date'), rec.get('system'))
                if key in seen:
                    continue
                seen.add(key)
                out.append(rec)
        return out

    def owner_reconcile(self, ref, approval, now, lookup_prior=None, covered_by=None):
        """Owner-approved: mark ONE manual/submission_uncertain job done from the
        verified bookings the worker already recorded (refused-completion
        evidence or per-night progress), or from a covering job the owner
        names (`covered_by`). Never books and never sends email.

        The bookings must pass validate_completion (exact requested dates,
        party counts, order ids; approved same-night venue fallbacks only), so
        a partial job (a night not booked yet) stays manual. A guest receipt is
        required: the saved send id, the covering job's receipts, or the
        earlier identical email found by lookup_prior(raw, 'guest'). A
        missing team receipt is recorded, not invented."""
        approval = str(approval or '').strip()
        if not approval:
            raise Conflict('owner approval (message id) required')
        with self.connect() as db:
            row = db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone()
            if row is None:
                raise Conflict('Unknown job')
            if row['state'] not in ('manual', 'submission_uncertain', 'expired'):
                raise Conflict('Only a manual, submission_uncertain or expired job can be reconciled')
            meta = json.loads(row['metadata'] or '{}')
            raw = json.loads(row['raw'])
            bookings = self.saved_bookings(meta)
            cover_ref = str(covered_by or '').strip() or None
            cover_row = None
            if cover_ref:
                if cover_ref == ref:
                    raise Conflict('covered_by cannot be this job')
                cover_row = self.decode(db.execute('SELECT * FROM queue_jobs WHERE ref=?', (cover_ref,)).fetchone())
                if cover_row is None:
                    raise Conflict('Unknown covered_by job')
            if not bookings and cover_row:
                bookings = self.saved_bookings(cover_row.get('metadata') or {})
            if not bookings:
                raise Conflict('No verified booking saved on this job')
            receipts = {}
            for source in (((meta.get('resolution') or {}).get('evidence') or {}).get('email_receipts') or []):
                if isinstance(source, dict) and source.get('id') and source.get('kind') in ('guest', 'team'):
                    receipts.setdefault(source['kind'], {'kind': source['kind'], 'id': source['id']})
            for kind, mid in ((meta.get('progress') or {}).get('emails') or {}).items():
                if mid and kind in ('guest', 'team'):
                    receipts.setdefault(kind, {'kind': kind, 'id': mid})
            if cover_row:
                cmeta = cover_row.get('metadata') or {}
                for source in ((cmeta.get('evidence') or {}).get('email_receipts') or []):
                    if isinstance(source, dict) and source.get('id') and source.get('kind') in ('guest', 'team'):
                        receipts.setdefault(source['kind'], {'kind': source['kind'], 'id': source['id']})
                for kind, mid in ((cmeta.get('progress') or {}).get('emails') or {}).items():
                    if mid and kind in ('guest', 'team'):
                        receipts.setdefault(kind, {'kind': kind, 'id': mid})
            if 'guest' not in receipts and lookup_prior:
                prior = lookup_prior(raw, 'guest')
                if prior and prior.get('id'):
                    receipts['guest'] = {'kind': 'guest', 'id': prior['id'], 'prior_send': prior}
            if 'guest' not in receipts:
                raise Conflict('No guest email receipt saved or found in the send log; stays manual')
            evidence = {'verified': True, 'worker': 'owner-reconcile', 'bookings': bookings,
                        'email_receipts': [receipts[k] for k in ('guest', 'team') if k in receipts]}
            from queue_service import validate_completion
            checked = validate_completion(raw, {'evidence': evidence}, require_team_receipt=False)
            meta['evidence'] = evidence
            meta['venue_changes'] = checked['venue_changes']
            meta['completed_at'] = now
            meta['owner_reconcile'] = {'approval': approval[:200], 'at': now, 'previous_state': row['state'],
                                       'previous_reason': row['reason'],
                                       'team_receipt_missing': 'team' not in receipts}
            if cover_ref:
                meta['owner_reconcile']['covered_by'] = cover_ref
            db.execute("UPDATE queue_jobs SET state='done',reason=?,metadata=?,updated=?,claim_token=NULL WHERE ref=?",
                       ('Reconciled from saved verified bookings (owner ' + approval[:200] + '); no booking/email',
                        json.dumps(meta), now, ref))
        return self.get(ref)

    def update(self, ref, token, action, metadata, now, reason=''):
        if not isinstance(metadata, dict):
            raise Conflict('metadata must be an object')
        with self.connect() as db:
            self.expire(db, now)
            row = db.execute('SELECT * FROM queue_jobs WHERE ref=?', (ref,)).fetchone()
            if row is None:
                raise Conflict('Unknown job')
            if not isinstance(token, str) or not token or not secrets.compare_digest(row['claim_token'] or '', token):
                raise Conflict('Invalid job claim')
            saved = json.loads(row['metadata'])
            # Exact completion retry is idempotent; no new claim or side effects.
            if row['state'] == 'done' and action == 'complete' and saved.get('evidence') == metadata.get('evidence'):
                return self.decode(row)
            if row['state'] not in ('assigned', 'awaiting_human_verification'):
                raise Conflict('Job is not active; manual review required')
            state, lease, due = row['state'], row['lease_until'], row['due']
            if action == 'pause_human':
                if state != 'assigned' or not metadata.get('desktop_session_id') or not reason:
                    raise Conflict('Human pause requires a local session ID and reason')
                state, lease = 'awaiting_human_verification', now + 900
                saved['human'] = {'desktop_session_id': metadata['desktop_session_id'], 'paused_at': now,
                                  'reason': reason, 'expires_at': lease}
            elif action == 'resume_human':
                human = saved.get('human', {})
                if (state != 'awaiting_human_verification'
                        or metadata.get('desktop_session_id') != human.get('desktop_session_id')
                        or metadata.get('human_cleared') is not True
                        or metadata.get('clearance_checked') is not True):
                    raise Conflict('AMYI must observe clearance in the SAME local tab/session')
                state, lease = 'assigned', now + 3600
                saved['human']['cleared_at'] = now
            elif action == 'retry':
                if state != 'assigned' or metadata.get('submission_attempted') is not False or not reason:
                    raise Conflict('Retry allowed only for explicit pre-submit failure')
                # A guest list that is simply not posted yet keeps waiting
                # (hourly) until it opens; the source date policy still moves
                # it to manual once the night has passed. Other pre-submit
                # failures keep the 3-claim limit.
                waiting = metadata.get('kind') in ('unposted', 'awaiting_customer')
                state = 'retry' if (waiting or row['attempts'] < 3) else 'manual'
                due = (int(now // 3600) + 1) * 3600
                if metadata.get('kind') == 'awaiting_customer':
                    # Correction email sent; re-check a few times a day until
                    # the owner records the guest's reply (owner-correct).
                    due = now + AWAITING_CUSTOMER_RECHECK
                try:
                    retry_in = int(metadata.get('retry_in') or 0)
                except (TypeError, ValueError):
                    retry_in = 0
                if retry_in:
                    # Worker backoff for a recoverable failure (browser crash,
                    # network, form error): sooner than the next hour.
                    due = now + max(RETRY_IN_MIN, min(retry_in, RETRY_IN_MAX))
                saved['last_retry'] = {'reason': reason, 'at': now, 'kind': metadata.get('kind')}
            elif action == 'handoff_tao':
                # Other-venues worker found this job needs tickets.taogroup.com
                # (closed club falling back to a TAO club, or the Marquee
                # Dayclub add-on). Pre-submit only. Back to retry, due now,
                # pinned to the TAO lane. Saved bookings/progress are kept.
                if state != 'assigned' or metadata.get('submission_attempted') is not False or not reason:
                    raise Conflict('Handoff allowed only for explicit pre-submit state')
                state = 'retry'
                due = now
                hist = list(saved.get('venue_group_handoffs') or [])
                hist.append({'to': 'tao', 'reason': reason, 'at': now})
                saved['venue_group_handoffs'] = hist
                saved['venue_group'] = 'tao'
            elif action == 'confirm_retry':
                # Booking verified, confirmation not delivered (HTTP 429 cap,
                # mail API error). Retry the CONFIRMATION only: the worker
                # reuses the saved bookings and sends just the missing email(s).
                if state != 'assigned' or not reason:
                    raise Conflict('Confirmation retry requires an assigned job and a reason')
                if not self.saved_bookings(saved):
                    raise Conflict('Confirmation retry requires a verified booking saved on the job')
                info = dict(saved.get('confirmation_retry') or {})
                count = int(info.get('count') or 0) + 1
                info.update(count=count, last_reason=reason, at=now)
                if count <= len(CONFIRM_RETRY_BACKOFF):
                    state = 'retry'
                    due = now + CONFIRM_RETRY_BACKOFF[count - 1]
                    info['status'] = 'retry_scheduled'
                    info['next_at'] = due
                else:
                    state = 'manual'
                    info['status'] = 'failed'
                    reason = (f'Booked; confirmation still not delivered after {count - 1} retries ({reason}). '
                              'DO NOT rebook')
                saved['confirmation_retry'] = info
                saved['confirmation_status'] = info['status']
            elif action == 'progress':
                # Worker checkpoint: record per-night bookings/sends as they
                # happen so a crash or email failure never causes a rebook.
                if state != 'assigned' or not isinstance(metadata.get('progress'), dict):
                    raise Conflict('Progress requires an assigned job and a progress object')
                merged = dict(saved.get('progress') or {})
                for key, value in metadata['progress'].items():
                    if key == 'submitting' and isinstance(value, dict):
                        cur = dict(merged.get('submitting') or {})
                        for night, flag in value.items():
                            if flag:
                                cur[night] = True
                            else:
                                cur.pop(night, None)
                        merged['submitting'] = cur
                    elif isinstance(value, dict) and isinstance(merged.get(key), dict):
                        merged[key] = {**merged[key], **value}
                    else:
                        merged[key] = value
                saved['progress'] = merged
            elif action in ('uncertain', 'manual'):
                if not reason:
                    raise Conflict('Actionable reason required')
                state = 'submission_uncertain' if action == 'uncertain' else 'manual'
                saved['resolution'] = metadata
            elif action == 'close':
                from queue_service import TICKETS_ALREADY_PURCHASED
                if state != 'assigned' or reason != TICKETS_ALREADY_PURCHASED:
                    raise Conflict('Only an assigned purchased ticket on a tickets-only night can be closed this way')
                state, lease = 'closed', None
                saved['tickets_already_purchased'] = {'at': now, 'reason': reason}
            elif action == 'complete':
                if state != 'assigned':
                    raise Conflict('Paused verification cannot be marked complete')
                from queue_service import validate_completion
                checked = validate_completion(json.loads(row['raw']), metadata)
                state = 'done'
                saved['evidence'] = metadata['evidence']
                saved['venue_changes'] = checked['venue_changes']
                saved['completed_at'] = now
            else:
                raise Conflict('Unknown action')
            db.execute('''UPDATE queue_jobs SET state=?,metadata=?,reason=?,updated=?,lease_until=?,due=? WHERE ref=?''',
                       (state, json.dumps(saved), reason, now, lease, due, ref))
        return self.get(ref)

    def intake(self, key, source, payload, now):
        with self.connect() as db:
            db.execute('''INSERT OR IGNORE INTO intake_receipts(key,source,payload,created,due,lease_until)
                          VALUES(?,?,?,?,?,?)''', (key, source, json.dumps(payload), now, now, now + 300))
        return key

    def pending_intake(self, now, limit=5):
        # Durable lease avoids overlapping recovery passes. A process dying after
        # Gmail insert is recovered through the existing intake dedupe, not booking.
        with self.connect() as db:
            db.execute("UPDATE intake_receipts SET state='review' WHERE attempts>=3 AND state='pending'")
            rows = db.execute("""SELECT * FROM intake_receipts WHERE state='pending' AND attempts<3
                AND due<=? AND (lease_until IS NULL OR lease_until<=?) ORDER BY created LIMIT ?""", (now, now, limit)).fetchall()
            for row in rows:
                db.execute('UPDATE intake_receipts SET attempts=attempts+1,lease_until=? WHERE key=?', (now + 300, row['key']))
        return [{**dict(r), 'payload': json.loads(r['payload'])} for r in rows]

    def finish_intake(self, key, ok, now):
        with self.connect() as db:
            db.execute("UPDATE intake_receipts SET state=?,due=?,lease_until=NULL WHERE key=?",
                       ('bridged' if ok else 'pending', now + 300, key))

    def intake_listing(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT key,source,state,attempts,created,due FROM intake_receipts ORDER BY created DESC LIMIT 100')]

    def legacy_review(self, ref, fingerprint, decision, reason, now):
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO legacy_reviews VALUES(?,?,?,?,?)', (ref, fingerprint, decision, reason, now))

    def legacy_reviews(self):
        with self.connect() as db:
            return {r['ref']: dict(r) for r in db.execute('SELECT * FROM legacy_reviews')}

    def intake_get(self, key):
        with self.connect() as db:
            row = db.execute('SELECT * FROM intake_receipts WHERE key=?', (key,)).fetchone()
            if not row:
                return None
            return {**dict(row), 'payload': json.loads(row['payload'])}
