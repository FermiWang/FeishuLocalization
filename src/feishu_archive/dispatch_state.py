"""Crash-safe local outbox for one Feishu inference job across all lanes.

The worker holds a process lock. SQLite transactions cover only local state
changes, never a network operation. An unknown outcome retains the slot.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any, NoReturn

from .config import DEFAULT_QWEN214_MODEL
from .inference_api import APIError, PRINCIPAL
from .qwen214 import Qwen214Client


class DispatchPending(Exception):
    """Suspend the current worker pass without consuming a model retry."""

    def __init__(self, reason: str, retry_after: int = 15) -> None:
        self.reason = reason
        self.retry_after = retry_after
        super().__init__(reason)


_QUEUE_SECONDS = {"daily": 1800, "refresh": 1800, "catchup": 1200, "backfill": 120}
_MAX_ATTEMPTS = 3
_MAX_ERRORS = 6
_UNSETTLED = "phase NOT IN ('done', 'expired_unsent')"
_PENDING = f"SELECT * FROM dispatch_requests WHERE {_UNSETTLED} LIMIT 1"
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS dispatch_requests (
    idem_key TEXT PRIMARY KEY, run_id INTEGER NOT NULL,
    logical_key TEXT NOT NULL, attempt INTEGER NOT NULL,
    lane TEXT NOT NULL, stage TEXT NOT NULL,
    request_sha256 TEXT NOT NULL, envelope_json TEXT NOT NULL,
    started_seen REAL, finished_seen REAL,
    phase TEXT NOT NULL CHECK(phase IN
        ('prepared', 'accepted', 'review', 'expired_unsent', 'done')),
    job_id TEXT UNIQUE, receipt_json TEXT, status_json TEXT,
    response_json TEXT, response_sha256 TEXT,
    errors INTEGER NOT NULL DEFAULT 0, reason TEXT, had_attempt INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    UNIQUE(logical_key, attempt)
);
CREATE UNIQUE INDEX IF NOT EXISTS dispatch_one_unsettled
    ON dispatch_requests((1)) WHERE {_UNSETTLED};
"""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def has_unsettled(path: Path) -> bool:
    """Read-only rollback guard. A missing DB is empty, a broken DB is unsafe."""
    if path.is_symlink():
        return True
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(_PENDING).fetchone() is not None
    except sqlite3.Error:
        return True


