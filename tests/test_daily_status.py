"""Exercise the reader without binding a socket or using a real archive."""

from __future__ import annotations

import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from email.message import Message
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from feishu_archive.config import ArchivePaths
from feishu_archive.insights_database import InsightsDatabase
from feishu_archive.meeting_records_database import MeetingRecordsDatabase
from feishu_archive.web import ArchiveRequestHandler

DAY = "2026-12-18"


class DailyStatusTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.paths = ArchivePaths(Path(root.name))
        self.paths.ensure()
        self.db = InsightsDatabase(self.paths.insights_database)
        self.db.initialize()
        self.meetings = MeetingRecordsDatabase(self.paths.meeting_records_database)
        self.meetings.initialize()
        self.refresh = mock.Mock(spec=["start", "status"])
        self.refresh.status.return_value = {"status": "idle"}
        self.worker = mock.Mock(return_value={
            "report_date": DAY, "enabled": True, "state": "waiting_capacity",
            "completed_parts": 2, "total_parts": 13, "reason": "等待共享名额",
            "next_check_at": 1797630000000, "latest_published_date": "2026-12-12",
            "envelope": "not-for-reader",
        })
        module = SimpleNamespace(worker_status=self.worker)
        patcher = mock.patch.dict(sys.modules, {"feishu_archive.daily_worker": module})
        patcher.start()
        self.addCleanup(patcher.stop)

    def request(self, endpoint, *, unlocked=True, post=None):
        req = object.__new__(ArchiveRequestHandler)
        req.server = SimpleNamespace(
            server_address=("127.0.0.1", 8765), paths=self.paths, insights_database=self.db,
            mail_session_manager=SimpleNamespace(allows_request=lambda _: unlocked),
            insights_schedule={}, meeting_records_database=self.meetings,
            insights_refresh_controller=self.refresh,
        )
        req.headers = Message()
        req.headers["Host"] = "127.0.0.1:8765"
        req.path = "/api/insights/" + endpoint
        req._json = mock.Mock()
        if post is not None:
            body = json.dumps(post).encode()
            req.rfile = io.BytesIO(body)
            req.headers["Content-Length"] = str(len(body))
            req.headers["X-Feishu-Archive-Action"] = "insights-refresh"
            req.headers["Origin"] = "http://127.0.0.1:8765"
            req.do_POST()
        else:
            req.do_GET()
        req._json.assert_called_once()
        args, kwargs = req._json.call_args
        return int(kwargs.get("status", 200)), args[0]

    def revise(self, seq, reported=True):
        self.meetings.apply_events([{
            "seq": seq, "meeting_id": 1, "meeting_date": DAY, "revision": seq,
            "event_type": "upsert", "content_hash": f"revision-{seq}",
        }], report_dates={DAY} if reported else set())
        return self.meetings.snapshot_hash(DAY)

    def finish(self, mode, *, failed=False):
        run = self.db.start_run(
            report_date=DAY, run_key=f"{mode}-{failed}", trigger=mode,
            config={"analysis_mode": mode},
        )
        self.db.finish_run(
            run["id"], status="success", activate=False, coverage={"complete": True},
            report={
                "analysis_mode": mode, "report_date": DAY, "published": True,
                "model_status": "success", "failed_chunks": ["1"] if failed else [],
                "coverage": {"complete": True},
            },
        )
        return run["id"]

    def test_missing_daily_does_not_hide_progress(self):
        self.assertEqual(self.request("daily?date=" + DAY)[0], 404)
        code, data = self.request("status?date=" + DAY)
        self.assertEqual(code, 200)
        self.worker.assert_called_once_with(self.paths, DAY)
        queue = data["daily_queue"]
        self.assertEqual(queue["state"], "waiting_capacity")
        self.assertEqual(queue["completed_parts"], 2)
        self.assertNotIn("not-for-reader", json.dumps(data))
        self.assertEqual(queue["latest_published_date"], "2026-12-12")

    def test_invalid_date_and_unauthorized_requests_do_not_read_queue(self):
        self.assertEqual(self.request("status?date=" + DAY, unlocked=False)[0], 401)
        self.assertEqual(self.request("status?date=2026-02-30")[0], 400)
        self.assertEqual(self.request("status?date=2026-01-01&date=" + DAY)[0], 400)
        self.worker.assert_not_called()

    def test_queue_failure_does_not_hide_published_data(self):
        self.finish("daily_current")
        self.worker.side_effect = sqlite3.OperationalError("private-detail")
        code, data = self.request("status?date=" + DAY)
        self.assertEqual(code, 200)
        self.assertNotIn("private-detail", json.dumps(data))
        self.assertEqual(data["daily_queue"]["state"], "unavailable")
        self.assertTrue(self.request("daily?date=" + DAY)[1]["is_formal_daily"])

    def test_history_is_visible_but_cannot_count_as_a_formal_daily(self):
        self.finish("historical_backfill")
        code, data = self.request("daily?date=" + DAY)
        self.assertEqual(code, 200)
        self.assertFalse(data["is_formal_daily"])
        self.assertEqual(data["analysis_mode"], "historical_backfill")
        official_id = self.finish("daily_current")
        self.finish("daily_current", failed=True)
        _, data = self.request("daily?date=" + DAY)
        self.assertTrue(data["is_formal_daily"])
        self.assertEqual(data["item"]["id"], official_id)

    def test_new_revision_requires_new_confirmation(self):
        old = self.revise(1)
        new = self.revise(2)
        stale = self.meetings.stale_status(DAY)
        code, _ = self.request("refresh", post={"report_date": DAY, "expected_snapshot_hash": old})
        self.assertEqual(code, 409)
        self.refresh.start.assert_not_called()
        self.assertFalse(self.meetings.mark_refreshed(DAY, 10, old))
        self.assertEqual(self.meetings.stale_status(DAY), stale)
        self.assertTrue(self.meetings.mark_refreshed(DAY, 11, new))
        self.assertFalse(self.meetings.mark_refreshed(DAY, 10, old))
        self.assertEqual(self.meetings.stale_status(DAY)["insights_run_id"], 11)
        self.assertEqual(self.meetings.stale_status(DAY)["status"], "current")

    def test_sync_during_first_publish_does_not_lose_pending_revision(self):
        original = self.meetings.snapshot_hash(DAY)
        current = self.revise(1, reported=False)
        self.assertFalse(self.meetings.mark_refreshed(DAY, 2, original))
        self.assertEqual(self.meetings.stale_status(DAY)["status"], "pending")
        self.assertTrue(self.meetings.mark_refreshed(DAY, 3, current))
        self.assertTrue(self.meetings.mark_refreshed(DAY, 3, current))
        self.revise(2, reported=False)
        self.assertEqual(self.meetings.stale_status(DAY)["status"], "pending")
        self.assertFalse(self.meetings.mark_refreshed(DAY, 3))
        with self.meetings.connection() as con:
            rows = con.execute("SELECT insights_run_id,meeting_snapshot_hash FROM report_snapshots")
            self.assertEqual([tuple(row) for row in rows], [(3, current)])

    def test_only_confirmed_revision_is_queued(self):
        current = self.revise(1)
        calls = []

        class QueueController:
            def start_for_snapshot(self, report_date, expected):
                calls.append((report_date, expected))
                return True

        self.refresh = QueueController()
        body = {"report_date": DAY, "expected_snapshot_hash": current}
        self.assertEqual(self.request("refresh", post=body, unlocked=False)[0], 401)
        self.assertEqual(self.request("refresh", post=body)[0], 202)
        self.assertEqual(calls, [(DAY, current)])
        self.assertEqual(self.meetings.stale_status(DAY)["status"], "pending")

    @unittest.skipUnless(shutil.which("node"), "Node.js is needed to run the reader script")
    def test_reader_shows_progress_for_404_and_clears_it_on_lock(self):
        app = files("feishu_archive").joinpath("static/app.js").read_text(encoding="utf-8")
        script = r"""
const assert = require("node:assert/strict");
const nodes = {};
function node() {
  return {value:"", textContent:"", hidden:true, replaceChildren(){}, append(){}, addEventListener(){}};
}
global.document = {getElementById: id => nodes[id] ??= node(), createElement: node};
global.window = {addEventListener(){}};
let locked = false;
global.fetch = async path => {
  const status = locked ? 401 : path.startsWith("/api/insights/status?") ? 200 : 404;
  return {ok:status===200, status, text: async () => JSON.stringify({
    daily_queue:{report_date:"2026-12-18", state:"waiting_capacity", completed_parts:2,
      total_parts:13, latest_published_date:"2026-12-12", reason:"等待共享名额", next_check_at:1797630000000}
  })};
};
""" + app.split("initialize().catch(")[0] + r"""
(async () => {
  $("insights-date").value = "2026-12-18";
  await loadInsights(false);
  const text = $("insights-coverage").textContent;
  for (const part of ["2/13", "2026-12-12", "等待共享名额", "下次检查"]) assert.ok(text.includes(part));
  locked = true;
  await loadInsights(false);
  assert.match($("insights-meta").textContent, /尚未解锁/);
  assert.doesNotMatch($("insights-coverage").textContent, /2\/13|共享名额/);
})().catch(error => {console.error(error); process.exitCode=1;});
"""
        subprocess.run(["node", "-"], input=script, text=True, check=True, timeout=8)
