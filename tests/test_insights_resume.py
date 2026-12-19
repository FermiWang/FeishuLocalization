"""Dispatch waits must leave both a concrete attempt and usable checkpoints."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from feishu_archive.config import ArchivePaths
from feishu_archive.dispatch_state import DispatchClient, DispatchPending
from feishu_archive.insights import InsightsError, InsightsRunOptions, run_daily_insights
from feishu_archive.insights_database import InsightsDatabase
from feishu_archive.insights_sources import calendar_day_window


class Client:
    def __init__(self, pause_at=None, failure=None):
        self.pause_at = pause_at
        self.failure = failure
        self.calls = []
        self.bound = []
        self.call_keys = []

    def bind_run(self, run_id):
        self.bound.append(run_id)

    def bind_call(self, key):
        self.call_keys.append(key)

    def chat_json(self, messages, *, max_tokens, temperature):
        obj = json.loads(messages[1]["content"])
        if isinstance(obj, dict):
            eid = obj["allowed_evidence_ids"][0]
            stage = eid
        else:
            eid = obj[0]["evidence_ids"][0]
            stage = "reduce"
        self.calls.append((stage, max_tokens))
        if stage == self.pause_at:
            # The word JSON must not cause a semantic retry with more tokens.
            raise self.failure or DispatchPending("JSON_result_pending")
        fact = {"summary": "合成观察", "evidence_ids": [eid], "confidence": 0.9}
        if stage == "reduce":
            return {"yesterday_summary": [fact], "today_plan": [], "commercial_opportunities": []}
        return {"facts": [fact], "decisions": [], "task_observations": [], "opportunity_signals": []}


class ResumeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.paths = ArchivePaths(Path(temp.name))
        self.db = InsightsDatabase(self.paths.insights_database)
        self.db.initialize()
        self.path = Path(temp.name) / "checkpoint" / "report.json"
        self.opts = InsightsRunOptions(
            report_date="2026-12-18", include_carryover=False,
            max_chunk_chars=1000, map_checkpoint_path=self.path,
        )
        window = calendar_day_window(self.opts.report_date, self.opts.timezone)
        self.source = {
            "window": window,
            "coverage": {"complete": True, "counts": {"chat": 3}, "blocking_issues": []},
            "evidence": [
                {
                    "source_kind": "chat", "source_id": str(i), "evidence_id": f"chat:{i}",
                    "thread_key": f"test:{i}", "citation": f"chat:{i}",
                    "occurred_at": window["start_ms"] + i, "text": "X" * 600,
                    "title": "合成测试", "metadata": {},
                }
                for i in range(1, 4)
            ],
        }
        self.ids = []

    def invoke(self, client, **kwargs):
        kwargs.setdefault("on_run", self.ids.append)
        return run_daily_insights(
            None, None, self.db, self.paths, self.opts,
            client=client, source=self.source, **kwargs,
        )

    def runs(self):
        with self.db.connection() as con:
            return [tuple(row) for row in con.execute(
                "SELECT id,status FROM analysis_runs ORDER BY id"
            )]

    def test_pending_map_retry_recovers_concrete_row_and_skips_completed_maps(self):
        self.assertFalse(self.invoke(None)["published"])
        client = Client("chat:2")
        with self.assertRaises(DispatchPending):
            self.invoke(client)
        self.assertEqual(client.calls, [("chat:1", 4096), ("chat:2", 4096)])
        self.assertEqual(client.bound, [2])
        self.assertEqual(client.call_keys, ["map:analysis-001", "map:analysis-002"])
        self.assertEqual(self.runs(), [(1, "partial"), (2, "running")])
        self.assertEqual(len(json.loads(self.path.read_text())["chunks"]), 1)
        self.db = InsightsDatabase(self.paths.insights_database)
        resumed = Client()
        self.assertTrue(self.invoke(resumed, resume_id=2)["published"])
        self.assertEqual(resumed.calls, [("chat:2", 4096), ("chat:3", 4096), ("reduce", 4096)])
        self.assertEqual(
            resumed.call_keys, ["map:analysis-002", "map:analysis-003", "reduce:0:0"]
        )
        self.assertEqual(self.runs(), [(1, "partial"), (2, "success")])
        self.assertFalse(self.path.exists())
        for resume_id in (None, 2):
            cached = Client()
            guard = Mock()
            self.assertTrue(self.invoke(cached, resume_id=resume_id, before_publish=guard)["published"])
            guard.assert_called_once_with()
            self.assertEqual(cached.calls, [])
            self.assertEqual(cached.bound, [2])
        self.assertEqual(self.ids, [1, 2, 2, 2, 2])

    def test_orphan_retry_recovers_when_callback_did_not_commit(self):
        self.invoke(None)

        def interrupted(_):
            raise RuntimeError("lost callback")

        with self.assertRaisesRegex(RuntimeError, "lost callback"):
            self.invoke(Client(), on_run=interrupted)
        self.assertEqual(self.runs(), [(1, "partial"), (2, "running")])
        self.assertTrue(self.invoke(Client())["published"])
        self.assertEqual(self.ids, [1, 2])
        self.assertEqual(self.runs(), [(1, "partial"), (2, "success")])

    def test_pending_reduce_does_not_correct_or_increase_token_budget(self):
        client = Client("reduce")
        with self.assertRaises(DispatchPending):
            self.invoke(client)
        self.assertEqual(len(client.calls), 4)
        self.assertEqual(client.calls[-1], ("reduce", 4096))
        self.assertEqual(self.runs(), [(1, "running")])
        resumed = Client()
        self.assertTrue(self.invoke(resumed, resume_id=1)["published"])
        self.assertEqual(resumed.calls, [("reduce", 4096)])

    def test_retry_without_callback_and_explicit_id_handles_clock_collisions(self):
        self.invoke(None, now_ms=100)
        self.invoke(None, now_ms=100)
        self.assertFalse(self.invoke(None, now_ms=100)["published"])
        self.assertEqual(self.runs(), [(1, "partial"), (2, "partial"), (3, "partial")])
        self.assertTrue(self.invoke(Client(), now_ms=100)["published"])
        self.assertEqual(self.db.latest_report()["id"], 4)

    def test_bind_call_may_yield_before_any_model_request(self):
        client = Client()
        client.bind_call = Mock(side_effect=DispatchPending("yield"))
        with self.assertRaises(DispatchPending):
            self.invoke(client)
        self.assertEqual(client.calls, [])
        self.assertEqual(self.runs(), [(1, "running")])
        self.assertTrue(self.invoke(Client(), resume_id=1)["published"])

    def test_precommit_wait_after_reduce_reuses_validated_result(self):
        def wait():
            self.assertIsNone(getattr(self.db._local, "transaction_connection", None))
            raise DispatchPending("source_check")

        with self.assertRaises(DispatchPending):
            self.invoke(Client(), before_publish=wait)
        self.assertEqual(self.runs(), [(1, "running")])
        self.assertIsNone(self.db.latest_report())
        self.assertIn("reduce", json.loads(self.path.read_text()))
        client = Client()
        report = self.invoke(client, resume_id=1)
        self.assertTrue(report["published"])
        self.assertEqual(client.calls, [])
        self.assertEqual(report["yesterday_summary"][0]["citations"], ["chat:1"])
        self.assertFalse(self.path.exists())

    def test_modified_reduce_checkpoint_is_not_accepted(self):
        with self.assertRaises(DispatchPending):
            self.invoke(Client(), before_publish=Mock(side_effect=DispatchPending("paused")))
        saved = json.loads(self.path.read_text())
        saved["reduce"]["report"]["yesterday_summary"][0]["summary"] = "错误值"
        self.path.write_text(json.dumps(saved))
        client = Client()
        result = self.invoke(client, resume_id=1)
        self.assertEqual(result["yesterday_summary"][0]["summary"], "合成观察")
        self.assertEqual(client.calls, [("reduce", 4096)])

    def test_resume_checks_identity_terminal_state_and_input(self):
        self.invoke(None)
        with self.assertRaisesRegex(InsightsError, "resume_not_recoverable"):
            self.invoke(Client(), resume_id=1)
        with self.assertRaisesRegex(InsightsError, "resume_not_found"):
            self.invoke(Client(), resume_id=9999)
        with self.assertRaises(DispatchPending):
            self.invoke(Client("chat:2"))
        client = Client()
        old = self.opts
        self.opts = replace(old, max_output_tokens=2048)
        with self.assertRaisesRegex(InsightsError, "resume_identity_mismatch"):
            self.invoke(client, resume_id=2)
        self.opts = old
        self.source["evidence"][0]["text"] = "changed"
        with self.assertRaisesRegex(InsightsError, "resume_identity_mismatch"):
            self.invoke(client, resume_id=2)
        self.assertEqual(self.runs(), [(1, "partial"), (2, "running")])
        self.assertEqual(client.bound, [])
        self.assertEqual(client.calls, [])

    def test_auxiliary_failure_never_rewrites_committed_report(self):
        meeting = Mock()
        meeting.stale_status.return_value = {"status": "current"}
        meeting.mark_refreshed.side_effect = OSError("after commit")
        with patch.object(self.db, "finish_run", wraps=self.db.finish_run) as finish:
            with self.assertRaisesRegex(OSError, "after commit"):
                self.invoke(Client(), meeting_database=meeting, meeting_snapshot_hash="m1")
            self.assertEqual(finish.call_count, 1)
        meeting.mark_refreshed.assert_called_once_with(
            self.opts.report_date, 1, expected_snapshot_hash="m1"
        )
        self.assertEqual(self.runs(), [(1, "success")])
        meeting.mark_refreshed.reset_mock(side_effect=True)
        client = Client()
        with self.assertRaises(DispatchPending):
            self.invoke(
                client, resume_id=1, meeting_database=meeting,
                before_publish=Mock(side_effect=DispatchPending("revision_check")),
            )
        meeting.mark_refreshed.assert_not_called()
        self.assertTrue(self.invoke(client, resume_id=1, meeting_database=meeting)["published"])
        self.assertEqual(client.calls, [])

    def test_incomplete_map_does_not_send_incomplete_reduction(self):
        client = Client("chat:2", RuntimeError("provider error"))
        report = self.invoke(client)
        self.assertFalse(report["published"])
        self.assertEqual(report["model_status"], "partial")
        self.assertEqual([s for s, _ in client.calls], ["chat:1", "chat:2", "chat:3"])
        self.assertEqual(len(json.loads(self.path.read_text())["chunks"]), 2)

    def test_dispatch_restart_through_token_and_reduce_retries(self):
        # Real local outbox and report DB, only the coordinator is simulated.
        self.invoke(None)
        outbox = self.paths.root / "outbox.sqlite3"
        completed = Client()
        submissions = {}
        model = self.opts.model

        class API:
            def submit(self, key, envelope):
                if key in submissions:
                    raise AssertionError("duplicate submission")
                submissions[key] = envelope
                return {"job_id": key}

            def get(self, key):
                raw = json.dumps(
                    submissions[key]["request"], sort_keys=True,
                    ensure_ascii=False, separators=(",", ":"),
                )
                return {
                    "job_id": key, "model": model, "backend": "214",
                    "original_sha256": hashlib.sha256(raw.encode()).hexdigest(),
                    "principal": "feishu-archive-insights", "esg_eligible": False,
                    "state": "succeeded",
                }

            def result(self, key):
                request = submissions[key]["request"]
                messages = request["messages"]
                data = completed.chat_json(
                    messages, max_tokens=request["max_tokens"], temperature=0.1
                )
                stage, budget = completed.calls[-1]
                reason = "length" if stage == "chat:1" and budget == 4096 else "stop"
                if stage == "reduce" and len(messages) == 2:
                    data = {}  # One corrective reduce, no duplicate submissions.
                return {"model": model, "choices": [{
                    "finish_reason": reason, "message": {"content": json.dumps(data)},
                }]}

        # Each pending exception drops the client, just as a worker restart does.
        for attempt in range(7):
            client = DispatchClient(outbox, API())
            client.reconcile()
            self.db = InsightsDatabase(self.paths.insights_database)
            if attempt < 6:
                with self.assertRaises(DispatchPending):
                    self.invoke(client, resume_id=2 if attempt else None)
                self.assertEqual(client.pending_run(), 2)
                self.assertEqual(self.runs(), [(1, "partial"), (2, "running")])
            else:
                self.assertTrue(self.invoke(client, resume_id=2)["published"])
        self.assertEqual(completed.calls, [
            ("chat:1", 4096), ("chat:1", 16384), ("chat:2", 4096), ("chat:3", 4096),
            ("reduce", 4096), ("reduce", 4096),
        ])
        self.assertEqual(len(submissions), 6)
        self.assertEqual(self.runs(), [(1, "partial"), (2, "success")])

    def test_manual_publication_wins_the_race_before_scheduled_commit(self):
        self.opts = replace(self.opts, trigger="scheduled")

        def racing_manual_refresh():
            manual = replace(self.opts, trigger="manual", activate=False, map_checkpoint_path=None)
            other = InsightsDatabase(self.paths.insights_database)
            result = run_daily_insights(
                None, None, other, self.paths, manual, source=self.source, client=Client()
            )
            self.assertTrue(result["published"])

        with self.assertRaises(DispatchPending) as pending:
            self.invoke(Client(), before_publish=racing_manual_refresh)
        self.assertEqual(pending.exception.reason, "newer_published")
        self.assertEqual(pending.exception.retry_after, 5)
        self.assertEqual(self.runs(), [(1, "running"), (2, "success")])
        self.assertEqual(self.db.strict_daily(self.opts.report_date)["id"], 2)