class DispatchClient(Qwen214Client):
    """Use the existing Qwen request builder and strict completion validator.

    No HTTP opener is initialized. Only the supplied authenticated async jobs
    API can send a request. Each worker pass creates a fresh client.
    """

    model = DEFAULT_QWEN214_MODEL

    def __init__(
        self, path: Path, api: Any, *, lane: str = "daily",
        before_submit: Callable[[], None] | None = None,
    ) -> None:
        self.path = path
        self.api = api
        self.lane = lane
        self.before_submit = before_submit
        self._run_id: int | None = None
        self._call_id = ""
        self._submitted = False
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(self._connect()) as db:
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path.absolute().as_uri() + "?mode=rw", uri=True, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        return db

    def bind_run(self, run_id: int) -> None:
        if type(run_id) is not int or run_id < 1:
            raise ValueError("Invalid dispatch run")
        self._run_id = run_id
        self._call_id = ""

    def bind_call(self, call_id: str) -> None:
        self._call_id = call_id

    def pending_run(self) -> int | None:
        with closing(self._connect()) as db:
            row = db.execute(_PENDING).fetchone()
        return row["run_id"] if row is not None else None

    def _update(self, row: sqlite3.Row, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        assignments = ", ".join(f"{k}=?" for k in fields)
        with closing(self._connect()) as db:
            changed = db.execute(
                f"UPDATE dispatch_requests SET {assignments} WHERE idem_key=? AND phase=?",
                (*fields.values(), row["idem_key"], row["phase"]),
            ).rowcount
        if changed != 1:
            raise DispatchPending("dispatch_reconcile")

    def _review(self, row: sqlite3.Row, reason: str, **fields: Any) -> NoReturn:
        self._update(row, phase="review", reason=reason, **fields)
        raise DispatchPending("dispatch_review", 300)

    def _defer(self, row: sqlite3.Row, reason: str, **fields: Any) -> NoReturn:
        errors = row["errors"] + 1
        if row["job_id"] and reason.startswith(("get_", "result_http_", "result_transport")):
            # The coordinator has durably admitted this job. A network outage
            # must not disable read-only recovery on subsequent wake-ups.
            self._update(row, reason=reason, errors=errors, **fields)
            raise DispatchPending("dispatch_reconcile", min(240, 15 * 2 ** min(errors - 1, 4)))
        if errors >= _MAX_ERRORS:
            self._review(row, reason, errors=errors, **fields)
        self._update(row, reason=reason, errors=errors, **fields)
        raise DispatchPending("dispatch_reconcile", min(240, 15 * 2 ** (errors - 1)))

    def _api_call(self, row: sqlite3.Row, action: str, *args: Any) -> dict[str, Any]:
        try:
            value = getattr(self.api, action)(*args)
        except APIError as exc:
            reason = f"{action}_http_{exc.status}_{exc.code}"
            if exc.status in (0, 202, 408, 429, 500, 502, 503, 504):
                self._defer(row, reason)
            self._review(row, reason)
        except OSError:
            self._defer(row, f"{action}_transport")
        if not isinstance(value, dict):
            self._review(row, f"{action}_invalid")
        return value

    def _submit(self, row: sqlite3.Row) -> NoReturn:
        if self._submitted:
            raise DispatchPending("dispatch_reconcile")
        self._submitted = True
        envelope = row["envelope_json"]
        if row["idem_key"] != self._key(row["logical_key"], row["attempt"], envelope):
            self._review(row, "envelope_mismatch")
        body = json.loads(envelope)
        # No durable job ID: never assume an idempotency record still exists
        # beyond the request's entire dispatch and execution budget.
        if time.time() > body["dispatch_before"] + body["execution_timeout_seconds"] + 300:
            self._review(row, "lost_receipt_outside_budget")
        receipt = self._api_call(row, "submit", row["idem_key"], body)
        job_id = receipt.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            self._review(row, "invalid_receipt", receipt_json=_json(receipt))
        try:
            self._update(row, phase="accepted", job_id=job_id, receipt_json=_json(receipt),
                         errors=0, reason="accepted")
        except sqlite3.IntegrityError:
            self._review(row, "duplicate_job_id", receipt_json=_json(receipt))
        # A 202 receipt (including a replay) never proves a completed result.
        raise DispatchPending("dispatch_queued")

    def reconcile(self) -> None:
        """Recover a lost receipt with the original envelope, or poll its ID."""
        with closing(self._connect()) as db:
            row = db.execute(_PENDING).fetchone()
        if row is None:
            return
        if row["phase"] == "review":
            raise DispatchPending("dispatch_review", 300)
        if row["phase"] == "prepared":
            self._submit(row)
        job = self._api_call(row, "get", row["job_id"])
        status = _json(job)
        state = job.get("state")
        if (
            job.get("job_id") != row["job_id"]
            or job.get("principal") != PRINCIPAL
            or job.get("original_sha256") != row["request_sha256"]
            or job.get("model") != self.model
            or job.get("backend") not in (None, "214")
            or job.get("esg_eligible") is not False
        ):
            self._review(row, "job_mismatch", status_json=status)
        if state == "succeeded":
            if job.get("backend") != "214":
                self._review(row, "backend_mismatch", status_json=status)
            self._update(row, status_json=status, had_attempt=1)
            result = self._api_call(row, "result", row["job_id"])
            raw = _json(result)
            if result.get("model") != self.model:
                self._review(row, "model_mismatch", response_json=raw)
            self._update(row, phase="done", reason="succeeded", errors=0, finished_seen=time.time(),
                         response_json=raw, response_sha256=_digest(raw))
            return
        if (
            state == "expired" and not row["had_attempt"]
            and "current_attempt" in job and job["current_attempt"] is None
            and "backend" in job and job["backend"] is None
            and row["attempt"] < _MAX_ATTEMPTS
        ):
            self._update(row, phase="expired_unsent", status_json=status, reason="expired_unsent")
            return
        if state in ("queued", "reserved", "dispatching", "running", "cancel_requested", "result_staged"):
            envelope = json.loads(row["envelope_json"])
            if time.time() > envelope["dispatch_before"] + envelope["execution_timeout_seconds"] + 300:
                self._review(row, "overdue", status_json=status)
            had_attempt = bool(
                row["had_attempt"] or job.get("current_attempt") or job.get("backend")
                or state in ("dispatching", "running", "result_staged")
            )
            first = row["started_seen"]
            if state in ("running", "result_staged") and first is None:
                first = time.time()
            self._update(row, status_json=status, reason=state, errors=0,
                         started_seen=first, had_attempt=int(had_attempt))
            raise DispatchPending("dispatch_" + state)
        if state == "result_unknown":
            self._defer(row, "result_unknown", status_json=status, had_attempt=1)
        self._review(row, "terminal_or_unknown", status_json=status)

    @staticmethod
    def _key(logical_key: str, attempt: int, envelope: str) -> str:
        return "feishu-" + _digest(_json([logical_key, attempt, envelope]))

    def _request_json(
        self, method: str, resource: str, *, payload: Mapping[str, Any] | None = None,
        versioned: bool = True, timeout: float | None = None,
    ) -> dict[str, Any]:
        if self._run_id is None:
            raise ValueError("Bind an analysis run before dispatch")
        if method != "POST" or resource != "chat/completions" or payload is None:
            raise ValueError("Unsupported inference operation")
        try:
            return self._dispatch(payload)
        except sqlite3.Error:
            # A local I/O failure, especially after remote acceptance, must not
            # finalize the analysis as a model failure and allocate a new run.
            raise DispatchPending("dispatch_reconcile", 60) from None

    def _dispatch(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from .insights import REDUCE_SYSTEM_PROMPT

        request = {**payload, "n": 1, "stream": False}
        is_reduce = request["messages"][0]["content"] == REDUCE_SYSTEM_PROMPT
        stage = "daily_reduce" if is_reduce else "daily_map"
        digest = _digest(_json(request))
        logical = _digest(_json([PRINCIPAL, self._run_id, self._call_id, stage, digest]))
        with closing(self._connect()) as db:
            old = db.execute(
                "SELECT * FROM dispatch_requests WHERE logical_key=? ORDER BY attempt DESC LIMIT 1",
                (logical,),
            ).fetchone()
            pending = db.execute(_PENDING).fetchone()
            if pending:
                if pending["phase"] == "review":
                    raise DispatchPending("dispatch_review", 300)
                raise DispatchPending("dispatch_reconcile")
        if old and old["phase"] == "done":
            raw = old["response_json"]
            if not raw or _digest(raw) != old["response_sha256"]:
                self._review(old, "cached_result_mismatch")
            return json.loads(raw)
        if self._submitted:
            raise DispatchPending("dispatch_reconcile")
        if self.before_submit:
            self.before_submit()
        now = time.time()
        attempt = old["attempt"] + 1 if old else 1
        envelope = _json({
            "stage": stage, "path": "/v1/chat/completions", "request": request,
            "dispatch_before": now + _QUEUE_SECONDS[self.lane],
            "execution_timeout_seconds": 3600,
        })
        key = self._key(logical, attempt, envelope)
        with closing(self._connect()) as db:
            try:
                db.execute(
                    """INSERT INTO dispatch_requests
                    (idem_key,run_id,logical_key,attempt,lane,stage,request_sha256,
                     envelope_json,phase,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,'prepared',?,?)""",
                    (key, self._run_id, logical, attempt, self.lane, stage, digest,
                     envelope, now, now),
                )
            except sqlite3.IntegrityError:
                raise DispatchPending("dispatch_reconcile") from None
            row = db.execute("SELECT * FROM dispatch_requests WHERE idem_key=?", (key,)).fetchone()
        self._submit(row)
