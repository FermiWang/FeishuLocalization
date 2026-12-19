"""Run each scheduled tick in a new interpreter against temporary native databases."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from feishu_archive import daily_worker
from feishu_archive.config import ArchivePaths, DEFAULT_QWEN214_MODEL
from feishu_archive.database import ArchiveDatabase
from feishu_archive.inference_api import PRINCIPAL
from feishu_archive.insights_database import InsightsDatabase
from feishu_archive.insights_sources import calendar_day_window
from feishu_archive.mail_database import MailDatabase
from feishu_archive.meeting_records_database import MeetingRecordsDatabase


PILOT = "2026-12-18"
CATCHUP = "2026-12-13"
TZ = "Asia/Shanghai"


def _source(archive_db, mail_db, day, timezone, meeting_database=None, **kwargs):
    window = calendar_day_window(day, timezone)
    return {
        "window": window,
        "coverage": {"counts": {"chat": 1}, "complete": True, "blocking_issues": []},
        "evidence": [{
            "source_kind": "chat", "source_id": day, "evidence_id": f"chat:{day}",
            "thread_key": "synthetic", "citation": f"chat:{day}", "title": "合成数据",
            "occurred_at": window["start_ms"] + 1, "metadata": {}, "text": f"合成记录 {day}",
        }],
    }


def _one_tick():
    # Only the synthetic remote queue crosses the process boundary. All worker
    # state, including the run ID and receipts, must come from its own files.
    from test_async_history import Queue

    spec = json.load(sys.stdin)
    paths = ArchivePaths(Path(spec["root"]))
    now = datetime.fromisoformat(spec["now"]).astimezone(ZoneInfo(TZ))
    remote = spec["remote"]

    class BusyQueue(Queue):
        def status(self):
            remote["checks"] += 1
            smoke = dict(principal=PRINCIPAL, state="succeeded", backend="214",
                         esg_eligible=False, model=DEFAULT_QWEN214_MODEL)
            backend = dict(id="214", model=DEFAULT_QWEN214_MODEL, healthy=True, guard_ok=True,
                           observed_at=time.time(), effective_cap=16, recovering=False,
                           usage=dict(total=14, shared=12, esg_reserved=2, reserved_loan=0))
            return dict(maintenance_paused=False, jobs=[smoke], backends=[backend])

        def submit(self, key, envelope):
            remote["keys"].append(key)
            return super().submit(key, envelope)

        def get(self, job_id):
            job = super().get(job_id)
            polls = remote["polls"]
            polls[job_id] = polls.get(job_id, 0) + 1
            if polls[job_id] == 1:
                job.update(state="queued", current_attempt=None, backend=None)
            return job

    api = BusyQueue()
    api.submissions = remote["submissions"]
    export = daily_worker.export_report

    def write_report(paths, report):
        if spec["fail_export"] and report["report_date"] == PILOT:
            remote["export_failures"] += 1
            raise OSError("simulated export failure after commit")
        return export(paths, report)

    with (
        patch("time.time", return_value=now.timestamp()),
        patch.object(daily_worker, "open_api", side_effect=AssertionError),
        patch.object(daily_worker, "extract_daily_sources", side_effect=_source),
        patch.object(daily_worker, "coverage_issue", return_value=None),
        patch.object(daily_worker, "export_report", side_effect=write_report),
    ):
        result = daily_worker.tick(paths, now=now, api=api)
    print(json.dumps({"result": result, "remote": remote}))


class WorkerIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.paths = ArchivePaths(Path(tmp.name))
        self.paths.ensure()
        self.db = InsightsDatabase(self.paths.insights_database)
        self.db.initialize()
        ArchiveDatabase(self.paths.database).initialize()
        MailDatabase(self.paths.mail_database).initialize()
        MeetingRecordsDatabase(self.paths.meeting_records_database).initialize()
        self.now = datetime(2026, 12, 19, 20, 0, tzinfo=ZoneInfo(TZ))
        self.remote = dict(submissions=[], keys=[], polls={}, checks=0, export_failures=0)
        day = "2026-12-12"
        run = self.db.start_run(run_key="seed", trigger="scheduled", report_date=day,
                                timezone=TZ, config={"analysis_mode": "daily_current"})
        report = dict(report_date=day, published=True, analysis_mode="daily_current",
                      model_status="success", coverage={"complete": True}, failed_chunks=[])
        self.db.finish_run(run["id"], status="success", report=report,
                           coverage=report["coverage"], activate=True)

    def tick(self, *, fail_export=False):
        before = len(self.remote["submissions"])
        spec = dict(root=str(self.paths.root), now=self.now.isoformat(),
                    remote=self.remote, fail_export=fail_export)
        tests = Path(__file__).resolve().parent
        completed = subprocess.run(
            [sys.executable, "-B", "-c", "from test_worker_integration import _one_tick; _one_tick()"],
            cwd=tests, env={**os.environ, "PYTHONPATH": str(tests.parent / "src")},
            input=json.dumps(spec), text=True, capture_output=True, timeout=20,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        data = json.loads(completed.stdout)
        self.assertIsInstance(data["result"], dict)
        self.remote = data["remote"]
        self.now += timedelta(seconds=60)
        self.assertLessEqual(len(self.remote["submissions"]) - before, 1)
        self.assertEqual(len(self.remote["keys"]), len(set(self.remote["keys"])))
        return data["result"]

    def status(self, day):
        return daily_worker.worker_status(self.paths, day)

    def rows(self, name, query):
        path = self.paths.insights / name
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as con:
            return con.execute(query).fetchall()

    def assertPublished(self, day, run_id):
        status = self.status(day)
        self.assertEqual(status["state"], "published", status)
        self.assertEqual((status["completed_parts"], status["total_parts"]), (2, 2))
        self.assertEqual(status["run_id"], run_id)
        formal = self.db.strict_daily(day)
        self.assertEqual(formal["id"], run_id)
        self.assertEqual(formal["report"]["model_status"], "success")
        with self.db.connection() as con:
            rows = con.execute("SELECT id, status FROM analysis_runs WHERE report_date=?", (day,))
            self.assertEqual(list(map(tuple, rows)), [(run_id, "success")])
        exports = self.paths.insights_exports
        self.assertEqual(json.loads((exports / f"{day}.json").read_text()), formal["report"])
        self.assertIn(day, (exports / f"{day}.md").read_text())

    def test_busy_backend_pilot_then_oldest_gap_across_restarts(self):
        self.tick()
        pilot = self.status(PILOT)
        self.assertEqual(pilot["reason"], "dispatch_queued", pilot)
        self.assertEqual((pilot["completed_parts"], pilot["total_parts"]), (0, 2))
        self.assertGreater(self.remote["checks"], 0)
        self.assertEqual(self.status(CATCHUP)["state"], "queued")
        self.assertEqual(self.rows("daily-worker.sqlite3",
                                   "SELECT day,lane FROM work WHERE run_id IS NOT NULL ORDER BY day"),
                         [("2026-12-12", "catchup"), (PILOT, "daily")])
        self.tick()  # Still queued, no replacement job or premature publication.
        self.assertEqual(len(self.remote["submissions"]), 1)
        self.assertIsNone(self.db.strict_daily(PILOT))
        self.tick()
        self.assertEqual(self.status(PILOT)["completed_parts"], 1)
        self.tick()
        self.assertIsNone(self.db.strict_daily(PILOT))
        self.tick()
        self.assertPublished(PILOT, pilot["run_id"])
        self.assertEqual(self.status(CATCHUP)["state"], "queued")
        self.tick()
        older = self.status(CATCHUP)
        self.assertEqual(older["reason"], "dispatch_queued", older)
        for _ in range(4):
            self.tick()
        self.assertPublished(CATCHUP, older["run_id"])
        self.assertEqual(self.db.latest_report()["id"], pilot["run_id"])
        self.assertEqual(self.status(CATCHUP)["latest_published_date"], PILOT)
        self.assertEqual(len(self.remote["submissions"]), 4)
        self.assertEqual(sorted(self.remote["polls"].values()), [2, 2, 2, 2])
        self.assertEqual(self.rows("dispatch.sqlite3",
                                   "SELECT run_id,lane,stage,phase FROM dispatch_requests ORDER BY rowid"),
                         [(run_id, lane, stage, "done")
                          for run_id, lane in [(pilot["run_id"], "daily"), (older["run_id"], "catchup")]
                          for stage in ("daily_map", "daily_reduce")])

    def test_failed_export_resumes_committed_run_without_resubmission(self):
        for _ in range(5):
            self.tick(fail_export=True)
        self.assertEqual(self.remote["export_failures"], 1)
        self.assertEqual(self.status(PILOT)["state"], "retry")
        self.assertFalse((self.paths.insights_exports / f"{PILOT}.json").exists())
        run_id = self.db.strict_daily(PILOT)["id"]
        query = "SELECT run_id,promoted,exported FROM work WHERE lane='daily'"
        self.assertEqual(self.rows("daily-worker.sqlite3", query), [(run_id, 1, 0)])
        self.assertEqual(len(self.remote["submissions"]), 2)
        before = self.remote
        self.tick()
        self.assertPublished(PILOT, run_id)
        self.assertEqual(self.rows("daily-worker.sqlite3", query), [(run_id, 1, 1)])
        self.assertEqual(self.remote, before)
        self.assertEqual(self.db.latest_report()["id"], run_id)
