"""One durable, non-blocking dispatch loop for the local archive.

All dates are Shanghai calendar dates. Queue deadlines are milliseconds UTC.
Do not hold a SQLite write transaction across any external I/O.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .automation import SyncBusyError, SyncFileLock, acquire_insights_lock
from .config import (
    ArchivePaths, DEFAULT_INSIGHTS_BACKFILL_LOOP_MAX_CONSECUTIVE_ERRORS, DEFAULT_QWEN214_MODEL,
)
from .daily_coverage import coverage_issue, repair_chat_window
from .database import ArchiveDatabase
from .dispatch_state import DispatchClient, DispatchPending, has_unsettled
from .inference_api import APIError, PRINCIPAL, open_api
from .insights import (
    InsightsError, InsightsRunOptions, _load_map_checkpoint, _pack_source_chunks, export_report,
    insights_run_identity, run_daily_insights,
)
from .insights_database import InsightsDatabase
from .insights_sources import chunk_evidence, extract_daily_sources
from .mail_database import MailDatabase
from .meeting_records_database import MeetingRecordsDatabase

TZ = ZoneInfo("Asia/Shanghai")
PILOT = "2026-12-18"
FINAL = {"succeeded", "failed", "expired", "cancelled", "interrupted"}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS work (
    day TEXT PRIMARY KEY, lane TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
    reason TEXT, next_check_at INTEGER NOT NULL DEFAULT 0, run_id INTEGER,
    authorized_hash TEXT, baseline INTEGER, meeting_hash TEXT, source_hash TEXT,
    active INTEGER, completed_parts INTEGER DEFAULT 0, total_parts INTEGER DEFAULT 0,
    promoted INTEGER DEFAULT 0, exported INTEGER DEFAULT 0, acknowledged INTEGER DEFAULT 0,
    repair_after INTEGER DEFAULT 0, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY,v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, day TEXT, at_ms INTEGER, state TEXT, reason TEXT, run_id INTEGER
);
"""


def _queue(paths):
    return paths.insights / "daily-worker.sqlite3"


def _outbox(paths):
    return paths.insights / "dispatch.sqlite3"


def worker_enabled(paths: ArchivePaths) -> bool:
    return (_queue(paths).is_file() or
            (paths.root / "deploy-backups/insights-v21-current.json").is_file())


@contextmanager
def _open(paths, *, readonly=False):
    path = _queue(paths)
    if not readonly:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    uri = path.absolute().as_uri() + ("?mode=ro" if readonly else "?mode=rw")
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        if not readonly:
            db.executescript(_SCHEMA)
        yield db


def _meta(q, key, fallback=""):
    row = q.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row[0] if row else fallback


def _save(q, key, value):
    q.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(value)))


def _due(now):
    return (now.date() - timedelta(days=1 if (now.hour, now.minute) >= (4, 30) else 2)).isoformat()


def _scan(q, now, ms, reports):
    due = _due(now)
    last = _meta(q, "last")
    if last == due and 0 <= ms - int(_meta(q, "scan", "0")) < 300000:
        return
    start = date.fromisoformat(due) - timedelta(days=6)
    if last:
        start = min(start, date.fromisoformat(last) + timedelta(days=1))
    elif due >= PILOT:
        start = min(start, date.fromisoformat(PILOT) - timedelta(days=5))
    while start.isoformat() <= due:
        day = start.isoformat()
        row = q.execute("SELECT * FROM work WHERE day=?", (day,)).fetchone()
        if not row:
            formal = reports.strict_daily(day)
            q.execute("""INSERT OR IGNORE INTO work
                (day,lane,state,run_id,created_at,updated_at) VALUES(?,?,?,?,?,?)""",
                (day, "daily" if day == due else "catchup",
                 "published" if formal else "queued", formal["id"] if formal else None, ms, ms))
        start += timedelta(days=1)
    q.execute("UPDATE work SET lane='catchup' WHERE lane='daily' AND day<?", (due,))
    q.execute("UPDATE work SET lane='daily' WHERE lane='catchup' AND day=?", (due,))
    _save(q, "scan", ms)
    _save(q, "last", max(last, due))


