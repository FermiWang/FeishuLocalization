"""Asynchronous historical continuation using isolated native SQLite stores."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from feishu_archive.backfill import (
    BACKFILL_ANALYSIS_MODE, ensure_backfill_state, load_backfill_state,
    mark_backfill_projection_initialized,
)
from feishu_archive.cli import _run_insights_backfill_step, build_parser
from feishu_archive.config import (
    ArchivePaths, DEFAULT_INSIGHTS_BACKFILL_ACCEPT_DEGRADED_AFTER_PARTIALS,
    DEFAULT_QWEN214_MODEL,
)
from feishu_archive.dispatch_state import DispatchClient, DispatchPending
from feishu_archive.inference_api import PRINCIPAL
from feishu_archive.insights import (
    PROMPT_VERSION, InsightsRunOptions, insights_analysis_config, run_daily_insights,
)
from feishu_archive.insights_database import InsightsDatabase
from feishu_archive.insights_sources import calendar_day_window


DAY = "2025-05-20"
TZ = "Asia/Shanghai"


class Queue:
    """Completes one synthetic request at each subsequent scheduler tick."""

    def __init__(self):
        self.submissions = []

    def submit(self, key, envelope):
        self.submissions.append(envelope)
        return {"job_id": f"{len(self.submissions):032x}", "state": "queued", "created": True}

    def get(self, job_id):
        request = self.submissions[int(job_id, 16) - 1]["request"]
        raw = json.dumps(request, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return dict(job_id=job_id, principal=PRINCIPAL, model=DEFAULT_QWEN214_MODEL,
                    state="succeeded", current_attempt="a", backend="214", esg_eligible=False,
                    original_sha256=hashlib.sha256(raw.encode()).hexdigest())

    def result(self, job_id):
        entry = self.submissions[int(job_id, 16) - 1]
        data = json.loads(entry["request"]["messages"][1]["content"])
        if isinstance(data, dict):
            item = dict(summary="合成事实", evidence_ids=data["allowed_evidence_ids"], confidence=.9)
            answer = dict(facts=[item], decisions=[], task_observations=[], opportunity_signals=[])
        else:
            answer = dict(yesterday_summary=[data[0]], today_plan=[], commercial_opportunities=[])
        return dict(model=DEFAULT_QWEN214_MODEL, choices=[
            dict(finish_reason="stop", message=dict(content=json.dumps(answer)))
        ])


class AsyncHistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.paths = ArchivePaths(self.home)
        self.paths.ensure()
        self.db = InsightsDatabase(self.paths.insights_database)
        self.db.initialize()
        self.args = build_parser().parse_args(["insights-backfill-step", "--timezone", TZ])
        self.history = InsightsRunOptions(
            report_date=DAY, timezone=TZ, trigger=BACKFILL_ANALYSIS_MODE,
            analysis_mode=BACKFILL_ANALYSIS_MODE, include_carryover=False, activate=False,
        )
        self.bounds = {"earliest_date": DAY, "latest_date": DAY}
        self.queue = Queue()
        self.window = calendar_day_window(DAY, TZ)
        self.source = {
            "window": self.window,
            "coverage": {"counts": {"chat": 2}, "complete": True, "blocking_issues": []},
            "evidence": [
                {"source_kind": "chat", "source_id": str(n), "evidence_id": f"chat:{n}",
                 "thread_key": "synthetic", "title": "合成数据", "citation": f"chat:{n}",
                 "occurred_at": self.window["start_ms"] + n, "metadata": {}, "text": "X" * 14000}
                for n in (1, 2)
            ],
        }

    def seed(self, *, initialize=True, **changes):
        identities = dict(
            provider=self.history.provider, model=self.history.model,
            structured_output_version=self.history.structured_output_version,
            prompt_version=PROMPT_VERSION, analysis_config=insights_analysis_config(self.history),
        )
        state = ensure_backfill_state(
            self.paths.insights_backfill_state, oldest_date=DAY, newest_date=DAY, timezone=TZ,
            archive_bounds=self.bounds, **{**identities, **changes},
        )
        if initialize:
            state = mark_backfill_projection_initialized(self.paths.insights_backfill_state, state)
        return state

    def tick(self, *, client=None, meeting=None, yesterday=DAY):
        if client is None:
            client = DispatchClient(self.home / "outbox.sqlite3", self.queue, lane="backfill")
            client.reconcile()
        with (
            patch("feishu_archive.cli.archive_history_bounds", return_value=self.bounds),
            patch("feishu_archive.cli._yesterday", return_value=yesterday),
            patch("feishu_archive.cli.extract_daily_sources", return_value=self.source),
            patch("feishu_archive.cli._InsightsProviderSession", side_effect=AssertionError),
            patch.object(InsightsDatabase, "reset_machine_projections", side_effect=AssertionError),
        ):
            return _run_insights_backfill_step(
                self.args, self.paths, None, None, meeting_database=meeting, dispatch_client=client,
            )

    def test_reconcile_one_new_submission_per_step_then_resume_same_campaign(self):
        original = self.seed()
        for count in (1, 2, 3):
            with self.assertRaisesRegex(DispatchPending, "dispatch_queued"):
                self.tick()
            self.assertEqual(len(self.queue.submissions), count)
            self.assertEqual(load_backfill_state(self.paths.insights_backfill_state), original)
            with self.db.connection() as con:
                self.assertEqual([tuple(row) for row in con.execute(
                    "SELECT id, status FROM analysis_runs")], [(1, "running")])
        result = self.tick(yesterday="2025-05-21")
        self.assertEqual(result["outcome"], "success")
        self.assertEqual(result["next_date"], "2025-05-21")
        state = load_backfill_state(self.paths.insights_backfill_state)
        self.assertEqual(state["campaign_id"], original["campaign_id"])
        self.assertEqual(state["processed_days"], 1)
        self.assertEqual(state["last_run_id"], 1)
        self.assertIsNone(self.db.latest_report())
        self.assertIsNone(self.db.strict_daily(DAY))
        self.assertTrue((self.paths.insights_exports / "history" / (DAY + ".json")).is_file())
        self.assertFalse((self.paths.insights_exports / (DAY + ".json")).exists())

    def test_missing_campaign_reset_and_identity_mismatch_preserve_live_cursor(self):
        path = self.paths.insights_backfill_state
        self.assertEqual(self.tick()["outcome"], "review")
        self.assertFalse(path.exists())
        self.seed(initialize=False)
        prior = path.read_bytes()
        self.assertEqual(self.tick()["outcome"], "review")
        self.assertEqual(path.read_bytes(), prior)
        self.seed(prompt_version="different")
        prior = path.read_bytes()
        self.assertEqual(self.tick()["outcome"], "review")
        self.assertEqual(path.read_bytes(), prior)
        self.assertFalse(self.queue.submissions)

    def test_audit_change_cannot_reset_ledger_or_cursor(self):
        self.seed()
        self.source["evidence"] = []
        self.source["coverage"]["counts"] = {}
        self.assertEqual(self.tick()["outcome"], "success")
        path = self.paths.insights_backfill_state
        original = path.read_bytes()
        self.source["coverage"]["counts"] = {"chat": 1}
        self.assertEqual(self.tick()["outcome"], "review")
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(self.queue.submissions)

    def test_matching_daily_is_not_exported_and_snapshot_conflict_requires_review(self):
        self.seed()
        self.source["evidence"] = []
        self.source["coverage"]["counts"] = {}
        run_daily_insights(None, None, self.db, self.paths,
                           InsightsRunOptions(report_date=DAY, timezone=TZ),
                           client=object(), source=self.source)
        self.assertIsNotNone(self.db.strict_daily(DAY))
        self.source["coverage"]["counts"] = {"chat": 1}
        self.assertEqual(self.tick()["outcome"], "review")
        self.source["coverage"]["counts"] = {}
        with patch("feishu_archive.cli.export_report", side_effect=AssertionError):
            self.assertEqual(self.tick()["outcome"], "covered_by_daily")
        self.assertFalse(self.queue.submissions)

    def test_meeting_version_guard_rejects_change_during_analysis(self):
        self.seed()
        self.source["evidence"] = []
        self.source["coverage"]["counts"] = {}
        meeting = Mock()
        meeting.snapshot_hash.side_effect = ["v1", "v2"]
        meeting.stale_status.return_value = {"status": "current"}
        with self.assertRaisesRegex(DispatchPending, "history_source_changed"):
            self.tick(meeting=meeting)
        meeting.mark_refreshed.assert_not_called()
        self.assertEqual(load_backfill_state(self.paths.insights_backfill_state)["next_date"], DAY)
        self.assertIsNone(self.db.latest_report(DAY))

    def test_partial_map_does_not_advance_or_export(self):
        self.seed()
        client = Mock(lane="backfill")
        client.chat_json.return_value = {}
        result = self.tick(client=client)
        self.assertEqual(result["outcome"], "error")
        self.assertEqual(result["next_date"], DAY)
        self.assertIsNone(self.db.latest_report(DAY))
        self.assertFalse(list(self.paths.insights_exports.rglob("*.json")))

    def test_reduce_degradation_only_advances_history_after_existing_threshold(self):
        self.seed()
        client = Mock(lane="backfill")

        def map_only(messages, **kwargs):
            payload = json.loads(messages[1]["content"])
            if isinstance(payload, list):
                return {}  # force both reduce attempts to fail
            item = {"summary": "合成观察", "evidence_ids": payload["allowed_evidence_ids"]}
            return {"facts": [item], "decisions": [], "task_observations": [],
                    "opportunity_signals": []}

        client.chat_json.side_effect = map_only
        for _ in range(DEFAULT_INSIGHTS_BACKFILL_ACCEPT_DEGRADED_AFTER_PARTIALS - 1):
            result = self.tick(client=client)
            self.assertEqual(result["outcome"], "error")
            self.assertEqual(result["next_date"], DAY)
        self.assertEqual(self.tick(client=client)["outcome"], "degraded")
        state = load_backfill_state(self.paths.insights_backfill_state)
        self.assertEqual(state["degraded_days"], [DAY])
        self.assertIsNone(self.db.strict_daily(DAY))
        self.assertIsNone(self.db.latest_report(DAY))
        self.assertFalse((self.paths.insights_exports / (DAY + ".json")).exists())

    def test_backfill_yields_to_higher_priority_before_submit(self):
        state = self.seed()
        pause = DispatchPending("daily_due", 25)
        client = DispatchClient(self.home / "outbox.sqlite3", self.queue, lane="backfill",
                                before_submit=Mock(side_effect=pause))
        with self.assertRaises(DispatchPending) as wait:
            self.tick(client=client)
        self.assertIs(wait.exception, pause)
        self.assertEqual(load_backfill_state(self.paths.insights_backfill_state), state)
        self.assertIsNone(client.pending_run())
        self.assertFalse(self.queue.submissions)


if __name__ == "__main__":
    unittest.main()
