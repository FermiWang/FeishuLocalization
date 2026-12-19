from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import unittest
from unittest.mock import Mock, patch

from feishu_archive import inference_api as api
from feishu_archive.config import DEFAULT_QWEN214_MODEL
from feishu_archive.keychain import KeychainError


TOKEN = "synthetic_token_" * 3
JOB = "abcd0123" * 4
REQUEST = {"model": DEFAULT_QWEN214_MODEL, "messages": [{"role": "user", "content": "例"}]}
ENVELOPE = {"request": REQUEST, "stage": "feishu_insights_daily_v2", "dispatch_before": 100}
STATUS = {"maintenance_paused": False, "backends": [{"id": "214"}], "jobs": []}
RECEIPT = {"job_id": JOB, "state": "queued", "created": True, "accepted_at": 10}
JOB_DATA = {
    "job_id": JOB, "state": "succeeded", "principal": api.PRINCIPAL,
    "backend": "214", "model": DEFAULT_QWEN214_MODEL, "esg_eligible": False,
}
RESULT = {
    "model": DEFAULT_QWEN214_MODEL,
    "choices": [{"message": {"content": "样例"}, "finish_reason": "stop"}],
    "id": "model-generated-not-the-job-id",
}
DIGEST = hashlib.sha256(
    json.dumps(RESULT, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
).hexdigest()


class MemorySocket:
    """Exercise HTTPConnection + HTTPResponse even on hosts that disallow bind()."""

    def __init__(self, owner):
        self.owner = owner
        self.sent = bytearray()

    def settimeout(self, seconds):
        self.owner.assertGreater(seconds, 0)

    def connect(self, path):
        self.owner.assertEqual(path, str(self.owner.path))

    def sendall(self, data):
        self.sent.extend(data)

    def makefile(self, mode):
        self.owner.assertEqual(mode, "rb")
        request = io.BytesIO(self.sent)
        method, path, _ = request.readline().decode("ascii").split()
        headers = http.client.parse_headers(request)
        self.owner.requests.append((method, path, headers, request.read()))
        status, data, headers = self.owner.replies.pop(0)
        # Deliberately different from sorted UTF-8 canonical JSON.
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        lines = [f"HTTP/1.1 {status} Response", "Connection: close"]
        lines.extend(f"{k}: {v}" for k, v in headers)
        if not any(k.lower() == "content-length" for k, _ in headers):
            lines.append(f"Content-Length: {len(raw)}")
        return io.BytesIO(("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + raw)

    def close(self):
        pass


class InferenceAPITests(unittest.TestCase):
    def setUp(self):
        self.path = Path("/mock/inference.sock")
        self.requests = []
        self.replies = []

        def socket_factory(family, kind):
            self.assertEqual((family, kind), (socket.AF_UNIX, socket.SOCK_STREAM))
            return MemorySocket(self)

        self.enterContext(patch.object(socket, "socket", side_effect=socket_factory))
        self.client = api.InferenceAPI(self.path, TOKEN)

    def respond(self, status, data, *headers):
        self.replies.append((status, data, headers))

    def test_authenticated_round_trip_with_canonical_result(self):
        self.respond(200, STATUS)
        self.respond(202, RECEIPT)
        self.respond(202, dict(RECEIPT, created=False))
        self.respond(200, JOB_DATA)
        self.respond(200, RESULT, ("X-Inference-Job-ID", JOB),
                     ("X-Inference-Result-SHA256", DIGEST))
        with patch.dict(os.environ, {"HTTP_PROXY": "http://invalid.local"}), patch(
            "socket.create_connection", side_effect=AssertionError("TCP connection")
        ):
            self.assertEqual(self.client.status(), STATUS)
            self.assertEqual(self.client.submit("archive:001", ENVELOPE), RECEIPT)
            self.assertFalse(self.client.submit("archive:001", ENVELOPE)["created"])
            self.assertEqual(self.client.get(JOB), JOB_DATA)
            self.assertEqual(self.client.result(JOB), RESULT)
        calls = self.requests
        self.assertEqual([(m, p) for m, p, *_ in calls], [
            ("GET", "/v1/inference/status"),
            ("POST", "/v1/inference/jobs"), ("POST", "/v1/inference/jobs"),
            ("GET", f"/v1/inference/jobs/{JOB}"), ("GET", f"/v1/inference/jobs/{JOB}/result"),
        ])
        self.assertTrue(all(headers["Authorization"] == "Bearer " + TOKEN for _, _, headers, _ in calls))
        self.assertEqual(calls[1][2]["Idempotency-Key"], "archive:001")
        self.assertEqual(json.loads(calls[1][3]), ENVELOPE)
        self.assertEqual(calls[1][3], calls[2][3])

    def test_result_requires_job_id_and_digest_exactly_once(self):
        job = ("X-Inference-Job-ID", JOB)
        digest = ("X-Inference-Result-SHA256", DIGEST)
        for headers in [
            [job], [digest], [job, job, digest], [job, digest, digest],
            [job, (digest[0], "a" * 64)], [(job[0], "a" * 32), digest],
        ]:
            with self.subTest(headers=headers):
                self.respond(200, RESULT, *headers)
                with self.assertRaises(api.APIError):
                    self.client.result(JOB)
        self.respond(200, dict(RESULT, choices=[]), job, digest)
        with self.assertRaisesRegex(api.APIError, "digest_mismatch"):
            self.client.result(JOB)

    def test_error_mapping_without_sensitive_values_or_redirect(self):
        for status, data, code in [
            (202, {"ready": False}, "result_not_ready"),
            (409, {"error": {"code": "idempotency_key_conflict"}}, "idempotency_key_conflict"),
            (410, {"error": {"code": "result_retention_expired"}}, "result_retention_expired"),
            (503, {"error": {"code": TOKEN}}, "inference_http_error"),
            (401, TOKEN.encode(), "invalid_inference_response"),
            (307, {}, "redirect_forbidden"),
        ]:
            self.respond(status, data, ("Location", "http://invalid.local/"))
            with self.assertRaises(api.APIError) as error:
                self.client.result(JOB)
            self.assertEqual((error.exception.status, error.exception.code), (status, code))
            self.assertNotIn(TOKEN, str(error.exception))
        self.assertEqual(len(self.requests), 6)

    def test_prohibit_wrong_route_identity_and_corrupt_responses(self):
        for changes in [
            {"backend": "179"}, {"model": "auto"}, {"principal": "unknown"},
            {"esg_eligible": True}, {"job_id": "b" * 32}, {"state": "invented"},
        ]:
            self.respond(200, dict(JOB_DATA, **changes))
            with self.assertRaises(api.APIError):
                self.client.get(JOB)
        self.respond(200, dict(STATUS, jobs=[{"principal": "unrelated"}]))
        with self.assertRaisesRegex(api.APIError, "identity_mismatch"):
            self.client.status()
        for body in [b'{"a":1,"a":2}', b'{"a":NaN}', b'[]', b'\xff']:
            self.respond(202, body)
            with self.assertRaisesRegex(api.APIError, "invalid_inference_response"):
                self.client.submit("key", ENVELOPE)
        self.respond(200, STATUS, ("Content-Length", str(api._MAX_RESPONSE + 1)))
        with self.assertRaisesRegex(api.APIError, "oversized_response"):
            self.client.status()
        self.respond(200, STATUS, ("Content-Length", "1024"))
        with self.assertRaisesRegex(api.APIError, "truncated_response"):
            self.client.status()

    def test_invalid_inputs_never_reach_tunnel(self):
        for changes in [
            {"model": "auto"}, {"stream": True}, {"n": 2}, {"best_of": 3},
            {"temperature": float("nan")},
        ]:
            with self.assertRaises(api.APIError):
                self.client.submit("key", {"request": dict(REQUEST, **changes)})
        for invalid in ["", "../path", "id\r\nHeader: value", "x" * 201]:
            with self.assertRaises(api.APIError):
                self.client.get(invalid)
        for key in ["", "key\n", "k" * 201]:
            with self.assertRaises(api.APIError):
                self.client.submit(key, ENVELOPE)
        self.assertEqual(self.requests, [])

    def test_ssh_unavailable_is_transport_error(self):
        with patch.object(api._SocketHTTP, "connect", side_effect=TimeoutError(TOKEN)):
            with self.assertRaises(api.APIError) as error:
                self.client.status()
            self.assertEqual(error.exception.status, 0)
            self.assertNotIn(TOKEN, str(error.exception))
        with patch.object(api._SocketHTTP, "connect", side_effect=http.client.HTTPException(TOKEN)):
            with self.assertRaisesRegex(api.APIError, "inference_transport_error"):
                self.client.status()


class OpenAPITests(unittest.TestCase):
    def test_missing_keychain_never_falls_back(self):
        with patch.object(api, "_tunnel") as tunnel, patch.object(
            api.KeychainStore, "get", side_effect=[None, KeychainError(TOKEN)]
        ) as keychain:
            for code in ("inference_credential_missing", "inference_keychain_unavailable"):
                with self.assertRaisesRegex(api.APIError, code):
                    with api.open_api():
                        self.fail("unexpected credentials")
            keychain.assert_called_with("insights.inference214.bearer")
            tunnel.assert_not_called()

    def test_strict_jump_both_hops_and_cleanup(self):
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("ssh", 3), 0]
        with patch.object(api.KeychainStore, "get", return_value=TOKEN), patch.object(
            subprocess, "Popen", return_value=process
        ) as popen, patch.object(Path, "is_socket", return_value=True):
            with api.open_api() as client:
                argv, = popen.call_args.args
                self.assertNotIn(TOKEN, repr(popen.call_args))
                self.assertEqual(argv[argv.index("-J") + 1], "apple@192.168.100.179")
                self.assertEqual(argv[-1], "fermi@192.168.100.214")
                config = Path(argv[argv.index("-F") + 1])
                self.assertEqual(config.parent.stat().st_mode & 0o777, 0o700)
                self.assertTrue(argv[argv.index("-L") + 1].endswith(":127.0.0.1:8007"))
                for setting in [
                    "StrictHostKeyChecking yes", "IdentityAgent none", "BatchMode yes",
                    "IdentityFile ~/.ssh/id_ed25519", "IdentitiesOnly yes", "UpdateHostKeys no",
                ]:
                    self.assertIn(setting, config.read_text())
            self.assertFalse(config.parent.exists())
            process.terminate.assert_called_once()
            process.kill.assert_called_once()
            with self.assertRaisesRegex(api.APIError, "session_closed"):
                client.status()

    def test_tunnel_early_exit_and_start_timeout(self):
        process = Mock()
        process.poll.return_value = 255
        with patch.object(subprocess, "Popen", return_value=process):
            with self.assertRaisesRegex(api.APIError, "ssh_unavailable"), api._tunnel():
                self.fail("early exit ignored")
            process.poll.return_value = None
            with patch.object(api.time, "monotonic", side_effect=[0, 36]):
                with self.assertRaisesRegex(api.APIError, "ssh_timeout"), api._tunnel():
                    self.fail("timeout ignored")
            process.terminate.assert_called_once()