def _record(q, day, ms, **fields):
    if not day:
        _save(q, "history_state", "review" if fields["state"] == "review"
              else fields.get("reason") or fields["state"])
        return
    fields["updated_at"] = ms
    q.execute("UPDATE work SET " + ",".join(k+"=?" for k in fields) + " WHERE day=?",
              (*fields.values(), day))
    if "state" in fields:
        q.execute("""INSERT INTO events(day,at_ms,state,reason,run_id)
            SELECT day,updated_at,state,reason,run_id FROM work WHERE day=? AND
            NOT EXISTS(SELECT 1 FROM events WHERE id=(SELECT max(id) FROM events WHERE day=?)
                AND state=work.state AND reason IS work.reason AND run_id IS work.run_id)""",
            (day, day))


def _timings(paths, data):
    if not data.get("run_id") or not _outbox(paths).is_file():
        return
    with closing(sqlite3.connect(_outbox(paths).absolute().as_uri()+"?mode=ro", uri=True)) as db:
        sample = db.execute("""SELECT count(*),avg(finished_seen-created_at),
            sum(started_seen-created_at),sum(finished_seen-started_seen),count(started_seen)
            FROM dispatch_requests WHERE run_id=? AND phase='done'""",
            (data["run_id"],)).fetchone()
    if sample[4]:
        data.update(queue_seconds_observed=round(sample[2]), model_seconds_observed=round(sample[3]),
                    timed_jobs=sample[4])
    if sample[0] >= 3 and data["state"] in ("running", "pending", "queued"):
        remaining = max(0, data["total_parts"] - data["completed_parts"])
        data["estimated_minutes"] = max(1, round(remaining * sample[1] / 60))


def worker_status(paths, report_date=None):
    data = dict(enabled=worker_enabled(paths), report_date=report_date, state="idle")
    if not _queue(paths).is_file():
        return data
    with _open(paths, readonly=True) as q:
        day = report_date or _meta(q, "last")
        row = q.execute("""SELECT day AS report_date,state,reason,next_check_at,
            completed_parts,total_parts,run_id FROM work WHERE day=?""", (day,)).fetchone()
        if row:
            data.update(dict(row))
            _timings(paths, data)
            cutoff = datetime.fromisoformat(day).replace(tzinfo=TZ, hour=7, minute=30) + timedelta(days=1)
            data["overdue"] = data["state"] != "published" and datetime.now(TZ) >= cutoff
        data["latest_published_date"] = q.execute(
            "SELECT max(day) FROM work WHERE state='published'").fetchone()[0]
        data["history_state"] = _meta(q, "history_state")
    return data


