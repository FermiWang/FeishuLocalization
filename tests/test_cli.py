from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from feishu_archive.cli import (
    _InsightsProviderSession,
    _LoadAwareBackfillClient,
    _apply_insights_provider_args,
    _warm_cold_start_vmlx,
    _run_insights_backfill_loop,
    _run_insights_backfill_step,
    _app_config,
    _client,
    _doctor,
    _mail_client,
    _mail_app_config,
    _mail_oauth_readiness,
    _yesterday,
    build_parser,
    main,
)
from feishu_archive.config import (
    ArchivePaths,
    DEFAULT_INSIGHTS_BACKFILL_ACCEPT_DEGRADED_AFTER_PARTIALS,
    DEFAULT_INSIGHTS_BACKFILL_CONTINUE_MIN_IDLE_SECONDS,
    DEFAULT_INSIGHTS_BACKFILL_MIN_IDLE_SECONDS,
    DEFAULT_INSIGHTS_BACKFILL_LOOP_ERROR_SECONDS,
    DEFAULT_INSIGHTS_BACKFILL_LOOP_MAX_CONSECUTIVE_ERRORS,
    DEFAULT_INSIGHTS_BACKFILL_LOOP_MONITOR_SECONDS,
    DEFAULT_INSIGHTS_BACKFILL_LOOP_POLL_SECONDS,
    DEFAULT_INSIGHTS_BACKFILL_LOOP_YIELD_SECONDS,
    DEFAULT_INSIGHTS_TIMEZONE,
    DEFAULT_QWEN214_BACKFILL_LOCAL_PORT,
    DEFAULT_QWEN214_DAILY_LOCAL_PORT,
    DEFAULT_QWEN214_MODEL,
    DEFAULT_QWEN214_REMOTE_PORT,
    DEFAULT_QWEN214_STRUCTURED_OUTPUT_VERSION,
    DEFAULT_VMLX_STRUCTURED_OUTPUT_VERSION,
    INSIGHTS_PROVIDER_QWEN214,
    INSIGHTS_PROVIDER_VMLX179,
    DEFAULT_MAX_MAIL_ATTACHMENT_BYTES,
    DEFAULT_MAX_MAIL_BYTES,
    DEFAULT_SCOPES,
    MAIL_SCOPES,
    MAIL_TOKEN_NAMESPACE,
)
from feishu_archive.backfill import load_backfill_state
from feishu_archive.vmlx import VMLXResponseError
from feishu_archive.database import ArchiveDatabase
from feishu_archive.insights import (
    PROJECTION_VERSION,
    PROMPT_VERSION,
    InsightsRunOptions,
    deterministic_report,
    insights_run_identity,
)
from feishu_archive.insights_database import InsightsDatabase
from feishu_archive.insights_sources import calendar_day_window, extract_daily_sources
from feishu_archive.keychain import MemoryTokenStore
from feishu_archive.mail_database import MailDatabase


def _empty_evidence_sources(database, mail_database, report_date, tz, meeting_database=None):
    """Real extraction with evidence stripped, driving the no-model path."""
    source = extract_daily_sources(
        database, mail_database, report_date, tz, meeting_database
    )
    source = dict(source)
    source["evidence"] = []
    return source


