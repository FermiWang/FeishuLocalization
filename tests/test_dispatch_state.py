from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from feishu_archive.config import DEFAULT_QWEN214_MODEL
from feishu_archive.dispatch_state import DispatchClient, DispatchPending, has_unsettled
from feishu_archive.inference_api import APIError, PRINCIPAL
from feishu_archive.insights import MAP_SYSTEM_PROMPT, REDUCE_SYSTEM_PROMPT, _chat_json_with_token_retry
from feishu_archive.vmlx import VMLXResponseError


def messages(prompt=MAP_SYSTEM_PROMPT):
    return [{"role": "system", "content": prompt}, {"role": "user", "content": "模拟分片"}]


def sha(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def output(content='{"ok":true}', finish="stop"):
    return {"model": DEFAULT_QWEN214_MODEL,
            "choices": [{"finish_reason": finish, "message": {"content": content}}]}


class Queue:
    """Synthetic coordinator. It accepts only identical replays of the same key."""

    def __init__(self):
        self.jobs = {}
        self.sent = []
        self.calls = []
        self.job = {}
        self.result_value = output()
        self.drop_ack = False

    def submit(self, key, envelope):
        self.sent.append((key, envelope))
        if key in self.jobs:
            original, job_id = self.jobs[key]
            if original != envelope:
                raise APIError(409, "idempotency_key_conflict")
        else:
            job_id = f"{len(self.jobs) + 1:032x}"
            self.jobs[key] = (envelope, job_id)
            self.job = dict(job_id=job_id, principal=PRINCIPAL, model=DEFAULT_QWEN214_MODEL,
                            backend=None, state="queued", current_attempt=None, esg_eligible=False,
                            original_sha256=sha(envelope["request"]))
        if self.drop_ack:
            raise APIError(0, "inference_transport_error")
        return {"job_id": job_id, "created": True, "state": "queued"}

    def get(self, job_id):
        self.calls.append(("get", job_id))
        return self.job.copy()

    def result(self, job_id):
        self.calls.append(("result", job_id))
        return self.result_value


class DispatchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "outbox.sqlite3"
        self.api = Queue()

    def client(self, run=42, **kw):
        client = DispatchClient(self.path, self.api, **kw)
        client.bind_run(run)
        return client

    def pending(self, fn, reason=None):
        with self.assertRaises(DispatchPending) as ctx:
            fn()
        if reason:
            self.assertEqual(ctx.exception.reason, reason)
        self.assertGreater(ctx.exception.retry_after, 0)
        return ctx.exception

    def submit(self, client=None, **kw):
        c = client or self.client(**kw)
        self.pending(lambda: c.chat_json(messages()), "dispatch_queued")
        self.assertEqual(c.pending_run(), 42)

    def complete(self):
        self.api.job.update(state="succeeded", current_attempt="attempt", backend="214")
        c = self.client()
        c.reconcile()
        self.assertIsNone(c.pending_run())
        return c

    def test_read_only_guard_does_not_create_files(self):
        self.assertFalse(has_unsettled(self.path))
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b"not a database")
        self.assertTrue(has_unsettled(self.path))

    def test_receipt_restart_owner_and_cache(self):
        self.submit()
        self.assertTrue(has_unsettled(self.path))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        key, envelope = self.api.sent[0]
        self.assertEqual(envelope["stage"], "daily_map")
        self.assertEqual(envelope["path"], "/v1/chat/completions")
        self.assertEqual(envelope["execution_timeout_seconds"], 3600)
        self.assertEqual(envelope["request"], {
            "messages": messages(), "model": DEFAULT_QWEN214_MODEL, "max_tokens": 2048,
            "temperature": 0.1, "response_format": {"type": "json_object"},
            "n": 1, "stream": False, "reasoning_effort": "none", "thinking_token_budget": 0,
            "include_reasoning": False, "chat_template_kwargs": {"enable_thinking": False},
        })
        for state in ("queued", "reserved", "dispatching", "running", "result_staged"):
            self.api.job["state"] = state
            self.pending(self.client().reconcile)
            self.pending(lambda: self.client(run=71, lane="backfill").chat_json(messages()))
            self.assertTrue(has_unsettled(self.path))
        self.complete()
        self.assertFalse(has_unsettled(self.path))
        self.assertEqual(self.client().chat_json(messages()), {"ok": True})
        self.assertEqual(len(self.api.sent), 1)
        self.assertEqual([a for a, _ in self.api.calls].count("result"), 1)
        with closing(sqlite3.connect(self.path)) as con:
            row = con.execute("SELECT * FROM dispatch_requests")
            data = dict(zip([x[0] for x in row.description], row.fetchone()))
        self.assertEqual(data["idem_key"], key)
        self.assertEqual(json.loads(data["receipt_json"])["job_id"], self.api.job["job_id"])
        self.assertEqual(json.loads(data["status_json"]), self.api.job)
        self.assertEqual(json.loads(data["response_json"]), self.api.result_value)
        self.assertEqual(data["response_sha256"], sha(self.api.result_value))

    def test_replay_preserves_key_deadline_and_original_body_after_lost_ack(self):
        self.api.drop_ack = True
        self.pending(lambda: self.client().chat_json(messages()), "dispatch_reconcile")
        self.api.drop_ack = False
        deadline = self.api.sent[0][1]["dispatch_before"]
        with patch("feishu_archive.dispatch_state.time.time", return_value=deadline + 100):
            self.pending(self.client(lane="backfill").reconcile, "dispatch_queued")
        self.assertEqual(len(self.api.sent), 2)
        self.assertEqual(*self.api.sent)
        self.assertEqual(len(self.api.jobs), 1)
        self.assertEqual(self.complete().chat_json(messages()), {"ok": True})

    def test_unacknowledged_after_long_sleep_does_not_resubmit(self):
        self.api.drop_ack = True
        self.pending(lambda: self.client().chat_json(messages()), "dispatch_reconcile")
        deadline = self.api.sent[0][1]["dispatch_before"]
        with patch("feishu_archive.dispatch_state.time.time", return_value=deadline + 86400):
            self.pending(self.client().reconcile, "dispatch_review")
        self.assertEqual(len(self.api.sent), 1)
        self.assertTrue(has_unsettled(self.path))

    def test_process_exit_between_remote_acceptance_and_receipt_commit(self):
        # Simulate a peer that has durably accepted the job before the worker
        # dies. The stdout pipe is the synthetic coordinator's receipt log.
        child = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from feishu_archive.dispatch_state import DispatchClient