def enqueue(paths, day, snapshot=None, *, manual=True):
    if date.fromisoformat(day).isoformat() != day or day >= datetime.now(TZ).date().isoformat():
        return False
    paths.insights.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        guard = SyncFileLock(paths.insights / "worker.lock")
    except SyncBusyError:
        return False
    try:
        meetings = MeetingRecordsDatabase(paths.meeting_records_database)
        stale = meetings.stale_status(day)
        if snapshot:
            if (stale.get("status") != "pending" or stale["meeting_snapshot_hash"] != snapshot
                    or meetings.snapshot_hash(day) != snapshot):
                return False
        elif stale.get("status") == "pending":
            return False
        formal = InsightsDatabase(paths.insights_database).strict_daily(day)
        now = int(time.time() * 1000)
        with _open(paths) as q:
            old = q.execute("SELECT * FROM work WHERE day=?", (day,)).fetchone()
            if old and old["state"] not in ("published", "pending_refresh", "review"):
                return False
            if old and old["run_id"] and has_unsettled(_outbox(paths)):
                return False
            if formal and not snapshot:
                return True
            if old and old["state"] == "review":
                if not manual or has_unsettled(_outbox(paths)):
                    return False
                if old["run_id"]:
                    with InsightsDatabase(paths.insights_database).connection() as con:
                        failed = con.execute(
                            "SELECT status FROM analysis_runs WHERE id=? AND report_date=?",
                            (old["run_id"], day)).fetchone()
                    if not failed or failed[0] not in ("partial", "error"):
                        # With no new remote submission, resume the original
                        # attempt after a pre-admission credential/capacity fix.
                        if not failed or failed[0] != "running" or old["reason"] not in (
                                "identity_review", "untracked_job", "backend_mismatch"):
                            return False
                        if old["authorized_hash"] != snapshot:
                            return False
                        _record(q, day, now, state="queued", next_check_at=0, reason="manual_retry")
                        return True
                    _record(q, day, now, state="queued", next_check_at=0, run_id=None,
                            authorized_hash=snapshot, reason="manual_retry")
                    return True
            q.execute("""INSERT OR REPLACE INTO work
                (day,lane,authorized_hash,baseline,created_at,updated_at) VALUES(?,?,?,?,?,?)""",
                (day, "refresh" if snapshot else (
                    "daily" if day == _due(datetime.now(TZ)) else "catchup"), snapshot,
                 formal["id"] if formal else None, now, now))
        return True
    finally:
        guard.release()


class QueueRefreshController:
    def __init__(self, paths):
        self.paths = paths

    def start_for_snapshot(self, report_date, snapshot_hash):
        return bool(snapshot_hash) and enqueue(self.paths, report_date, snapshot_hash)

    def status(self):
        if _queue(self.paths).is_file():
            with _open(self.paths, readonly=True) as q:
                row = q.execute("""SELECT day,state FROM work WHERE lane='refresh'
                    ORDER BY created_at DESC LIMIT 1""").fetchone()
                if row:
                    state = {"published": "success", "review": "error",
                             "pending_refresh": "error"}.get(row["state"], "running")
                    return {"status": state, "report_date": row["day"]}
        return {"status": "idle"}


class _Connection:
    def __init__(self, stack):
        self.stack = stack
        self.api = None

    def __getattr__(self, method):
        if self.api is None:
            self.api = self.stack.enter_context(open_api())
        return getattr(self.api, method)


def _admission(paths, api, lane, *, probe=False):
    try:
        status = api.status()
    except APIError as e:
        if probe:
            raise
        raise DispatchPending("identity_review" if e.status in (401, 403, 404, 409)
                              else "coordinator_unavailable", 120) from None
    backends = [b for b in status["backends"] if isinstance(b, dict) and b.get("id") == "214"]
    if len(backends) != 1 or backends[0].get("model") != DEFAULT_QWEN214_MODEL:
        raise DispatchPending("backend_mismatch", 300)
    b = backends[0]
    cap, stamp = b.get("effective_cap"), b.get("observed_at")
    if (status.get("maintenance_paused") is not False or b.get("healthy") is not True
            or b.get("guard_ok") is not True or type(cap) is not int or not 0 < cap <= 16
            or type(stamp) not in (float, int) or not -5 <= time.time() - stamp <= 30):
        raise DispatchPending("capacity_guard", 60)
    if any(j.get("principal") != PRINCIPAL or j.get("state") not in FINAL for j in status["jobs"]):
        raise DispatchPending("untracked_job", 300)
    if probe and not any(j.get("state") == "succeeded" and j.get("backend") == "214"
                         and j.get("esg_eligible") is False and j.get("model") == DEFAULT_QWEN214_MODEL
                         for j in status["jobs"]):
        raise DispatchPending("dedicated_smoke_required", 300)
    if (paths.insights / "pause-submissions").exists() or b.get("recovering") is True:
        raise DispatchPending("recovery_pause", 60)
    # Lower-priority work defers during ambiguous 8->16 recovery. A stable
    # eight-slot backend can still serve a fresh daily report through admission.
    if lane in ("backfill", "catchup") and cap <= 8 and b.get("recovering") is not False:
        raise DispatchPending("recovery_unconfirmed", 300)
    if lane == "backfill":
        used = b.get("usage")
        if isinstance(used, dict):
            used = used.get("total", used.get("used"))
        if type(used) is not int or not 0 <= used < cap / 2:
            raise DispatchPending("history_load", 300)


