"""Authenticated asynchronous inference through the 214 coordinator only."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import re
import socket
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .config import DEFAULT_QWEN214_MODEL
from .keychain import KeychainError, KeychainStore

PRINCIPAL = "feishu-archive-insights"
KEYCHAIN_ACCOUNT = "insights.inference214.bearer"
_JOBS = "/v1/inference/jobs"
_MAX_RESPONSE = 8 * 1024 * 1024
_STATES = frozenset({
    "queued", "reserved", "dispatching", "running", "result_unknown",
    "cancel_requested", "result_staged", "succeeded", "failed", "expired",
    "cancelled", "interrupted",
})
# Only known machine-readable codes may cross the transport boundary. Even
# error.code is untrusted and could otherwise contain a prompt or credential.
_SERVER_CODES = frozenset({
    "inference_authentication_required", "read_only_key_cannot_generate",
    "model_not_permitted", "idempotency_key_conflict", "job_not_found",
    "application_queue_full", "application_work_budget_exceeded",
    "global_queue_budget_exceeded", "global_work_budget_exceeded",
    "result_storage_budget_exceeded", "retained_metadata_budget_exceeded",
    "inference_admission_paused", "no_healthy_compatible_backend",
    "queue_database_unavailable", "invalid_deadline_or_execution_budget",
    "request_body_budget_exceeded", "input_budget_exceeded",
    "estimated_work_budget_exceeded", "result_retention_expired",
    "backend_interrupted_result_unrecoverable", "cancelled_before_dispatch",
    "backend_rejected", "invalid_stage_or_path", "invalid_sequence_budget",
})


class APIError(Exception):
    def __init__(self, status: int, code: str) -> None:
        self.status = status
        self.code = code
        super().__init__(code)


def _encoded(value: Any) -> bytes:
    # The coordinator hashes the sorted object, not the JSONResponse wire bytes.
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _object(items: list[tuple[str, Any]]) -> dict:
    value = dict(items)
    if len(value) != len(items):
        raise ValueError("duplicate_key")
    return value


def _invalid_number(_: str) -> None:
    raise ValueError("invalid_number")


def _job_id(value: Any, status: int = 0) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise APIError(status, "invalid_job_id")
    return value


class _SocketHTTP(http.client.HTTPConnection):
    """No URL, proxy, redirect, DNS or TCP fallback. SSH owns the private socket."""

    def __init__(self, path: Path) -> None:
        super().__init__("127.0.0.1", 8007, timeout=30)
        self.set_debuglevel(0)
        self._socket_path = str(path)

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._socket_path)


class InferenceAPI:
    def __init__(self, socket_path: Path, token: str) -> None:
        if not isinstance(token, str) or not re.fullmatch(r"[!-~]{32,4096}", token):
            raise APIError(0, "invalid_inference_credential")
        self._path = socket_path
        self._token = token

    def _request(
        self, path: str, *, key: str | None = None, body: bytes | None = None
    ) -> tuple[dict, http.client.HTTPMessage]:
        if not self._token:
            raise APIError(0, "inference_session_closed")
        headers = {"Authorization": "Bearer " + self._token, "Accept": "application/json"}
        if key is not None:
            headers.update({"Idempotency-Key": key, "Content-Type": "application/json"})
        conn = _SocketHTTP(self._path)
        try:
            conn.request("POST" if body is not None else "GET", path, body, headers)
            with conn.getresponse() as response:
                status, metadata = response.status, response.headers
                if 300 <= status < 400:
                    raise APIError(status, "redirect_forbidden")
                if response.length is not None and response.length > _MAX_RESPONSE:
                    raise APIError(status, "oversized_response")
                raw = response.read(_MAX_RESPONSE + 1)
                if len(raw) > _MAX_RESPONSE:
                    raise APIError(status, "oversized_response")
                if response.length:
                    raise APIError(0, "truncated_response")
        except TimeoutError:
            raise APIError(0, "inference_timeout") from None
        except (OSError, http.client.HTTPException, ValueError):
            raise APIError(0, "inference_transport_error") from None
        finally:
            conn.close()
        try:
            data = json.loads(
                raw.decode("utf-8"), object_pairs_hook=_object, parse_constant=_invalid_number
            )
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, RecursionError):
            raise APIError(status, "invalid_inference_response") from None
        if status != (202 if body is not None else 200):
            error = data.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if status == 202 and data.get("ready") is False:
                raise APIError(status, "result_not_ready")
            if not isinstance(code, str) or code not in _SERVER_CODES:
                code = "inference_http_error"
            raise APIError(status, code)
        return data, metadata

    def status(self) -> dict:
        data, _ = self._request("/v1/inference/status")
        if not isinstance(data.get("backends"), list) or not isinstance(data.get("jobs"), list):
            raise APIError(200, "invalid_coordinator_status")
        if any(not isinstance(j, dict) or j.get("principal") != PRINCIPAL for j in data["jobs"]):
            raise APIError(200, "inference_identity_mismatch")
        return data

    def submit(self, key: str, envelope: dict) -> dict:
        if not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,200}", key):
            raise APIError(0, "invalid_idempotency_key")
        request = envelope.get("request") if isinstance(envelope, dict) else None
        if (
            not isinstance(request, dict)
            or envelope.get("path", "/v1/chat/completions") != "/v1/chat/completions"
            or request.get("model") != DEFAULT_QWEN214_MODEL
            or request.get("stream", False) is not False
            or request.get("n", 1) != 1 or request.get("best_of", 1) != 1
        ):
            raise APIError(0, "invalid_inference_envelope")
        try:
            body = _encoded(envelope)
        except (TypeError, ValueError, RecursionError):
            raise APIError(0, "invalid_inference_envelope") from None
        data, _ = self._request(_JOBS, key=key, body=body)
        _job_id(data.get("job_id"), 202)
        if (not isinstance(data.get("state"), str) or data["state"] not in _STATES
                or type(data.get("created")) is not bool):
            raise APIError(202, "invalid_inference_receipt")
        return data

    def get(self, job_id: str) -> dict:
        data, _ = self._request(f"{_JOBS}/{_job_id(job_id)}")
        if data.get("job_id") != job_id:
            raise APIError(200, "inference_job_mismatch")
        if data.get("principal") != PRINCIPAL or data.get("esg_eligible") is not False:
            raise APIError(200, "inference_identity_mismatch")
        if data.get("model") != DEFAULT_QWEN214_MODEL or data.get("backend") not in (None, "214"):
            raise APIError(200, "inference_route_mismatch")
        if not isinstance(data.get("state"), str) or data["state"] not in _STATES:
            raise APIError(200, "invalid_inference_state")
        return data

    def result(self, job_id: str) -> dict:
        data, headers = self._request(f"{_JOBS}/{_job_id(job_id)}/result")
        if headers.get_all("X-Inference-Job-ID") != [job_id]:
            raise APIError(200, "inference_job_mismatch")
        digests = headers.get_all("X-Inference-Result-SHA256") or []
        try:
            actual = hashlib.sha256(_encoded(data)).hexdigest()
        except (TypeError, ValueError, RecursionError):
            raise APIError(200, "invalid_inference_response") from None
        if (
            len(digests) != 1 or not re.fullmatch(r"[0-9a-f]{64}", digests[0])
            or not hmac.compare_digest(actual, digests[0])
        ):
            raise APIError(200, "inference_digest_mismatch")
        if data.get("model") != DEFAULT_QWEN214_MODEL:
            raise APIError(200, "inference_route_mismatch")
        return data


# ProxyJump propagates -F to the jump process. Both hops get identical strict
# authentication, with no agent, password, user config or connection sharing.
_SSH_CONFIG = """Host *
    BatchMode yes
    StrictHostKeyChecking yes
    UpdateHostKeys no
    IdentitiesOnly yes
    IdentityAgent none
    IdentityFile ~/.ssh/id_ed25519
    PreferredAuthentications publickey
    ForwardAgent no
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    ControlMaster no
    ControlPath none
    ConnectTimeout 15
    ServerAliveInterval 15
    ServerAliveCountMax 2
    ExitOnForwardFailure yes
    StreamLocalBindMask 0177
