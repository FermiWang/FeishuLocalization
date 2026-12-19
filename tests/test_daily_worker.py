"""Calendar, admission and manual approval tests without sockets or real archives."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from feishu_archive import daily_worker as w
from feishu_archive.config import ArchivePaths
from feishu_archive.dispatch_state import DispatchPending
from feishu_archive.insights_database import InsightsDatabase
from feishu_archive.meeting_records_database import MeetingRecordsDatabase
from feishu_archive.insights_sources import calendar_day_window


class WorkerPolicyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.paths = ArchivePaths(Path(folder.name))
        self.paths.ensure()
        self.db = InsightsDatabase(self.paths.insights_database)
        self.db.initialize()
        self.meetings = MeetingRecordsDatabase(self.paths.meeting_records_database)
        self.meetings.initialize()
        self.now = datetime(2026, 12, 19, 4, 30, tzinfo=w.TZ)
        self.api = Mock()
        self.backend = dict(id="214", observed_at=time.time(), effective_cap=16,
            healthy=True, guard_ok=True, usage={"total": 15}, model=w.DEFAULT_QWEN214_MODEL)
        self.status = {"jobs": [], "maintenance_paused": False, "backends": [self.backend]}
        self.api.status.return_value = self.status

    def test_ready_at_0430_and_cross_day_pilot_then_oldest(self):
        self.assertEqual(w._due(self.now-timedelta(seconds=1)), "2026-12-17")
        with w._open(self.paths) as q:
            def scan(now):
                ms = int(now.timestamp()*1000)
                w._scan(q, now, ms, self.db)
                return w._select(q, now, ms)
            self.assertEqual(scan(self.now)["day"], w.PILOT)
            q.execute("UPDATE work SET state='published' WHERE day='2026-12-12'")
            q.execute("UPDATE work SET state='waiting_source',next_check_at=9999999999999 WHERE day=?", (w.PILOT,))
            self.assertIsNone(scan(self.now))
            after = self.now+timedelta(days=12)
            self.assertEqual(scan(after)["day"], "2026-12-30")
            self.assertEqual(q.execute("SELECT count(*) FROM work").fetchone()[0], 19)
            q.execute("UPDATE work SET state='published' WHERE day>?", (w.PILOT,))
            q.execute("UPDATE work SET next_check_at=0 WHERE day=?", (w.PILOT,))
            self.assertEqual(scan(after)["day"], w.PILOT)
            q.execute("UPDATE work SET state='published' WHERE day=?", (w.PILOT,))
            self.assertEqual(scan(after)["day"], "2026-12-13")

    def test_maintenance_low_capacity_stale_and_untracked(self):
        admit = lambda lane: w._admission(self.paths, self.api, lane)
        admit("daily")
        with self.assertRaises(DispatchPending):
            admit("backfill")
        for changes in (dict(effective_cap=0), dict(observed_at=time.time()-60),
                        dict(healthy=False), dict(guard_ok=False), dict(recovering=True),
                        dict(model="different")):
            with patch.dict(self.backend, changes), self.assertRaises(DispatchPending):
                admit("daily")
        with patch.dict(self.backend, effective_cap=8, usage={"total": 7}):
            admit("daily")
            with self.assertRaises(DispatchPending):
                admit("catchup")
            with patch.dict(self.backend, recovering=False):
                admit("catchup")
        self.status["maintenance_paused"] = True
        with self.assertRaises(DispatchPending):
            admit("daily")
        self.status["maintenance_paused"] = False
        self.status["jobs"].append(dict(principal=w.PRINCIPAL, state="running"))
        with self.assertRaises(DispatchPending):
            admit("daily")

    def test_preflight_needs_dedicated_evidence(self):
        with self.assertRaisesRegex(DispatchPending, "dedicated_smoke_required"):
            w._admission(self.paths, self.api, "daily", probe=True)
        self.status["jobs"] = [dict(principal=w.PRINCIPAL, state="succeeded",
            model=w.DEFAULT_QWEN214_MODEL, backend="214", esg_eligible=False)]
        w._admission(self.paths, self.api, "daily", probe=True)
        self.api.submit.assert_not_called()

    def test_meeting_refresh_authority_is_for_one_revision_only(self):
        day = "2020-04-10"
        def change(n):
            self.meetings.apply_events([dict(seq=n, meeting_id=1, meeting_date=day,
                revision=n, event_type="upsert", content_hash=str(n))], report_dates={day})
            return self.meetings.snapshot_hash(day)
        expected = change(1)
        controller = w.QueueRefreshController(self.paths)
        self.assertFalse(w.enqueue(self.paths, day))
        self.assertFalse(controller.start_for_snapshot(day, "yesterday"))
        self.assertTrue(controller.start_for_snapshot(day, expected))
        self.assertFalse(controller.start_for_snapshot(day, expected))
        new = change(2)
        with w._open(self.paths) as q:
            row = q.execute("SELECT * FROM work WHERE day=?", (day,)).fetchone()
            w._run_day(self.paths, q, self.db, self.meetings, row, None, self.now, 0)
        self.assertEqual(w.worker_status(self.paths, day)["state"], "pending_refresh")
        self.assertTrue(controller.start_for_snapshot(day, new))
        self.api.submit.assert_not_called()

    def test_no_submission_when_sources_are_incomplete_and_repair_is_throttled(self):
        sample = dict(window=calendar_day_window(w.PILOT, str(w.TZ)),
                      coverage={"complete": True, "counts": {}}, evidence=[])
        with patch.object(w, "extract_daily_sources", return_value=sample), \
             patch.object(w, "coverage_issue", return_value="chat_window_gap"), \
             patch.object(w, "repair_chat_window", return_value=False) as repair:
            for i in (0, 6):
                state = w.tick(self.paths, api=self.api, now=self.now+timedelta(minutes=i))
                self.assertEqual(state["state"], "waiting_source", state)
            repair.assert_called_once_with(self.paths, w.PILOT)
        self.assertIsNone(self.db.strict_daily(w.PILOT))
        self.api.submit.assert_not_called()

    def test_partial_trial_can_be_retried_only_on_explicit_request(self):
        day = "2020-04-10"
        run = self.db.start_run(run_key="trial", report_date=day)
        self.db.finish_run(run["id"], status="partial", activate=False)
        with w._open(self.paths) as q:
            q.execute("""INSERT INTO work(day,lane,state,run_id,created_at,updated_at)
                      VALUES(?,'daily','review',?,0,0)""", (day,run["id"]))
        self.assertFalse(w.enqueue(self.paths, day, manual=False))
        self.assertTrue(w.enqueue(self.paths, day))
        self.assertEqual(w.worker_status(self.paths, day)["state"], "queued")
        self.assertIsNone(w.worker_status(self.paths, day)["run_id"])

    def test_repeated_history_failure_pauses_only_history(self):
        self.paths.insights_backfill_state.write_text("{}")
        with w._open(self.paths) as q, patch("feishu_archive.cli._run_insights_backfill_step",
                return_value={"outcome": "error", "next_date": "2025-05-20"}) as step:
            for _ in range(w.DEFAULT_INSIGHTS_BACKFILL_LOOP_MAX_CONSECUTIVE_ERRORS+2):
                w._history(self.paths,q,self.meetings,None,self.now.replace(hour=10),1)
            self.assertEqual(step.call_count, w.DEFAULT_INSIGHTS_BACKFILL_LOOP_MAX_CONSECUTIVE_ERRORS)
            self.assertEqual(w._meta(q,"history_state"),"review")

    def test_single_owner_no_dispatch_on_contention(self):
        lock = w.SyncFileLock(self.paths.insights/"worker.lock")
        try:
            self.assertEqual(w.tick(self.paths, api=self.api)["state"], "held")
            self.assertFalse(w._outbox(self.paths).exists())
        finally:
            lock.release()


if __name__ == "__main__":
    unittest.main()