class AppConfigTests(unittest.TestCase):
    def test_doctor_requires_every_main_oauth_scope_and_fails_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            paths = ArchivePaths(Path(temp))
            paths.ensure()
            database = ArchiveDatabase(paths.database)
            database.initialize()
            values = {
                "app_id": "cli_app",
                "cli_app:app_secret": "secret",
                "cli_app:refresh_token": "refresh",
                "cli_app:scope": " ".join(
                    scope
                    for scope in DEFAULT_SCOPES
                    if scope not in {"offline_access", "search:message"}
                ),
            }
            with (
                patch("feishu_archive.cli.KeychainStore") as store_class,
                patch("feishu_archive.cli.subprocess.run") as run,
                patch("feishu_archive.cli.shutil.disk_usage") as disk_usage,
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                store_class.return_value.get.side_effect = values.get
                run.return_value = SimpleNamespace(stdout="FileVault is On.", stderr="")
                disk_usage.return_value = SimpleNamespace(free=20 * 1024**3)
                self.assertTrue(_doctor(database, paths.root))
            self.assertIn("飞书主 OAuth 权限", output.getvalue())
            self.assertIn("search:message", output.getvalue())

    def test_cold_start_warmup_initializes_idle_clock_then_defers(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.last_request_time = None
                self.chat_calls = 0

            def health(self):
                return {
                    "status": "healthy",
                    "model_loaded": True,
                    "model_name": "model",
                    "last_request_time": self.last_request_time,
                    "scheduler": {"num_running": 0, "num_waiting": 0},
                }

            def chat_json(self, messages, *, max_tokens, temperature):
                self.chat_calls += 1
                self.last_request_time = time.time()
                return {"ready": True}

        client = Client()
        missing = {
            "ready": False,
            "state": "unknown",
            "reason": "vmlx_last_request_uninitialized",
            "summary": {},
        }
        refreshed = _warm_cold_start_vmlx(
            client,
            missing,
            models=[{"id": "model"}],
            requested_model="model",
            minimum_idle_seconds=300,
        )

        self.assertEqual(client.chat_calls, 1)
        self.assertFalse(refreshed["ready"])
        self.assertEqual(refreshed["reason"], "vmlx_idle_cooldown")
        self.assertTrue(refreshed["summary"]["cold_start_warmup_attempted"])

        missing_field = {
            "ready": False,
            "state": "unknown",
            "reason": "vmlx_last_request_missing",
            "summary": {},
        }
        unchanged = _warm_cold_start_vmlx(
            client,
            missing_field,
            models=[{"id": "model"}],
            requested_model="model",
            minimum_idle_seconds=300,
        )
        self.assertIs(unchanged, missing_field)
        self.assertEqual(client.chat_calls, 1)

    def test_per_request_gate_can_self_prime_a_cold_engine(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.last_request_time = None
                self.calls = []

            def health(self):
                return {
                    "status": "healthy",
                    "model_loaded": True,
                    "model_name": "model",
                    "last_request_time": self.last_request_time,
                    "scheduler": {"num_running": 0, "num_waiting": 0},
                }

            def chat_json(self, messages, *, max_tokens, temperature):
                self.calls.append(messages)
                self.last_request_time = time.time()
                return {"ok": True}

        client = Client()
        gate = _LoadAwareBackfillClient(
            client,
            models=[{"id": "model"}],
            requested_model="model",
            maximum_wait_seconds=1,
            stability_seconds=0,
        )

        result = gate.chat_json(
            [{"role": "user", "content": "actual request"}],
            max_tokens=10,
            temperature=0.1,
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(client.calls[1][0]["content"], "actual request")

    def test_backfill_load_gate_latches_closed_after_health_failure(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.chat_calls = 0

            def health(self):
                raise RuntimeError("probe failed")

            def chat_json(self, messages, *, max_tokens, temperature):
                self.chat_calls += 1
                return {}

        client = Client()
        gate = _LoadAwareBackfillClient(
            client,
            models=[{"id": "model"}],
            requested_model="model",
            maximum_wait_seconds=0,
            poll_seconds=0.1,
        )
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "load_gate_closed"):
                gate.chat_json([], max_tokens=1, temperature=0.1)
        self.assertEqual(client.chat_calls, 0)

    def test_backfill_load_gate_stays_open_after_response_payload_error(self) -> None:
        class Client:
            def __init__(self) -> None:
                self.chat_calls = 0

            def health(self):
                return {
                    "status": "healthy",
                    "model_loaded": True,
                    "model_name": "model",
                    "last_request_time": time.time(),
                    "scheduler": {"num_running": 0, "num_waiting": 0},
                }

            def chat_json(self, messages, *, max_tokens, temperature):
                self.chat_calls += 1
                if self.chat_calls == 1:
                    raise VMLXResponseError("vMLX response does not contain valid JSON")
                return {"ok": True}

        client = Client()
        gate = _LoadAwareBackfillClient(
            client,
            models=[{"id": "model"}],
            requested_model="model",
            stability_seconds=0,
        )
        with self.assertRaises(VMLXResponseError):
            gate.chat_json([], max_tokens=1, temperature=0.1)
        self.assertFalse(gate.blocked)
        result = gate.chat_json([], max_tokens=2, temperature=0.1)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(client.chat_calls, 2)

    def test_qwen_provider_forces_full_idle_gate_before_every_submission(self) -> None:
        class Client:
            def chat_json(self, messages, *, max_tokens, temperature):
                return {"ok": True}

        class Gate:
            def __init__(self) -> None:
                self.minimum_idle_seconds = []
                self.resets = 0

            def probe(self, client, *, minimum_idle_seconds):
                self.minimum_idle_seconds.append(minimum_idle_seconds)
                return {"ready": True, "state": "idle", "reason": "qwen214_idle"}

            def reset_for_submission(self):
                self.resets += 1

        session = _InsightsProviderSession(
            SimpleNamespace(
                provider=INSIGHTS_PROVIDER_QWEN214,
                model=DEFAULT_QWEN214_MODEL,
            ),
            ArchivePaths(Path("/synthetic/not-used")),
        )
        session.client = Client()
        session.models = [{"id": DEFAULT_QWEN214_MODEL}]
        session.qwen_gate = Gate()
        self.assertTrue(session.initial_load(0)["ready"])
        client = session.gated_client(minimum_idle_seconds=10)
        self.assertEqual(
            client.chat_json([], max_tokens=1, temperature=0),
            {"ok": True},
        )
        self.assertEqual(session.qwen_gate.minimum_idle_seconds, [60, 60])
        self.assertEqual(session.qwen_gate.resets, 1)

    def test_qwen_token_retry_rechecks_gate_and_resets_each_submission(self) -> None:
        from feishu_archive.insights import (
            _OUTPUT_TOKEN_RETRY_BUDGET,
            _chat_json_with_token_retry,
        )
        from feishu_archive.vmlx import VMLXRetryableResponseError

        class Client:
            def __init__(self) -> None:
                self.max_tokens: list[int] = []

            def chat_json(self, messages, *, max_tokens, temperature):
                self.max_tokens.append(max_tokens)
                if len(self.max_tokens) == 1:
                    raise VMLXRetryableResponseError(
                        "Qwen214 completion reached the token limit"
                    )
                return {"ok": True}

        class Gate:
            def __init__(self) -> None:
                self.minimum_idle_seconds: list[int] = []
                self.resets = 0

            def probe(self, client, *, minimum_idle_seconds):
                self.minimum_idle_seconds.append(minimum_idle_seconds)
                return {"ready": True, "state": "idle", "reason": "qwen214_idle"}

            def reset_for_submission(self):
                self.resets += 1

        session = _InsightsProviderSession(
            SimpleNamespace(
                provider=INSIGHTS_PROVIDER_QWEN214,
                model=DEFAULT_QWEN214_MODEL,
            ),
            ArchivePaths(Path("/synthetic/not-used")),
        )
        session.client = Client()
        session.models = [{"id": DEFAULT_QWEN214_MODEL}]
        session.qwen_gate = Gate()
        gated = session.gated_client(minimum_idle_seconds=10)

        result = _chat_json_with_token_retry(
            gated,
            [{"role": "user", "content": "synthetic"}],
            max_tokens=4096,
            temperature=0,
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(
            session.client.max_tokens,
            [4096, _OUTPUT_TOKEN_RETRY_BUDGET],
        )
        self.assertEqual(session.qwen_gate.minimum_idle_seconds, [60, 60])
        self.assertEqual(session.qwen_gate.resets, 2)

    def test_backfill_load_gate_refuses_calls_past_window_budget(self) -> None:
        client = MagicMock()
        gate = _LoadAwareBackfillClient(
            client,
            models=[{"id": "model"}],
            requested_model="model",
            hard_deadline_monotonic=0,
        )
        with self.assertRaisesRegex(RuntimeError, "window_closed"):
            gate.chat_json([], max_tokens=1, temperature=0.1)
        self.assertTrue(gate.step_budget_exhausted)
        client.health.assert_not_called()
        client.chat_json.assert_not_called()

    def test_backfill_step_replays_cached_daily_and_resets_when_archive_empties(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            paths = ArchivePaths(Path(temp))
            paths.ensure()
            archive = ArchiveDatabase(paths.database)
            archive.initialize()
            mail = MailDatabase(paths.mail_database)
            mail.initialize()
            insights = InsightsDatabase(paths.insights_database)
            insights.initialize()
            sync_at = int(time.time() * 1000)
            with archive.connection() as con:
                con.execute(
                    "INSERT INTO sync_jobs(trigger, started_at, finished_at, status) "
                    "VALUES ('test', ?, ?, 'success')",
                    (sync_at - 1, sync_at),
                )
                con.execute(
                    "INSERT INTO wiki_sync_runs(trigger, started_at, finished_at, status) "
                    "VALUES ('test', ?, ?, 'success')",
                    (sync_at - 1, sync_at),
                )
            with mail.connection() as con:
                con.execute(
                    "INSERT INTO sync_runs(trigger, started_at, finished_at, status, coverage_scope) "
                    "VALUES ('test', ?, ?, 'success', 'all_folders')",
                    (sync_at - 1, sync_at),
                )
            archive.upsert_conversation({"chat_id": "oc-backfill", "name": "回填群"})
            window = calendar_day_window("2026-08-12", "Europe/Amsterdam")
            occurred_at = int(window["start_ms"]) + 1000
            with archive.connection() as con:
                con.execute(
                    """
                    INSERT INTO messages(
                        message_id, chat_id, message_type, sender_id,
                        created_at, body_text, raw_json, archived_at
                    ) VALUES ('om-backfill', 'oc-backfill', 'text', 'other', ?,
                              '请跟进 A 项目', '{}', ?)
                    """,
                    (occurred_at, occurred_at),
                )

            source = extract_daily_sources(
                archive, mail, "2026-08-12", "Europe/Amsterdam"
            )
            historical_options = InsightsRunOptions(
                report_date="2026-08-12",
                analysis_mode="historical_backfill",
                activate=False,
                include_carryover=False,
            )
            identity = insights_run_identity(source, historical_options)
            daily_run = insights.start_run(
                run_key="compatible-daily-for-backfill",
                report_date="2026-08-12",
                timezone="Europe/Amsterdam",
                model_id=historical_options.model,
                prompt_version=PROMPT_VERSION,
                source_snapshot_hash=identity["source_snapshot_hash"],
                config={
                    "provider": historical_options.provider,
                    "model": historical_options.model,
                    "structured_output_version": (
                        historical_options.structured_output_version
                    ),
                    "analysis_mode": "daily_current",
                    "activate": True,
                    "include_carryover": True,
                    "max_chunk_chars": historical_options.max_chunk_chars,
                    "max_output_tokens": historical_options.max_output_tokens,
                    "projection_version": PROJECTION_VERSION,
                },
            )
            evidence_item = source["evidence"][0]
            evidence = insights.add_evidence(
                daily_run["id"],
                {
                    **evidence_item,
                    "evidence_key": evidence_item["evidence_id"],
                    "source_version": "v1",
                    "content_text": evidence_item["text"],
                },
            )
            insights.upsert_task_observation(
                {
                    "run_id": daily_run["id"],
                    "evidence_id": evidence["id"],
                    "observation_key": "daily-original-task",
                    "task": {
                        "task_key": "task:daily-scoped",
                        "title": "跟进 A 项目",
                        "payload": {"projection_version": PROJECTION_VERSION},
                    },
                    "observed_status": "open",
                    "observed_at": occurred_at,
                }
            )
            daily_report = {
                "report_date": "2026-08-12",
                "timezone": "Europe/Amsterdam",
                "model": historical_options.model,
                "prompt_version": PROMPT_VERSION,
                "analysis_mode": "daily_current",
                "model_status": "success",
                "published": True,
                "coverage": source["coverage"],
                "yesterday_summary": [],
                "today_plan": [],
                "commercial_opportunities": [],
            }
            insights.finish_run(
                daily_run["id"],
                status="success",
                report=daily_report,
                stats={"evidence": 1},
            )
            args = build_parser().parse_args(
                ["insights-backfill-step", "--timezone", "Europe/Amsterdam"]
            )

            with patch("feishu_archive.cli._yesterday", return_value="2026-08-12"):
                _run_insights_backfill_step(args, paths, archive, mail)
                state = load_backfill_state(paths.insights_backfill_state)
                self.assertEqual(state["last_outcome"], "daily_current_covered")
                self.assertEqual(
                    insights.list_tasks(limit=None)[0]["task_key"],
                    "task:daily-scoped",
                )
                self.assertEqual(insights.status()["archived_tasks"], 1)

                _run_insights_backfill_step(args, paths, archive, mail)
                state = load_backfill_state(paths.insights_backfill_state)
                self.assertTrue(state["cumulative_ledger_complete"])
                original_campaign = state["campaign_id"]

                with archive.connection() as con:
                    con.execute(
                        "UPDATE messages SET deleted=1 WHERE message_id='om-backfill'"
                    )
                _run_insights_backfill_step(args, paths, archive, mail)

            state = load_backfill_state(paths.insights_backfill_state)
            self.assertNotEqual(state["campaign_id"], original_campaign)
            self.assertEqual(state["campaign_change_reason"], "source_snapshot_changed")
            self.assertEqual(state["last_report_date"], "2026-08-12")
            self.assertEqual(state["last_outcome"], "empty")
            self.assertFalse(state["cumulative_ledger_complete"])
            self.assertEqual(state["last_projection_reset"]["include_current"], 1)
            self.assertEqual(insights.list_tasks(limit=None), [])

    def _degraded_backfill_fixture(self, temp: str):
        paths = ArchivePaths(Path(temp))
        paths.ensure()
        archive = ArchiveDatabase(paths.database)
        archive.initialize()
        mail = MailDatabase(paths.mail_database)
        mail.initialize()
        insights = InsightsDatabase(paths.insights_database)
        insights.initialize()
        sync_at = int(time.time() * 1000)
        with archive.connection() as con:
            con.execute(
                "INSERT INTO sync_jobs(trigger, started_at, finished_at, status) "
                "VALUES ('test', ?, ?, 'success')",
                (sync_at - 1, sync_at),
            )
            con.execute(
                "INSERT INTO wiki_sync_runs(trigger, started_at, finished_at, status) "
                "VALUES ('test', ?, ?, 'success')",
                (sync_at - 1, sync_at),
            )
        with mail.connection() as con:
            con.execute(
                "INSERT INTO sync_runs(trigger, started_at, finished_at, status, coverage_scope) "
                "VALUES ('test', ?, ?, 'success', 'all_folders')",
                (sync_at - 1, sync_at),
            )
        archive.upsert_conversation({"chat_id": "oc-degraded", "name": "降级群"})
        window = calendar_day_window("2026-08-12", "Europe/Amsterdam")
        occurred_at = int(window["start_ms"]) + 1000
        with archive.connection() as con:
            con.execute(
                """
                INSERT INTO messages(
                    message_id, chat_id, message_type, sender_id,
                    created_at, body_text, raw_json, archived_at
                ) VALUES ('om-degraded', 'oc-degraded', 'text', 'other', ?,
                          '请跟进降级测试', '{}', ?)
                """,
                (occurred_at, occurred_at),
            )
        args = SimpleNamespace(
            timezone="Europe/Amsterdam",
            model="model",
            start_hour=6,
            end_hour=22,
            minimum_idle_seconds=300,
            scheduled=False,
            host="192.168.100.179",
            user="apple",
            local_port=11435,
            remote_port=11435,
        )
        return paths, archive, mail, insights, args

    def _seed_reduce_degraded_partial(
        self, insights: InsightsDatabase, report_date: str, model: str, index: int
    ) -> None:
        run = insights.start_run(
            trigger="historical_backfill",
            report_date=report_date,
            timezone="Europe/Amsterdam",
            model_id=model,
            prompt_version=PROMPT_VERSION,
            source_snapshot_hash="degraded-snapshot",
            run_key=f"seeded-partial:{report_date}:{index}",
            config={
                "provider": INSIGHTS_PROVIDER_VMLX179,
                "model": model,
                "structured_output_version": DEFAULT_VMLX_STRUCTURED_OUTPUT_VERSION,
                "analysis_mode": "historical_backfill",
                "activate": False,
                "include_carryover": False,
            },
        )
        insights.finish_run(
            run["id"],
            status="partial",
            report={
                "report_date": report_date,
                "model_status": "partial",
                "degraded_reason": "综合归纳失败；保留确定性统计",
                "reduce_failure": {
                    "attempts": ["reduce_invalid_json"],
                    "retry_attempted": True,
                },
            },
            error="reduce_invalid_json",
        )

    def _fake_reduce_degraded_run(self, source: dict, options, insights_db):
        run = insights_db.start_run(
            trigger=options.trigger,
            report_date=options.report_date,
            timezone=options.timezone,
            window_start=int(source["window"]["start_ms"]),
            window_end=int(source["window"]["end_ms"]),
            snapshot_at=1,
            model_id=options.model,
            prompt_version=PROMPT_VERSION,
            source_snapshot_hash="degraded-snapshot",
            run_key=f"degraded:{options.report_date}:{time.time_ns()}",
            config={
                "provider": options.provider,
                "model": options.model,
                "structured_output_version": options.structured_output_version,
                "analysis_mode": options.analysis_mode,
                "activate": options.activate,
                "include_carryover": options.include_carryover,
            },
        )
        report = deterministic_report(source, model_status="partial")
        report.update(
            {
                "report_date": options.report_date,
                "timezone": options.timezone,
                "model": options.model,
                "prompt_version": PROMPT_VERSION,
                "analysis_mode": options.analysis_mode,
                "published": False,
                "coverage": source.get("coverage") or {},
                "degraded_reason": "综合归纳失败；保留确定性统计",
                "reduce_failure": {
                    "attempts": ["reduce_invalid_json"],
                    "retry_attempted": True,
                },
            }
        )
        insights_db.finish_run(
            run["id"],
            status="partial",
            report=report,
            stats={"reduce_failure": report["reduce_failure"]},
            error="reduce_invalid_json",
        )
        return report

    def test_backfill_step_accepts_degraded_report_after_repeated_partials(self) -> None:
        threshold = DEFAULT_INSIGHTS_BACKFILL_ACCEPT_DEGRADED_AFTER_PARTIALS
        with tempfile.TemporaryDirectory() as temp:
            paths, archive, mail, insights, args = self._degraded_backfill_fixture(temp)
            for index in range(threshold - 1):
                self._seed_reduce_degraded_partial(
                    insights, "2026-08-12", args.model, index
                )

            def fake_run(db, mail_db, insights_db, paths_arg, options, **kwargs):
                return self._fake_reduce_degraded_run(
                    kwargs["source"], options, insights_db
                )

            with (
                patch("feishu_archive.cli._yesterday", return_value="2026-08-12"),
                patch(
                    "feishu_archive.cli.extract_daily_sources",
                    side_effect=_empty_evidence_sources,
                ),
                patch("feishu_archive.cli.run_daily_insights", side_effect=fake_run),
            ):
                _run_insights_backfill_step(args, paths, archive, mail)

            state = load_backfill_state(paths.insights_backfill_state)
            self.assertEqual(state["last_outcome"], "degraded")
            self.assertEqual(
                state["last_reason"],
                f"accepted_degraded_after_{threshold}_partials",
            )
            self.assertEqual(state["last_report_date"], "2026-08-12")
            self.assertEqual(state["processed_days"], 1)
            self.assertEqual(state["degraded_days"], ["2026-08-12"])
            self.assertEqual(state["degraded_accepted_days"], 1)
            self.assertIsNotNone(state["last_run_id"])
            # The only date is processed, so the campaign moves to auditing.
            self.assertIsNone(state["next_date"])
            self.assertEqual(state["status"], "auditing")
            exported = (
                paths.insights_exports / "history" / "2026-08-12.json"
            )
            self.assertTrue(exported.exists())

    def test_backfill_step_rejects_degraded_report_below_partial_threshold(self) -> None:
        threshold = DEFAULT_INSIGHTS_BACKFILL_ACCEPT_DEGRADED_AFTER_PARTIALS
        with tempfile.TemporaryDirectory() as temp:
            paths, archive, mail, insights, args = self._degraded_backfill_fixture(temp)
            for index in range(threshold - 2):
                self._seed_reduce_degraded_partial(
                    insights, "2026-08-12", args.model, index
                )

            def fake_run(db, mail_db, insights_db, paths_arg, options, **kwargs):
                return self._fake_reduce_degraded_run(
                    kwargs["source"], options, insights_db
                )

            with (
                patch("feishu_archive.cli._yesterday", return_value="2026-08-12"),
                patch(
                    "feishu_archive.cli.extract_daily_sources",
                    side_effect=_empty_evidence_sources,
                ),
                patch("feishu_archive.cli.run_daily_insights", side_effect=fake_run),
            ):
                _run_insights_backfill_step(args, paths, archive, mail)

            state = load_backfill_state(paths.insights_backfill_state)
            self.assertEqual(state["last_outcome"], "error")
            self.assertEqual(state["last_reason"], "analysis_not_publishable:partial")
            self.assertEqual(state["next_date"], "2026-08-12")
            self.assertEqual(state["processed_days"], 0)
            self.assertEqual(state.get("degraded_days"), [])
            self.assertEqual(state["error_attempts"], 1)

    def test_backfill_step_accepts_degraded_report_when_step_budget_exhausted(self) -> None:
        threshold = DEFAULT_INSIGHTS_BACKFILL_ACCEPT_DEGRADED_AFTER_PARTIALS

        class FakeTunnel:
            def __init__(self, **kwargs) -> None:
                pass

            def __enter__(self):
                return "http://127.0.0.1:1"

            def __exit__(self, *exc) -> bool:
                return False

        class FakeEngine:
            def models(self):
                return [{"id": "model"}]

            def health(self):
                return {
                    "status": "healthy",
                    "model_loaded": True,
                    "model_name": "model",
                    "last_request_time": time.time() - 10000,
                    "scheduler": {"num_running": 0, "num_waiting": 0},
                }

        with tempfile.TemporaryDirectory() as temp:
            paths, archive, mail, insights, args = self._degraded_backfill_fixture(temp)
            args.scheduled = True
            args.start_hour = 0
            args.end_hour = 24
            args.identity_file = None
            for index in range(threshold - 2):
                self._seed_reduce_degraded_partial(
                    insights, "2026-08-12", args.model, index
                )

            def fake_run(db, mail_db, insights_db, paths_arg, options, **kwargs):
                # The reduce dies on the step deadline: the run still commits
                # a partial fallback report, then the step notices the closed
                # budget.
                kwargs["client"].step_budget_exhausted = True
                return self._fake_reduce_degraded_run(
                    kwargs["source"], options, insights_db
                )

            patches = (
                patch("feishu_archive.cli._yesterday", return_value="2026-08-12"),
                patch("feishu_archive.cli.within_backfill_window", return_value=True),
                patch(
                    "feishu_archive.cli.scheduled_backfill_step_budget_seconds",
                    return_value=1800.0,
                ),
                patch("feishu_archive.vmlx.Tunnel", FakeTunnel),
                patch("feishu_archive.vmlx.VMLXClient", lambda *a, **k: FakeEngine()),
                patch("feishu_archive.cli.run_daily_insights", side_effect=fake_run),
                patch("time.sleep"),
            )
            with patches[0], patches[1], patches[2], patches[3], patches[4], \
                    patches[5], patches[6]:
                # Below the threshold the exhausted budget still defers.
                _run_insights_backfill_step(args, paths, archive, mail)
                state = load_backfill_state(paths.insights_backfill_state)
                self.assertEqual(state["last_outcome"], "deferred")
                self.assertEqual(
                    state["last_reason"], "scheduled_step_budget_exhausted"
                )
                self.assertEqual(state["next_date"], "2026-08-12")
                self.assertEqual(state["processed_days"], 0)

                # The next partial reaches the threshold: the complete
                # deterministic fallback report is accepted despite the closed
                # budget, and the date finally advances.
                _run_insights_backfill_step(args, paths, archive, mail)
                state = load_backfill_state(paths.insights_backfill_state)
                self.assertEqual(state["last_outcome"], "degraded")
                self.assertEqual(
                    state["last_reason"],
                    f"accepted_degraded_after_{threshold}_partials",
                )
                self.assertEqual(state["processed_days"], 1)
                self.assertEqual(state["degraded_days"], ["2026-08-12"])
                self.assertIsNone(state["next_date"])

    def test_consecutive_reduce_degraded_partials_stops_at_other_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            paths = ArchivePaths(Path(temp))
            paths.ensure()
            insights = InsightsDatabase(paths.insights_database)
            insights.initialize()
            for index in range(3):
                self._seed_reduce_degraded_partial(
                    insights, "2026-08-12", "model", index
                )
            # A partial without reduce_failure metadata breaks the streak.
            run = insights.start_run(
                trigger="historical_backfill",
                report_date="2026-08-12",
                timezone="Europe/Amsterdam",
                model_id="model",
                prompt_version=PROMPT_VERSION,
                source_snapshot_hash="degraded-snapshot",
                run_key="seeded-partial:no-reduce-failure",
                config={"analysis_mode": "historical_backfill"},
            )
            insights.finish_run(
                run["id"],
                status="partial",
                report={"report_date": "2026-08-12", "model_status": "partial"},
                error="coverage_incomplete",
            )
            for index in range(2):
                self._seed_reduce_degraded_partial(
                    insights, "2026-08-12", "model", 10 + index
                )
            # A different model's runs are invisible to the streak.
            self._seed_reduce_degraded_partial(
                insights, "2026-08-12", "other-model", 99
            )
            # A stale in-flight row left by a killed process neither extends
            # nor breaks the streak.
            insights.start_run(
                trigger="historical_backfill",
                report_date="2026-08-12",
                timezone="Europe/Amsterdam",
                model_id="model",
                prompt_version=PROMPT_VERSION,
                source_snapshot_hash="degraded-snapshot",
                run_key="seeded-stale-running",
                config={"analysis_mode": "historical_backfill"},
            )

            result = insights.consecutive_reduce_degraded_partials(
                report_date="2026-08-12",
                timezone="Europe/Amsterdam",
                model_id="model",
                prompt_version=PROMPT_VERSION,
            )
            self.assertEqual(result["streak"], 2)
            self.assertIsNotNone(result["latest_run_id"])
            empty = insights.consecutive_reduce_degraded_partials(
                report_date="2026-08-12",
                timezone="Europe/Amsterdam",
                model_id="unknown-model",
                prompt_version=PROMPT_VERSION,
            )
            self.assertEqual(empty, {"streak": 0, "latest_run_id": None})

    def test_backfill_parser_exposes_loop_mode_and_dedicated_tunnel_port(self) -> None:
        args = build_parser().parse_args(["insights-backfill-step"])
        self.assertFalse(args.loop)
        self.assertIsNone(args.local_port)
        _apply_insights_provider_args(args, lane="backfill")
        self.assertEqual(args.local_port, DEFAULT_QWEN214_BACKFILL_LOCAL_PORT)
        args = build_parser().parse_args(["insights-backfill-step", "--loop"])
        self.assertTrue(args.loop)

    def test_backfill_loop_continues_immediately_after_own_engine_step(self) -> None:
        outcomes = [
            {"outcome": "success", "reason": None, "last_outcome": "success"},
            {
                "outcome": "deferred",
                "reason": "scheduled_step_budget_exhausted",
                "last_outcome": None,
            },
            {"outcome": "success", "reason": None, "last_outcome": "empty"},
            {"outcome": "complete", "reason": None, "last_outcome": "audit_match"},
        ]
        calls: list[int | None] = []
        sleeps: list[float] = []

        def fake_step(args, paths, database, mail_database, *, min_idle_seconds=None):
            calls.append(min_idle_seconds)
            if not outcomes:
                raise SystemExit(0)
            return outcomes.pop(0)

        args = SimpleNamespace(scheduled=False)
        with patch(
            "feishu_archive.cli._run_insights_backfill_step", side_effect=fake_step
        ), patch("time.sleep", side_effect=lambda seconds: sleeps.append(seconds)):
            with self.assertRaises(SystemExit) as caught:
                _run_insights_backfill_loop(args, None, None, None)

        self.assertEqual(caught.exception.code, 0)
        self.assertTrue(args.scheduled)
        self.assertEqual(
            calls,
            [
                None,
                DEFAULT_INSIGHTS_BACKFILL_CONTINUE_MIN_IDLE_SECONDS,
                DEFAULT_INSIGHTS_BACKFILL_CONTINUE_MIN_IDLE_SECONDS,
                None,
                None,
            ],
        )
        self.assertEqual(
            sleeps,
            [
                DEFAULT_INSIGHTS_BACKFILL_LOOP_YIELD_SECONDS,
                DEFAULT_INSIGHTS_BACKFILL_LOOP_YIELD_SECONDS,
                DEFAULT_INSIGHTS_BACKFILL_LOOP_YIELD_SECONDS,
                DEFAULT_INSIGHTS_BACKFILL_LOOP_MONITOR_SECONDS,
            ],
        )

    def test_backfill_loop_waits_and_keeps_full_idle_after_external_activity(self) -> None:
        outcomes = [
            {"outcome": "deferred", "reason": "vmlx_scheduler_busy", "last_outcome": None},
            {"outcome": "deferred", "reason": "vmlx_idle_cooldown", "last_outcome": None},
            {"outcome": "audit_match", "reason": None, "last_outcome": "audit_match"},
        ]
        calls: list[int | None] = []
        sleeps: list[float] = []

        def fake_step(args, paths, database, mail_database, *, min_idle_seconds=None):
            calls.append(min_idle_seconds)
            if not outcomes:
                raise SystemExit(0)
            return outcomes.pop(0)

        with patch(
            "feishu_archive.cli._run_insights_backfill_step", side_effect=fake_step
        ), patch("time.sleep", side_effect=lambda seconds: sleeps.append(seconds)):
            with self.assertRaises(SystemExit) as caught:
                _run_insights_backfill_loop(SimpleNamespace(scheduled=False), None, None, None)

        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(calls, [None, None, None, None])
        self.assertEqual(
            sleeps,
            [
                DEFAULT_INSIGHTS_BACKFILL_LOOP_POLL_SECONDS,
                DEFAULT_INSIGHTS_BACKFILL_LOOP_POLL_SECONDS,
                DEFAULT_INSIGHTS_BACKFILL_LOOP_YIELD_SECONDS,
            ],
        )

    def test_qwen_backfill_continuation_never_uses_legacy_ten_second_idle(self) -> None:
        outcomes = [
            {"outcome": "success", "reason": None, "last_outcome": "success"},
            {"outcome": "complete", "reason": None, "last_outcome": None},
        ]
        calls: list[int | None] = []

        def fake_step(args, paths, database, mail_database, *, min_idle_seconds=None):
            calls.append(min_idle_seconds)
            if not outcomes:
                raise SystemExit(0)
            return outcomes.pop(0)

        args = SimpleNamespace(
            scheduled=False,
            provider=INSIGHTS_PROVIDER_QWEN214,
        )
        with patch(
            "feishu_archive.cli._run_insights_backfill_step", side_effect=fake_step
        ), patch("time.sleep"):
            with self.assertRaises(SystemExit):
                _run_insights_backfill_loop(args, None, None, None)
        self.assertEqual(calls, [None, None, None])

    def test_backfill_loop_aborts_after_consecutive_errors(self) -> None:
        calls = 0
        sleeps: list[float] = []

        def fake_step(args, paths, database, mail_database, *, min_idle_seconds=None):
            nonlocal calls
            calls += 1
            return {
                "outcome": "error",
                "reason": "analysis_failed:RuntimeError",
                "last_outcome": None,
            }

        with patch(
            "feishu_archive.cli._run_insights_backfill_step", side_effect=fake_step
        ), patch("time.sleep", side_effect=lambda seconds: sleeps.append(seconds)):
            with self.assertRaises(SystemExit) as caught:
                _run_insights_backfill_loop(SimpleNamespace(scheduled=False), None, None, None)

        self.assertEqual(caught.exception.code, 1)
        self.assertEqual(calls, DEFAULT_INSIGHTS_BACKFILL_LOOP_MAX_CONSECUTIVE_ERRORS)
        self.assertEqual(
            sleeps,
            [DEFAULT_INSIGHTS_BACKFILL_LOOP_ERROR_SECONDS]
            * (DEFAULT_INSIGHTS_BACKFILL_LOOP_MAX_CONSECUTIVE_ERRORS - 1),
        )

    def test_mail_preflight_is_independent_of_archive_database(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "feishu_archive.cli.ArchiveDatabase"
        ) as archive_database:
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                main(["--archive-dir", temp, "mail-preflight"])

            archive_database.assert_not_called()
            self.assertFalse((Path(temp) / "archive.sqlite3").exists())
            self.assertTrue((Path(temp) / "mail.sqlite3").exists())
            secret = Path(temp) / "reader.secret"
            self.assertTrue(secret.exists())
            self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
            self.assertIn("schema/FTS", output.getvalue())

    def test_chat_command_does_not_initialize_mail_database(self) -> None:
        archive_database = MagicMock()
        with tempfile.TemporaryDirectory() as temp, patch(
            "feishu_archive.cli.ArchiveDatabase", return_value=archive_database
        ), patch("feishu_archive.cli.MailDatabase") as mail_database, patch(
            "feishu_archive.cli.seed_demo",
            return_value={"conversations": 0, "messages_written": 0, "attachments": 0},
        ):
            main(["--archive-dir", temp, "demo"])

        archive_database.initialize.assert_called_once_with()
        mail_database.assert_not_called()

    def test_serve_degrades_mail_directory_failure_without_stopping_archive(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "mail").write_text("not a directory", encoding="utf-8")
            error = io.StringIO()
            with patch("feishu_archive.cli.serve") as serve_reader, contextlib.redirect_stderr(
                error
            ):
                main(["--archive-dir", temp, "serve"])

            self.assertTrue((root / "archive.sqlite3").exists())
            kwargs = serve_reader.call_args.kwargs
            self.assertIsNone(kwargs["mail_database"])
            self.assertIsNotNone(kwargs["mail_session_manager"])
            self.assertIsNone(kwargs["mail_sync_controller"])
            self.assertIn("FileExistsError", kwargs["mail_unavailable_reason"])
            self.assertIn("聊天与知识库阅读仍可用", error.getvalue())
            schedule = kwargs["insights_schedule"]
            self.assertEqual(schedule["provider"], INSIGHTS_PROVIDER_QWEN214)
            self.assertEqual(schedule["model"], DEFAULT_QWEN214_MODEL)
            self.assertEqual(
                schedule["structured_output_version"],
                DEFAULT_QWEN214_STRUCTURED_OUTPUT_VERSION,
            )
            self.assertEqual(
                schedule["backfill"]["continue_minimum_idle_seconds"],
                DEFAULT_INSIGHTS_BACKFILL_MIN_IDLE_SECONDS,
            )

    def test_serve_schedule_keeps_legacy_vmlx_short_continuation_value(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "feishu_archive.cli.serve"
        ) as serve_reader:
            main(
                [
                    "--archive-dir",
                    temp,
                    "serve",
                    "--insights-provider",
                    INSIGHTS_PROVIDER_VMLX179,
                ]
            )
        schedule = serve_reader.call_args.kwargs["insights_schedule"]
        self.assertEqual(schedule["provider"], INSIGHTS_PROVIDER_VMLX179)
        self.assertEqual(
            schedule["structured_output_version"],
            DEFAULT_VMLX_STRUCTURED_OUTPUT_VERSION,
        )
        self.assertEqual(
            schedule["backfill"]["continue_minimum_idle_seconds"],
            DEFAULT_INSIGHTS_BACKFILL_CONTINUE_MIN_IDLE_SECONDS,
        )

    def test_serve_degrades_mail_database_initialization_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp, patch(
            "feishu_archive.cli.MailDatabase"
        ) as mail_database, patch("feishu_archive.cli.serve") as serve_reader:
            mail_database.return_value.initialize.side_effect = RuntimeError("schema failed")
            main(["--archive-dir", temp, "serve"])

        kwargs = serve_reader.call_args.kwargs
        self.assertIsNone(kwargs["mail_database"])
        self.assertIn("schema failed", kwargs["mail_unavailable_reason"])

    def test_serve_degrades_invalid_reader_secret(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "reader.secret").write_text("short\n", encoding="utf-8")
            with patch("feishu_archive.cli.serve") as serve_reader:
                main(["--archive-dir", temp, "serve"])

        kwargs = serve_reader.call_args.kwargs
        self.assertIsNone(kwargs["mail_session_manager"])
        self.assertIn("解锁密钥无效", kwargs["mail_unavailable_reason"])

    def test_sync_defaults_to_all_history(self) -> None:
        args = build_parser().parse_args(["sync", "--all-discovered"])
        self.assertTrue(args.all_discovered)
        self.assertIsNone(args.days)

    def test_attachment_resume_defaults_to_four_workers(self) -> None:
        args = build_parser().parse_args(["attachments"])
        self.assertEqual(args.workers, 4)

    def test_scheduled_sync_uses_two_day_overlap(self) -> None:
        args = build_parser().parse_args(["scheduled-sync"])
        self.assertEqual(args.days, 2)

    def test_insights_commands_default_to_secure_daily_model_route(self) -> None:
        args = build_parser().parse_args(["insights-run"])
        self.assertEqual(args.timezone, "Asia/Shanghai")
        self.assertEqual(args.host, "192.168.100.179")
        self.assertEqual(args.provider, INSIGHTS_PROVIDER_QWEN214)
        self.assertIsNone(args.model)
        self.assertIsNone(args.identity_file)
        self.assertIsNone(args.remote_port)
        self.assertFalse(args.no_activate)
        self.assertFalse(args.no_model)
        self.assertFalse(args.dry_run)
        _apply_insights_provider_args(args, lane="daily")
        self.assertEqual(args.model, DEFAULT_QWEN214_MODEL)
        self.assertEqual(args.structured_output_version, DEFAULT_QWEN214_STRUCTURED_OUTPUT_VERSION)
        self.assertEqual(args.local_port, DEFAULT_QWEN214_DAILY_LOCAL_PORT)
        self.assertEqual(args.remote_port, DEFAULT_QWEN214_REMOTE_PORT)
        backfill = build_parser().parse_args(["insights-backfill-step", "--scheduled"])
        self.assertEqual(backfill.timezone, "Asia/Shanghai")
        _apply_insights_provider_args(backfill, lane="backfill")
        self.assertEqual(backfill.provider, INSIGHTS_PROVIDER_QWEN214)
        self.assertEqual(backfill.model, DEFAULT_QWEN214_MODEL)
        self.assertEqual(backfill.remote_port, DEFAULT_QWEN214_REMOTE_PORT)
        self.assertEqual(backfill.local_port, DEFAULT_QWEN214_BACKFILL_LOCAL_PORT)
        self.assertEqual(backfill.minimum_idle_seconds, 60)
        self.assertEqual(backfill.maximum_step_seconds, 1800)
        self.assertEqual((backfill.start_hour, backfill.end_hour), (0, 24))
        self.assertTrue(backfill.scheduled)
        configure = build_parser().parse_args(
            ["insights-configure", "--bearer-token-stdin"]
        )
        self.assertTrue(configure.bearer_token_stdin)
        custom_identity = build_parser().parse_args(
            ["insights-run", "--identity-file", "/tmp/feishu-archive-key"]
        )
        self.assertEqual(custom_identity.identity_file, "/tmp/feishu-archive-key")

    def test_insights_route_and_model_options_cannot_be_repeated(self) -> None:
        for command, option, first, second in (
            ("insights-run", "--provider", "qwen214", "vmlx179"),
            ("insights-run", "--model", DEFAULT_QWEN214_MODEL, "other"),
            ("insights-run", "--host", "192.168.100.179", "192.168.100.180"),
            ("insights-run", "--user", "apple", "other"),
            ("insights-run", "--identity-file", "/tmp/key-a", "/tmp/key-b"),
            ("insights-backfill-step", "--local-port", "18138", "18139"),
        ):
            with self.subTest(command=command, option=option), self.assertRaises(SystemExit):
                build_parser().parse_args([command, option, first, option, second])

    def test_qwen_provider_rejects_model_remote_port_and_non_179_ssh_host(self) -> None:
        wrong_model = build_parser().parse_args(
            ["insights-run", "--model", "Qwen3.6-27B-FP8"]
        )
        with self.assertRaisesRegex(ValueError, "精确模型"):
            _apply_insights_provider_args(wrong_model, lane="daily")

        remote_override = build_parser().parse_args(
            ["insights-run", "--remote-port", "11435"]
        )
        with self.assertRaisesRegex(ValueError, "转发目标固定"):
            _apply_insights_provider_args(remote_override, lane="daily")

        wrong_host = build_parser().parse_args(
            ["insights-run", "--host", "192.168.100.180"]
        )
        with self.assertRaisesRegex(ValueError, "SSH 主机固定"):
            _apply_insights_provider_args(wrong_host, lane="daily")

        wrong_user = build_parser().parse_args(
            ["insights-run", "--user", "other"]
        )
        with self.assertRaisesRegex(ValueError, "SSH 用户固定"):
            _apply_insights_provider_args(wrong_user, lane="daily")

        wrong_host = build_parser().parse_args(["insights-run"])
        _apply_insights_provider_args(wrong_host, lane="daily")
        wrong_host.user = "other"
        with self.assertRaisesRegex(ValueError, "route or exact model"):
            _InsightsProviderSession(
                wrong_host, ArchivePaths(Path("/synthetic/not-used"))
            ).__enter__()

    def test_qwen_route_is_rejected_before_meeting_pre_sync(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            paths = ArchivePaths(Path(temp))
            paths.ensure()
            archive = ArchiveDatabase(paths.database)
            archive.initialize()
            error = io.StringIO()
            with patch(
                "feishu_archive.cli.sync_meeting_records"
            ) as meeting_sync, contextlib.redirect_stderr(error):
                with self.assertRaises(SystemExit) as raised:
                    main(
                        [
                            "--archive-dir",
                            temp,
                            "insights-run",
                            "--host",
                            "192.168.100.180",
                            "--dry-run",
                            "--no-model",
                        ]
                    )
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("SSH 主机固定", error.getvalue())
            meeting_sync.assert_not_called()

    def test_scheduled_insights_partial_exits_for_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            paths = ArchivePaths(Path(temp))
            paths.ensure()
            archive = ArchiveDatabase(paths.database)
            archive.initialize()
            output = io.StringIO()
            captured_options = []

            def fake_run(*args, **kwargs):
                captured_options.append(args[4])
                return {
                    "report_date": "2026-11-14",
                    "model_status": "partial",
                    "published": False,
                }

            with (
                patch(
                    "feishu_archive.cli.run_daily_insights",
                    side_effect=fake_run,
                ),
                contextlib.redirect_stdout(output),
                self.assertRaises(SystemExit) as raised,
            ):
                main(
                    [
                        "--archive-dir",
                        temp,
                        "insights-run",
                        "--date",
                        "2026-11-14",
                        "--scheduled",
                        "--dry-run",
                        "--no-model",
                        "--no-activate",
                    ]
                )

        self.assertEqual(raised.exception.code, 75)
        self.assertEqual(json.loads(output.getvalue())["outcome"], "partial")
        self.assertEqual(len(captured_options), 1)
        self.assertFalse(captured_options[0].activate)
        self.assertEqual(captured_options[0].provider, INSIGHTS_PROVIDER_QWEN214)
        self.assertEqual(captured_options[0].model, DEFAULT_QWEN214_MODEL)

    def test_daily_default_uses_previous_shanghai_day_at_0430(self) -> None:
        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                instant = datetime(2026, 8, 25, 20, 30, tzinfo=timezone.utc)
                return instant.astimezone(tz)

        with patch("feishu_archive.cli.datetime", FixedDateTime):
            self.assertEqual(DEFAULT_INSIGHTS_TIMEZONE, "Asia/Shanghai")
            self.assertEqual(_yesterday(DEFAULT_INSIGHTS_TIMEZONE), "2026-08-25")
            self.assertEqual(_yesterday("Europe/Amsterdam"), "2026-08-24")

    def test_wiki_rebuild_can_force_local_rendering(self) -> None:
        args = build_parser().parse_args(["wiki-rebuild", "--force"])
        self.assertEqual(args.command, "wiki-rebuild")
        self.assertTrue(args.force)

    def test_mail_lane_has_independent_sync_and_reader_commands(self) -> None:
        sync_args = build_parser().parse_args(["mail-sync"])
        self.assertIsNone(sync_args.days)
        self.assertEqual(sync_args.max_pages, 5000)
        self.assertEqual(sync_args.max_mail_gib, DEFAULT_MAX_MAIL_BYTES / 1024**3)
        self.assertEqual(
            sync_args.max_attachment_mib,
            DEFAULT_MAX_MAIL_ATTACHMENT_BYTES / 1024**2,
        )
        self.assertEqual(sync_args.max_mail_gib, 10)
        self.assertEqual(sync_args.max_attachment_mib, 1024)
        self.assertIsNone(sync_args.folder)
        self.assertFalse(sync_args.skip_attachments)
        bounded_args = build_parser().parse_args(["mail-sync", "--days", "30"])
        self.assertEqual(bounded_args.days, 30)
        scoped_args = build_parser().parse_args(
            ["mail-sync", "--folder", "DRAFT", "--folder", "7421369296749756417"]
        )
        self.assertEqual(scoped_args.folder, ["DRAFT", "7421369296749756417"])
        scheduled_args = build_parser().parse_args(["mail-scheduled-sync"])
        self.assertEqual(scheduled_args.days, 2)
        self.assertEqual(scheduled_args.max_mail_gib, 10)
        self.assertEqual(scheduled_args.max_attachment_mib, 1024)
        reader_args = build_parser().parse_args(["mail-reader-url", "--open"])
        self.assertTrue(reader_args.open)
        permanent_args = build_parser().parse_args(["mail-reader-url", "--permanent"])
        self.assertTrue(permanent_args.permanent)
        self.assertFalse(permanent_args.lock)
        lock_args = build_parser().parse_args(["mail-reader-url", "--lock"])
        self.assertTrue(lock_args.lock)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            build_parser().parse_args(
                ["mail-reader-url", "--permanent", "--lock"]
            )

    def test_scheduled_mail_sync_expands_only_content_recovery_window(self) -> None:
        recovery = {
            "content": {
                "requires_full_history": False,
                "recommended_days": 45,
            },
            "attachments": {"recommended_days": 365},
        }
        completed = {
            "folders_seen": 1,
            "messages_seen": 2,
            "messages_written": 2,
            "attachments_downloaded": 0,
            "status": "success",
        }
        with tempfile.TemporaryDirectory() as temp:
            with (
                patch(
                    "feishu_archive.cli._mail_oauth_readiness",
                    return_value=(True, "ready"),
                ),
                patch(
                    "feishu_archive.cli.MailDatabase.recovery_plan",
                    return_value=recovery,
                ),
                patch(
                    "feishu_archive.cli.run_mail_sync_cycle",
                    return_value=completed,
                ) as run_sync,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                main(["--archive-dir", temp, "mail-scheduled-sync", "--days", "2"])

        self.assertEqual(run_sync.call_args.kwargs["days"], 45)

    def test_scheduled_mail_sync_uses_full_history_without_content_watermark(self) -> None:
        recovery = {
            "content": {
                "requires_full_history": True,
                "recommended_days": None,
            },
            "attachments": {"recommended_days": 365},
        }
        completed = {
            "folders_seen": 1,
            "messages_seen": 2,
            "messages_written": 2,
            "attachments_downloaded": 0,
            "status": "success",
        }
        with tempfile.TemporaryDirectory() as temp:
            with (
                patch(
                    "feishu_archive.cli._mail_oauth_readiness",
                    return_value=(True, "ready"),
                ),
                patch(
                    "feishu_archive.cli.MailDatabase.recovery_plan",
                    return_value=recovery,
                ),
                patch(
                    "feishu_archive.cli.run_mail_sync_cycle",
                    return_value=completed,
                ) as run_sync,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                main(["--archive-dir", temp, "mail-scheduled-sync", "--days", "2"])

        self.assertIsNone(run_sync.call_args.kwargs["days"])

    def test_mail_reader_permanent_unlock_and_relock(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            output = io.StringIO()
            with patch("feishu_archive.cli.webbrowser.open") as opener, contextlib.redirect_stdout(
                output
            ):
                main(
                    [
                        "--archive-dir",
                        temp,
                        "mail-reader-url",
                        "--permanent",
                        "--open",
                    ]
                )

            marker = root / "mail-reader.always-unlocked"
            secret = root / "reader.secret"
            self.assertTrue(marker.is_file())
            self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
            self.assertTrue(secret.is_file())
            opened_url = opener.call_args.args[0]
            self.assertEqual(opened_url, "http://127.0.0.1:8765/?mode=mail")
            self.assertNotIn("#", output.getvalue())
            self.assertNotIn(secret.read_text(encoding="utf-8").strip(), output.getvalue())

            with patch("feishu_archive.cli.serve") as serve_reader:
                main(["--archive-dir", temp, "serve"])
            deployed_manager = serve_reader.call_args.kwargs["mail_session_manager"]
            self.assertIsNotNone(deployed_manager)
            self.assertTrue(deployed_manager.allows_request(None))

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                main(["--archive-dir", temp, "mail-reader-url", "--lock"])
            self.assertFalse(marker.exists())
            self.assertTrue(secret.is_file())
            self.assertTrue((root / "mail-reader.policy-generation").is_file())
            self.assertIn("已恢复短期会话锁定", output.getvalue())

    def test_mail_reader_lock_rejects_open_without_changing_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            main(["--archive-dir", temp, "mail-reader-url", "--permanent"])
            marker = Path(temp) / "mail-reader.always-unlocked"
            self.assertTrue(marker.exists())
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as context:
                main(
                    [
                        "--archive-dir",
                        temp,
                        "mail-reader-url",
                        "--lock",
                        "--open",
                    ]
                )
            self.assertEqual(context.exception.code, 2)
            self.assertTrue(marker.exists())

    def test_invalid_reader_secret_does_not_enable_permanent_access(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "reader.secret").write_text("short\n", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as context:
                main(
                    [
                        "--archive-dir",
                        temp,
                        "mail-reader-url",
                        "--permanent",
                    ]
                )
            self.assertEqual(context.exception.code, 2)
            self.assertFalse((root / "mail-reader.always-unlocked").exists())

    def test_nonloopback_permanent_unlock_does_not_create_policy(self) -> None:
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as context:
                main(
                    [
                        "--archive-dir",
                        temp,
                        "mail-reader-url",
                        "--host",
                        "0.0.0.0",
                        "--permanent",
                    ]
                )
            self.assertEqual(context.exception.code, 2)
            self.assertFalse((Path(temp) / "mail-reader.always-unlocked").exists())

    def test_misresolved_localhost_does_not_create_permanent_policy(self) -> None:
        external_resolution = [
            (2, 1, 6, "", ("192.0.2.10", 0)),
        ]
        with tempfile.TemporaryDirectory() as temp, patch(
            "feishu_archive.web.socket.getaddrinfo",
            return_value=external_resolution,
        ), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as context:
                main(
                    [
                        "--archive-dir",
                        temp,
                        "mail-reader-url",
                        "--host",
                        "localhost",
                        "--permanent",
                    ]
                )
            self.assertEqual(context.exception.code, 2)
            self.assertFalse((Path(temp) / "mail-reader.always-unlocked").exists())

    def test_app_config_reads_credentials_from_keychain(self) -> None:
        store = MemoryTokenStore()
        store.set("app_id", "cli_keychain")
        store.set("cli_keychain:app_secret", "keychain-secret")

        with patch.dict(os.environ, {}, clear=True):
            config = _app_config(8877, store)

        self.assertEqual(config.app_id, "cli_keychain")
        self.assertEqual(config.app_secret, "keychain-secret")
        self.assertEqual(config.redirect_uri, "http://127.0.0.1:8877/oauth/callback")

    def test_environment_credentials_take_priority(self) -> None:
        store = MemoryTokenStore()
        store.set("app_id", "cli_keychain")
        store.set("cli_env:app_secret", "stored-secret")

        with patch.dict(
            os.environ,
            {"FEISHU_APP_ID": "cli_env", "FEISHU_APP_SECRET": "env-secret"},
            clear=True,
        ):
            config = _app_config(store=store)

        self.assertEqual(config.app_id, "cli_env")
        self.assertEqual(config.app_secret, "env-secret")

    def test_mail_app_can_be_separate_or_reuse_main_app_without_dropping_scopes(self) -> None:
        store = MemoryTokenStore()
        store.set("mail_app_id", "cli_mail")
        store.set("cli_mail:app_secret", "mail-secret")
        with patch.dict(os.environ, {}, clear=True):
            dedicated = _mail_app_config(8877, store)
        self.assertEqual(dedicated.app_id, "cli_mail")
        self.assertEqual(dedicated.scopes, MAIL_SCOPES)

        shared_store = MemoryTokenStore()
        shared_store.set("app_id", "cli_shared")
        shared_store.set("cli_shared:app_secret", "shared-secret")
        with patch.dict(os.environ, {}, clear=True):
            shared = _mail_app_config(8877, shared_store)
        self.assertEqual(shared.app_id, "cli_shared")
        self.assertEqual(set(shared.scopes), set(DEFAULT_SCOPES) | set(MAIL_SCOPES))

    def test_scheduled_mail_sync_requires_refresh_token_and_all_read_scopes(self) -> None:
        store = MemoryTokenStore()
        store.set("mail_app_id", "cli_mail")
        store.set("cli_mail:app_secret", "mail-secret")
        with patch.dict(os.environ, {}, clear=True):
            ready, detail = _mail_oauth_readiness(store)
        self.assertFalse(ready)
        self.assertIn("mail-auth", detail)

        store.set("cli_mail:mail:refresh_token", "refresh")
        store.set("cli_mail:mail:scope", " ".join(set(MAIL_SCOPES) - {"offline_access"}))
        with patch.dict(os.environ, {}, clear=True):
            ready, detail = _mail_oauth_readiness(store)
        self.assertTrue(ready)
        self.assertIn("cli_mail", detail)

    def test_mail_client_factory_always_uses_mail_token_namespace(self) -> None:
        store = MemoryTokenStore()
        store.set("app_id", "cli_shared")
        store.set("cli_shared:app_secret", "shared-secret")

        with patch.dict(os.environ, {}, clear=True), patch(
            "feishu_archive.cli.KeychainStore", return_value=store
        ):
            client = _mail_client()

        self.assertEqual(client.token_namespace, MAIL_TOKEN_NAMESPACE)
        self.assertEqual(client.account("refresh_token"), "cli_shared:mail:refresh_token")

        default_client = _client(store=store)
        self.assertEqual(default_client.config.app_id, client.config.app_id)
        self.assertEqual(default_client.account("refresh_token"), "cli_shared:refresh_token")
        self.assertIsNone(store.get("cli_shared:refresh_token"))


if __name__ == "__main__":
    unittest.main()