def _select(q, now, ms):
    pilot = q.execute("SELECT state FROM work WHERE day=?", (PILOT,)).fetchone()
    gated = pilot is not None and pilot[0] != "published"
    return q.execute("""SELECT * FROM work WHERE day<=? AND next_check_at<=?
        AND state NOT IN ('published','pending_refresh','review')
        AND (?=0 OR day>=? OR lane='refresh')
        ORDER BY (day=?) DESC,(lane='refresh') DESC,(day=?) DESC,day LIMIT 1""",
        (_due(now), ms, int(gated), PILOT, _due(now), PILOT)).fetchone()


def _stale(reports, row, reason):
    if row["run_id"]:
        with reports.transaction() as con:
            live = con.execute("SELECT status FROM analysis_runs WHERE id=? AND report_date=?",
                               (row["run_id"], row["day"])).fetchone()
            if live and live[0] == "running":
                reports.finish_run(row["run_id"], status="error", error=reason, activate=False)


def _redact_finished(paths, reports):
    # Recover cleanup after an interruption and cover prior revisions and history.
    with closing(sqlite3.connect(_outbox(paths))) as db:
        ids = [r[0] for r in db.execute("""SELECT DISTINCT run_id FROM dispatch_requests
            WHERE phase IN ('done','expired_unsent') AND envelope_json<>'{}'""")]
        if not ids:
            return
        with reports.connection() as con:
            archived = [(i,) for i in ids if con.execute(
                "SELECT 1 FROM analysis_runs WHERE id=? AND status IN ('success','partial','error')",
                (i,)).fetchone()]
        db.execute("PRAGMA secure_delete=ON")
        with db:
            db.executemany("""UPDATE dispatch_requests SET envelope_json='{}',response_json=NULL
                WHERE run_id=? AND phase IN ('done','expired_unsent')""", archived)


def _finish(paths, q, reports, meetings, row, formal, ms):
    day, ident = row["day"], formal["id"]
    if row["run_id"] and row["run_id"] != ident:
        _stale(reports, row, "replaced_by_formal_daily")
    if row["run_id"] != ident:
        _record(q, day, ms, run_id=ident, promoted=0, exported=0, acknowledged=0, meeting_hash=None)
        row = q.execute("SELECT * FROM work WHERE day=?", (day,)).fetchone()
    if not row["promoted"]:
        reports.promote_daily(ident)
        _record(q, day, ms, promoted=1)
    if not row["exported"]:
        newest = reports.strict_daily(day)
        if not newest or newest["id"] != ident:
            raise DispatchPending("newer_published", 5)
        export_report(paths, formal["report"])
        _record(q, day, ms, exported=1)
    if not row["acknowledged"] and row["meeting_hash"]:
        meetings.mark_refreshed(day, ident, expected_snapshot_hash=row["meeting_hash"])
        _record(q, day, ms, acknowledged=1)
    (paths.insights / ("pending-" + day + ".json")).unlink(missing_ok=True)
    # No further inference is allowed for this settled version. Keep timing
    # metadata, hashes and receipts, discard stored prompts and model output.
    _redact_finished(paths, reports)
    _record(q, day, ms, state="published", reason=None, next_check_at=0,
            completed_parts=row["total_parts"], run_id=ident)


