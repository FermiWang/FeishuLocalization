"""Offline regression tests for daily publication, using the real schema."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import threading
import unittest

from feishu_archive.insights_database import InsightsDatabase


OLD = "2026-12-13"
NEW = "2026-12-18"


class DailyPublicationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = InsightsDatabase(Path(tmp.name) / "insights.sqlite3")
        self.db.initialize()
        self.calls = 0

    def publish(self, day=NEW, *, started_at=None, status="success", mode="daily_current",
                activate=False, report=None, coverage=None, stats=None, trigger="scheduled",
                cite=False):
        self.calls += 1
        run = self.db.start_run(
            run_key=f"synthetic:{self.calls}", trigger=trigger,
            report_date=day, timezone="Asia/Shanghai",
            source_snapshot_hash=f"sample:{day}",
            started_at=started_at or self.calls,
            config={"analysis_mode": mode, "activate": activate} if mode else {},
        )
        body = dict(report_date=day, published=True, analysis_mode="daily_current",
                    model_status="success", failed_chunks=[], coverage={"complete": True})
        body.update(report or {})
        citations = []
        if cite:
            evidence = self.db.add_evidence(run["id"], {
                "source_kind": "chat", "source_id": "sample", "source_version": "1",
                "content_text": "合成记录", "evidence_key": "chat:sample",
            })
            citations.append(dict(evidence_id=evidence["id"], section="yesterday",
                                  citation_key="synthetic", claim_text="合成记录"))
        return self.db.finish_run(
            run["id"], status=status, report=body,
            coverage=coverage if coverage is not None else {"complete": True},
            stats=stats or {}, activate=activate, citations=citations,
            finished_at=self.calls+1000,
        )

    def test_strict_daily_reads_persistent_id_and_citations(self):
        run = self.publish(cite=True, report={"id": "untrusted"})
        selected = self.db.strict_daily(NEW)
        self.assertEqual(selected, self.db.latest_report(NEW))
        self.assertEqual(selected["id"], run["id"])
        self.assertEqual(selected["citations"][0]["evidence_key"], "chat:sample")
        self.assertIsNone(self.db.strict_daily(OLD))

    def test_qualified_success_required_despite_newer_rows(self):
        baseline = self.publish(report={"model_status": "not_required"}, activate=True)
        cases = [
            {"mode": "historical_backfill"},
            {"mode": None},
            {"trigger": "historical_backfill"},
            {"status": "partial"},
            {"coverage": {"complete": False}},
            {"coverage": {"complete": True, "blocking_issues": ["missing"]}},
            {"report": {"coverage": {"complete": False}}},
            {"report": {"coverage": None}},
            {"report": {"published": 1}},
            {"report": {"model_status": "partial"}},
            {"report": {"model_status": "unavailable"}},
            {"report": {"analysis_mode": "historical_backfill"}},
            {"report": {"report_date": OLD}},
            {"report": {"degraded": True}},
            {"report": {"failed_chunks": ["one"]}},
            {"report": {"chunk_failures": [{"error_code": "bad"}]}},
            {"stats": {"failed_chunks": 1}},
            {"stats": {"reduce_failure": {"reason": "bad"}}},
        ]
        for case in cases:
            with self.subTest(case=case):
                bad = self.publish(activate=True, **case)
                self.assertFalse(self.db.promote_daily(bad["id"]))
                self.assertEqual(self.db.strict_daily(NEW)["id"], baseline["id"])
                self.assertEqual(self.db.latest_report()["id"], baseline["id"])

    def test_no_tracking_history_as_daily(self):
        self.publish(mode="historical_backfill", report={"analysis_mode": "historical_backfill"})
        self.assertIsNotNone(self.db.latest_report(NEW))  # Compatibility fallback.
        self.assertIsNone(self.db.strict_daily(NEW))
        self.assertFalse(self.db.promote_daily(5000))
        self.assertIsNone(self.db.latest_report())

    def test_activate_in_finish_prioritizes_date_over_start_time(self):
        first = self.publish(started_at=2, activate=True)
        late = self.publish(OLD, started_at=3, activate=True)
        self.assertTrue(first["is_active"])
        self.assertFalse(late["is_active"])
        self.assertEqual(self.db.latest_report()["id"], first["id"])
        self.assertEqual(self.db.strict_daily(OLD)["id"], late["id"])
        self.assertFalse(self.db.promote_daily(late["id"]))

    def test_cannot_promote_old_day_even_before_first_activation(self):
        newest = self.publish(started_at=1)
        older = self.publish(OLD, started_at=2)
        self.assertFalse(self.db.promote_daily(older["id"]))
        self.assertIsNone(self.db.latest_report())
        for _ in range(2):
            self.assertTrue(self.db.promote_daily(newest["id"]))
            self.assertEqual(self.db.latest_report()["id"], newest["id"])

    def test_same_day_late_finish_does_not_replace_newer_version(self):
        newest = self.publish(started_at=100, activate=True)
        late = self.publish(started_at=90, activate=True)
        self.assertEqual(self.db.strict_daily(NEW)["id"], newest["id"])
        self.assertFalse(self.db.promote_daily(late["id"]))
        tied = self.publish(started_at=100, trigger="manual")
        self.assertTrue(self.db.promote_daily(tied["id"]))
        self.assertFalse(self.db.promote_daily(newest["id"]))
        self.assertEqual(self.db.latest_report()["id"], tied["id"])

    def test_transaction_rollback_leaves_previous_active(self):
        older = self.publish(OLD, activate=True)
        latest = self.publish()
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            with self.db.transaction():
                self.assertTrue(self.db.promote_daily(latest["id"]))
                raise RuntimeError("rollback")
        self.assertEqual(self.db.latest_report()["id"], older["id"])
        self.assertTrue(self.db.promote_daily(latest["id"]))
        self.assertEqual(self.db.integrity_check(), "ok")

    def test_competing_recovery_workers_move_pointer_once(self):
        old = self.publish(OLD)
        new = self.publish()
        ids = [old["id"], new["id"]] * 3
        barrier = threading.Barrier(len(ids))

        def attempt(identity):
            writer = InsightsDatabase(self.db.path)
            barrier.wait(timeout=10)
            return writer.promote_daily(identity)

        with ThreadPoolExecutor(max_workers=len(ids)) as pool:
            self.assertEqual(list(pool.map(attempt, ids)), [False, True] * 3)
        self.assertEqual(self.db.latest_report()["id"], new["id"])
        with self.db.connection() as con:
            self.assertEqual(con.execute("SELECT sum(is_active) FROM analysis_runs").fetchone()[0], 1)

    def test_scheduled_reentry_reuses_publication_before_projection(self):
        # The automatic caller checks strict_daily inside the write transaction.
        for activate in (False, True, True):
            with self.db.transaction():
                existing = self.db.strict_daily(NEW)
                if existing is None:
                    existing = self.publish(activate=activate)
                    self.db.upsert_task_observation({
                        "run_id": existing["id"], "task": {"title": "合成事项"},
                        "observed_status": "open",
                    })
                    self.db.upsert_opportunity_signal({
                        "run_id": existing["id"], "opportunity": {"title": "合成服务"},
                    })
                if activate:
                    self.assertTrue(self.db.promote_daily(existing["id"]))
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.db.list_opportunities()[0]["signal_count"], 1)
        with self.db.connection() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM task_observations").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