class Peer:
    def submit(self, key, envelope):
        print(json.dumps([key, envelope]), flush=True)
        os._exit(73)
client = DispatchClient(Path(sys.argv[2]), Peer())
client.bind_run(42)
client.chat_json(json.loads(sys.stdin.read()))
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", child, str(Path(__file__).resolve().parents[1] / "src"),
             str(self.path)],
            input=json.dumps(messages()), capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 73, result.stderr)
        key, envelope = json.loads(result.stdout)
        self.assertTrue(has_unsettled(self.path))
        self.api.submit(key, envelope)
        recovered = self.client(run=73, lane="catchup")
        self.assertEqual(recovered.pending_run(), 42)
        self.pending(recovered.reconcile, "dispatch_queued")
        self.assertEqual(*self.api.sent)
        self.assertEqual(len(self.api.jobs), 1)
        self.complete()
        self.assertEqual(self.client().chat_json(messages()), {"ok": True})

    def test_confirmed_running_job_cannot_be_retried_as_never_dispatched(self):
        self.submit()
        self.api.job.update(state="running", current_attempt="a", backend="214")
        self.pending(self.client().reconcile)
        self.api.job.update(state="expired", current_attempt=None, backend=None)
        self.pending(self.client().reconcile, "dispatch_review")
        self.assertTrue(has_unsettled(self.path))

    def test_tampered_prepared_envelope_never_reaches_peer(self):
        self.api.drop_ack = True
        self.pending(lambda: self.client().chat_json(messages()))
        with closing(sqlite3.connect(self.path)) as con:
            con.execute("UPDATE dispatch_requests SET envelope_json='{}'")
            con.commit()
        self.pending(self.client().reconcile, "dispatch_review")
        self.assertEqual(len(self.api.sent), 1)

    def test_tampered_local_result_is_not_returned_or_resubmitted(self):
        self.submit()
        self.complete()
        with closing(sqlite3.connect(self.path)) as con:
            con.execute("UPDATE dispatch_requests SET response_json='{}'")
            con.commit()
        self.pending(lambda: self.client().chat_json(messages()), "dispatch_review")
        self.assertTrue(has_unsettled(self.path))
        self.assertEqual(len(self.api.sent), 1)

    def test_sqlite_failure_after_acceptance_remains_recoverable(self):
        c = self.client()
        with patch.object(c, "_update", side_effect=sqlite3.OperationalError("disk full")):
            self.pending(lambda: c.chat_json(messages()), "dispatch_reconcile")
        self.assertTrue(has_unsettled(self.path))
        self.pending(self.client().reconcile, "dispatch_queued")
        self.assertEqual(*self.api.sent)
        self.assertEqual(len(self.api.jobs), 1)
        self.assertTrue(self.complete().chat_json(messages())["ok"])

    def test_unique_index_prevents_concurrent_cross_lane_submissions(self):
        gate = threading.Barrier(2, timeout=10)
        clients = (self.client(run=41, before_submit=gate.wait),
                   self.client(run=42, lane="catchup", before_submit=gate.wait))

        def send(client):
            return self.pending(lambda: client.chat_json(messages())).reason

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(list(pool.map(send, clients)), ["dispatch_queued", "dispatch_reconcile"])
        self.assertEqual(len(self.api.sent), 1)
        self.assertIn(self.client().pending_run(), (41, 42))

    def test_lane_specific_queue_deadlines(self):
        for lane, seconds in (("daily", 1800), ("refresh", 1800), ("catchup", 1200), ("backfill", 120)):
            with self.subTest(lane=lane):
                self.path = self.path.with_name(lane + ".sqlite")
                with patch("feishu_archive.dispatch_state.time.time", return_value=1000):
                    self.submit(lane=lane)
                self.assertEqual(self.api.sent[-1][1]["dispatch_before"], 1000 + seconds)

    def test_uncertain_receipt_backoff_is_bounded_and_does_not_free_slot(self):
        self.api.drop_ack = True
        self.pending(lambda: self.client().chat_json(messages()), "dispatch_reconcile")
        for _ in range(4):
            self.pending(self.client().reconcile, "dispatch_reconcile")
        self.pending(self.client().reconcile, "dispatch_review")
        self.pending(self.client().reconcile, "dispatch_review")
        self.assertEqual(len(self.api.jobs), 1)
        self.assertEqual(len(self.api.sent), 6)
        self.assertTrue(has_unsettled(self.path))

    def test_callback_blocks_before_preparation_only(self):
        gate = Mock(side_effect=DispatchPending("maintenance", 60))
        self.pending(lambda: self.client(before_submit=gate).chat_json(messages()), "maintenance")
        self.assertFalse(has_unsettled(self.path))
        self.assertEqual(self.api.sent, [])
        self.submit()
        self.pending(self.client(before_submit=gate).reconcile, "dispatch_queued")
        self.complete()
        self.assertTrue(self.client(before_submit=gate).chat_json(messages())["ok"])
        self.assertEqual(gate.call_count, 1)

    def test_single_submission_per_pass_even_if_finished_and_another_run_bound(self):
        c = self.client()
        self.submit(c)
        self.api.job.update(state="succeeded", backend="214", current_attempt="a")
        c.reconcile()
        c.bind_run(43)
        self.pending(lambda: c.chat_json(messages()))
        self.assertFalse(has_unsettled(self.path))
        self.assertEqual(len(self.api.sent), 1)

    def test_equal_content_in_distinct_chunks_must_not_collapse(self):
        c = self.client()
        c.bind_call("map:1")
        self.submit(c)
        c = self.complete()
        c.bind_call("map:1")
        self.assertTrue(c.chat_json(messages())["ok"])
        c.bind_call("map:2")
        self.submit(c)
        self.assertEqual(len(self.api.jobs), 2)

    def test_reduce_and_larger_token_retry_have_distinct_keys(self):
        def compute():
            return _chat_json_with_token_retry(self.client(), messages(REDUCE_SYSTEM_PROMPT),
                                               max_tokens=4096, temperature=0.1)
        self.pending(compute)
        self.api.result_value = output("", "length")
        self.complete()
        self.pending(compute)
        self.assertEqual(len(self.api.jobs), 2)
        self.assertEqual([e["request"]["max_tokens"] for _, e in self.api.sent], [4096, 16384])
        self.assertTrue(all(e["stage"] == "daily_reduce" for _, e in self.api.sent))
        self.api.result_value = output()
        self.complete()
        self.assertEqual(compute(), {"ok": True})

    def test_refusal_does_not_trigger_second_attempt(self):
        self.submit()
        self.api.result_value["choices"][0]["message"]["refusal"] = "refused"
        c = self.complete()
        with self.assertRaises(VMLXResponseError):
            c.chat_json(messages())
        self.assertEqual(len(self.api.sent), 1)

    def test_long_outage_after_receipt_recovers_by_get_only(self):
        self.submit()
        with patch.object(self.api, "get", side_effect=APIError(503, "unavailable")):
            for _ in range(10):
                self.pending(self.client().reconcile, "dispatch_reconcile")
        self.api.job.update(state="succeeded", current_attempt="attempt", backend="214")
        with patch.object(self.api, "result", side_effect=OSError()):
            for _ in range(10):
                self.pending(self.client().reconcile, "dispatch_reconcile")
        self.assertEqual(self.complete().chat_json(messages()), {"ok": True})
        self.assertEqual(len(self.api.sent), 1)

    def test_unresolved_get_and_result_do_not_resubmit(self):
        self.submit()
        for state in ("cancel_requested", "result_unknown"):
            self.api.job["state"] = state
            self.pending(self.client().reconcile)
        self.api.job.update(state="succeeded", backend="214", current_attempt="attempt")
        with patch.object(self.api, "result", side_effect=APIError(202, "result_not_ready")):
            self.pending(self.client().reconcile, "dispatch_reconcile")
        self.assertTrue(has_unsettled(self.path))
        self.complete()
        self.assertEqual(len(self.api.sent), 1)

    def test_expired_never_sent_is_bounded(self):
        for n in range(3):
            self.submit()
            self.api.job["state"] = "expired"
            if n < 2:
                self.client().reconcile()
                self.assertFalse(has_unsettled(self.path))
        self.pending(self.client().reconcile, "dispatch_review")
        self.pending(lambda: self.client().chat_json(messages()), "dispatch_review")
        self.assertEqual(len(self.api.jobs), 3)
        self.assertTrue(has_unsettled(self.path))

    def test_expired_or_failed_after_dispatch_keeps_slot(self):
        for state in ("failed", "expired", "interrupted", "cancelled"):
            with self.subTest(state=state):
                self.path = self.path.with_name(state + ".sqlite")
                self.submit()
                self.api.job.update(current_attempt="a", state=state, backend="214")
                self.pending(self.client().reconcile, "dispatch_review")
                self.assertTrue(has_unsettled(self.path))

    def test_mismatches_pause_without_fetching_untrusted_result(self):
        for name, value in (("backend", "179"), ("job_id", "wrong"), ("esg_eligible", True),
                            ("principal", "other"), ("model", "other"), ("original_sha256", "a")):
            with self.subTest(field=name):
                self.path = self.path.with_name(name + ".sqlite")
                self.submit()
                self.api.job.update(state="succeeded", backend="214", current_attempt="a")
                self.api.job[name] = value
                self.pending(self.client().reconcile, "dispatch_review")
                self.assertTrue(has_unsettled(self.path))
        self.assertFalse(any(kind == "result" for kind, _ in self.api.calls))

    def test_bad_status_is_not_a_retryable_model_failure(self):
        for code in (401, 403, 404, 409, 410):
            with self.subTest(code=code):
                self.path = self.path.with_name(str(code) + ".sqlite")
                self.submit()
                with patch.object(self.api, "get", side_effect=APIError(code, "synthetic")):
                    self.pending(self.client().reconcile, "dispatch_review")
                self.pending(self.client().reconcile, "dispatch_review")
                self.assertTrue(has_unsettled(self.path))


if __name__ == "__main__":
    unittest.main()