def _snapshot(paths, meetings, day, opts):
    meeting = meetings.snapshot_hash(day)
    source = extract_daily_sources(paths.database, paths.mail_database, day, str(TZ), meetings)
    issue = coverage_issue(paths, source)
    if not source["coverage"].get("complete") or source["coverage"].get("blocking_issues"):
        issue = issue or "incomplete_sources"
    if meetings.snapshot_hash(day) != meeting:
        issue = "meeting_changed"
    return source, meeting, insights_run_identity(source, opts)["source_snapshot_hash"], issue


def _run_day(paths, q, reports, meetings, row, client, now, ms):
    day = row["day"]
    formal = reports.strict_daily(day)
    if formal and formal["id"] != row["baseline"]:
        _finish(paths, q, reports, meetings, row, formal, ms)
        return
    stale = meetings.stale_status(day)
    auth = row["authorized_hash"]
    if ((stale["status"] == "pending" and not auth) or
            (auth and (auth != meetings.snapshot_hash(day) or stale.get("meeting_snapshot_hash") != auth))):
        _stale(reports, row, "meeting_changed")
        _record(q, day, ms, state="pending_refresh", reason="meeting_changed", next_check_at=0)
        return
    active = day == _due(now) if row["active"] is None else bool(row["active"])
    path = paths.insights / ("pending-" + day + ".json")
    opts = InsightsRunOptions(report_date=day, trigger="manual" if auth else "scheduled",
        activate=active, include_carryover=active, map_checkpoint_path=path)
    source, meeting, digest, issue = _snapshot(paths, meetings, day, opts)
    if issue:
        _record(q, day, ms, state="waiting_source", reason=issue, next_check_at=ms+300000)
        if issue == "chat_window_gap" and ms >= row["repair_after"]:
            _record(q, day, ms, repair_after=ms+3600000)
            if repair_chat_window(paths, day):
                _record(q, day, ms, state="queued", reason="recheck_sources", next_check_at=0)
        return
    if (auth and auth != meeting) or (row["source_hash"] and (
            digest != row["source_hash"] or meeting != row["meeting_hash"])):
        _stale(reports, row, "new_source_snapshot")
        _record(q, day, ms, source_hash=None, meeting_hash=None, run_id=None,
                state="queued", reason="new_source_snapshot", next_check_at=0, completed_parts=0)
        return

    parts = len(_pack_source_chunks(chunk_evidence(source["evidence"],
                max_chars=opts.max_chunk_chars), opts.max_chunk_chars))
    _record(q, day, ms, active=int(active), source_hash=digest, meeting_hash=meeting,
            total_parts=parts+int(parts>0), state="running", reason=None, next_check_at=0)

    def verify():
        try:
            _, updated, checksum, problem = _snapshot(paths, meetings, day, opts)
            if (problem or updated != meeting or digest != checksum or
                    (not auth and meetings.stale_status(day)["status"] == "pending")):
                raise DispatchPending("recheck_sources", 5)
        except DispatchPending:
            raise
        except Exception:
            raise DispatchPending("recheck_sources", 60) from None

    def remember(ident):
        try:
            _record(q, day, ms, run_id=ident)
        except sqlite3.Error:
            raise DispatchPending("recheck_sources", 60) from None

    run_daily_insights(ArchiveDatabase(paths.database), MailDatabase(paths.mail_database),
        reports, paths, opts, client=client, source=source, meeting_database=meetings,
        resume_id=row["run_id"], on_run=remember, before_publish=verify, meeting_snapshot_hash=meeting)
    updated = q.execute("SELECT * FROM work WHERE day=?", (day,)).fetchone()
    formal = reports.strict_daily(day)
    if not formal or formal["id"] != updated["run_id"] or formal["id"] == row["baseline"]:
        raise DispatchPending("partial_review", 300)
    _finish(paths, q, reports, meetings, updated, formal, ms)