"""


@contextmanager
def _tunnel() -> Iterator[Path]:
    # /tmp keeps the socket name below macOS's sockaddr_un path limit.
    with tempfile.TemporaryDirectory(prefix="fa214-", dir="/tmp") as directory:
        config = Path(directory) / "ssh_config"
        config.write_text(_SSH_CONFIG, encoding="ascii")
        path = Path(directory) / "api.sock"
        try:
            process = subprocess.Popen(
                [
                    "/usr/bin/ssh", "-F", str(config), "-N", "-T",
                    "-J", "apple@192.168.100.179",
                    "-L", f"{path}:127.0.0.1:8007", "fermi@192.168.100.214",
                ],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                close_fds=True,
            )
        except OSError:
            raise APIError(0, "inference_ssh_start_failed") from None
        try:
            deadline = time.monotonic() + 35
            while True:
                if process.poll() is not None:
                    raise APIError(0, "inference_ssh_unavailable")
                if path.is_socket():
                    break
                if time.monotonic() >= deadline:
                    raise APIError(0, "inference_ssh_timeout")
                time.sleep(0.1)
            yield path
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


@contextmanager
def open_api() -> Iterator[InferenceAPI]:
    """Read only the dedicated application credential. Never use legacy auth."""
    try:
        token = KeychainStore().get(KEYCHAIN_ACCOUNT)
    except (KeychainError, OSError, UnicodeError):
        raise APIError(0, "inference_keychain_unavailable") from None
    if not token:
        raise APIError(0, "inference_credential_missing")
    with _tunnel() as path:
        api = InferenceAPI(path, token)
        try:
            yield api
        finally:
            api._token = ""