def _progress(q, day, paths):
    row = q.execute("SELECT run_id,total_parts FROM work WHERE day=?", (day,)).fetchone()
    if not row or not row["run_id"]:
        return
    with InsightsDatabase(paths.insights_database).connection() as db:
        run = db.execute("SELECT run_key FROM analysis_runs WHERE id=?", (row["run_id"],)).fetchone()
    if run is None:
        return
    logical = run["run_key"].split(":retry:", 1)[0]
    checkpoint = _load_map_checkpoint(paths.insights / ("pending-" + day + ".json"), logical)
    done = len(checkpoint["chunks"])
    q.execute("UPDATE work SET completed_parts=? WHERE day=?",
              (min(done, max(0, row["total_parts"]-1)), day))


def _wait(q, day, paths, ms, pending):
    reason = pending.reason
    if reason in ("dispatch_review", "identity_review", "partial_review", "backend_mismatch",
                  "untracked_job", "resume_ambiguous", "resume_not_found", "resume_not_recoverable"):
        state = "review"
    elif reason.startswith("dispatch_"):
        state = "pending"
    elif reason in ("recheck_sources", "newer_published", "yesterday_first"):
        state = "retry"
    else:
        state = "waiting_capacity"
    _record(q, day, ms, state=state, reason=reason, next_check_at=ms+pending.retry_after*1000)
    if day:
        _progress(q, day, paths)
    return dict(report_date=day, state=state, reason=reason, retry_after=pending.retry_after)


def _history(paths, q, meetings, client, now, ms):
    from .cli import _run_insights_backfill_step, build_parser, _apply_insights_provider_args

    if (4 <= now.hour < 8 or not paths.insights_backfill_state.is_file() or
            _meta(q, "history_state") == "review" or q.execute(
                "SELECT 1 FROM work WHERE state<>'published' AND state<>'pending_refresh' LIMIT 1"
            ).fetchone()):
        return dict(state="idle", retry_after=60)
    args = build_parser().parse_args(["insights-backfill-step", "--scheduled"])
    _apply_insights_provider_args(args, lane="backfill")
    result = _run_insights_backfill_step(args, paths, ArchiveDatabase(paths.database),
        MailDatabase(paths.mail_database), meeting_database=meetings, dispatch_client=client)
    state = result.get("outcome", "idle")
    if state == "error":
        day = str(result.get("next_date"))
        number = 1 + (int(_meta(q, "errors", "0")) if _meta(q, "error_day") == day else 0)
        _save(q, "error_day", day)
        _save(q, "errors", number)
        if number >= DEFAULT_INSIGHTS_BACKFILL_LOOP_MAX_CONSECUTIVE_ERRORS:
            state = "review"
    elif state in ("success", "reused", "audit_match", "covered_by_daily", "degraded"):
        _save(q, "errors", 0)
        _redact_finished(paths, InsightsDatabase(paths.insights_database))
    _save(q, "history_state", state)
    return dict(state=state, retry_after=300 if state in ("review", "deferred", "error") else 30)


def _tick(paths, q, api, now, real_clock):
    ms = int(now.timestamp()*1000)
    reports = InsightsDatabase(paths.insights_database)
    reports.initialize()
    meetings = MeetingRecordsDatabase(paths.meeting_records_database)
    meetings.initialize()
    _scan(q, now, ms, reports)
    client = DispatchClient(_outbox(paths), api)
    if ms - int(_meta(q, "cleanup", "0")) > 3600000:
        _redact_finished(paths, reports)
        _save(q, "cleanup", ms)
    previous = client.pending_run()
    previous_day = q.execute("SELECT day FROM work WHERE run_id=?", (previous,)).fetchone()
    day = previous_day[0] if previous_day else None
    try:
        # Even in maintenance, always recover the result of the old snapshot.
        client.reconcile()
        if previous and day:
            _record(q, day, ms, state="queued", reason="reconciled", next_check_at=0)
            _progress(q, day, paths)
        row = _select(q, now, ms)
        day = row["day"] if row else None
        lane = row["lane"] if row else "backfill"

        def check():
            current = datetime.now(TZ) if real_clock else now
            if _due(current) != _due(now) or (lane == "backfill" and 4 <= current.hour < 8):
                raise DispatchPending("yesterday_first", 5)
            _admission(paths, api, lane)

        client.before_submit = check
        client.lane = lane
        if not row:
            return _history(paths, q, meetings, client, now, ms)
        lock = acquire_insights_lock(paths)
        try:
            _run_day(paths, q, reports, meetings, row, client, now, ms)
        finally:
            lock.release()
        return dict(worker_status(paths, day), retry_after=5)
    except DispatchPending as pending:
        return _wait(q, day, paths, ms, pending)
    except InsightsError as exc:
        if day and str(exc) == "resume_identity_mismatch":
            _stale(reports, row, "analysis_inputs_changed")
            _record(q, day, ms, state="queued", reason="analysis_inputs_changed",
                    next_check_at=ms+5000, run_id=None, source_hash=None, completed_parts=0)
            return dict(state="queued", report_date=day, retry_after=5)
        return _wait(q, day, paths, ms, DispatchPending(
            str(exc) if str(exc) in ("resume_ambiguous","resume_not_found","resume_not_recoverable")
            else "partial_review", 300))
    except Exception as exc:
        # Includes interrupted file export after a committed success. The next
        # pass checks strict_daily and repairs only remaining publication steps.
        code = type(exc).__name__
        _record(q, day, ms, state="retry", reason=code, next_check_at=ms+60000)
        return dict(report_date=day, state="retry", reason=code, retry_after=60)


def tick(paths: ArchivePaths, *, now: datetime | None = None, api: Any = None):
    current = now.astimezone(TZ) if now is not None else datetime.now(TZ)
    paths.insights.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        lock = SyncFileLock(paths.insights / "worker.lock")
    except SyncBusyError:
        return dict(state="held", retry_after=15)
    try:
        with ExitStack() as stack, _open(paths) as q:
            return _tick(paths, q, api or _Connection(stack), current, now is None)
    finally:
        lock.release()


def command(paths, args):
    if args.safe_stop_check:
        if has_unsettled(_outbox(paths)):
            raise SystemExit(75)
        return
    if args.preflight:
        try:
            if not all(p.is_file() for p in (paths.database, paths.mail_database,
                       paths.meeting_records_database, paths.insights_database)):
                raise ValueError("archive_missing")
            with open_api() as api:
                _admission(paths, api, "daily", probe=True)
        except (APIError, DispatchPending, ValueError, OSError) as e:
            print(getattr(e, "code", getattr(e, "reason", type(e).__name__)), file=sys.stderr)
            raise SystemExit(75) from None
        print("214 dedicated identity verified")
        return
    if args.status:
        info = worker_status(paths, args.report_date)
        if _queue(paths).exists():
            with _open(paths, readonly=True) as q:
                info["dates"] = [dict(r) for r in q.execute("""SELECT day,lane,state,reason,
                    next_check_at,run_id,completed_parts,total_parts FROM work ORDER BY day DESC""")]
        print(json.dumps(info, ensure_ascii=False))
        return
    previous = None
    while True:
        try:
            outcome = tick(paths)
        except Exception as exc:
            outcome = dict(state="retry", reason=type(exc).__name__, retry_after=60)
        if outcome != previous:
            print(json.dumps(outcome, ensure_ascii=False), flush=True)
        if not args.loop:
            if outcome["state"] in ("review", "retry"):
                raise SystemExit(75)
            return
        previous = outcome
        now = datetime.now(TZ)
        next_due = now.replace(hour=4, minute=30, second=0, microsecond=0)
        delay = max(2, min(300, int(outcome.get("retry_after", 15))))
        if now < next_due and not has_unsettled(_outbox(paths)):
            delay = min(delay, max(1, (next_due-now).total_seconds()))
        time.sleep(delay)
