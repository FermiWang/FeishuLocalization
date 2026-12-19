from __future__ import annotations

import fcntl
import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_QWEN214_MODEL,
    DEFAULT_QWEN214_REMOTE_HOST,
    DEFAULT_QWEN214_REMOTE_PORT,
    DEFAULT_QWEN214_STRUCTURED_OUTPUT_VERSION,
    DEFAULT_VMLX_HOST,
    INSIGHTS_PROVIDER_QWEN214,
)
from .vmlx import (
    VMLXClient,
    VMLXError,
    VMLXResponseError,
    VMLXRetryableResponseError,
)


ENGINE_LABEL = "0"
RUNNING_METRIC = "vllm:num_requests_running"
WAITING_METRIC = "vllm:num_requests_waiting"
PROMPT_TOKENS_METRIC = "vllm:prompt_tokens_total"
GENERATION_TOKENS_METRIC = "vllm:generation_tokens_total"
REQUEST_SUCCESS_METRIC = "vllm:request_success_total"
# Version 2 stores boot-bound monotonic timestamps.  Version 1 used wall-clock
# seconds and must not be reused because a forward clock correction could make
# a shorter real interval appear to satisfy the idle gate.
IDLE_OBSERVATION_VERSION = 2
IDLE_OBSERVATION_KEY = (
    f"{INSIGHTS_PROVIDER_QWEN214}|{DEFAULT_QWEN214_MODEL}|"
    f"ssh-{DEFAULT_VMLX_HOST}-{DEFAULT_QWEN214_REMOTE_HOST}:"
    f"{DEFAULT_QWEN214_REMOTE_PORT}"
)


def _reject_nonstandard_json_number(value: str) -> Any:
    raise ValueError(f"non-standard JSON number: {value}")


_SAMPLE_RE = re.compile(
    r"^(?P<name>[A-Za-z_:][A-Za-z0-9_:]*)"
    r"\{(?P<labels>.*)\}\s+"
    r"(?P<value>[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?|NaN|[+-]Inf)"
    r"(?:\s+\d+)?$"
)
_LABEL_RE = re.compile(
    r'\s*(?P<name>[A-Za-z_][A-Za-z0-9_]*)="(?P<value>(?:\\.|[^"\\])*)"\s*(?P<end>,|$)'
)


def _validated_qwen_base_url(value: str) -> str:
    if not isinstance(value, str) or not value or "?" in value or "#" in value:
        raise ValueError("Qwen214 base URL is invalid")
    if any(character.isspace() or ord(character) < 32 for character in value):
        raise ValueError("Qwen214 base URL is invalid")
    try:
        parsed = urllib.parse.urlsplit(value)
        host = parsed.hostname
        port = parsed.port
        address = ipaddress.ip_address(host or "")
    except ValueError as exc:
        raise ValueError("Qwen214 base URL must use a literal loopback IP") from exc
    if parsed.scheme.lower() != "http" or not address.is_loopback:
        raise ValueError("Qwen214 base URL must use HTTP on a literal loopback IP")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Qwen214 base URL must not contain user information")
    if port is None or not 1 <= port <= 65535:
        raise ValueError("Qwen214 base URL requires a valid port")
    path = parsed.path.rstrip("/")
    if path not in {"", "/v1"} or "\\" in path:
        raise ValueError("Qwen214 base URL path must be empty or /v1")
    rendered_host = f"[{address.compressed}]" if address.version == 6 else address.compressed
    return f"http://{rendered_host}:{port}{path}"


def _parse_labels(value: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    position = 0
    while position < len(value):
        match = _LABEL_RE.match(value, position)
        if match is None:
            raise VMLXError("Qwen214 metrics labels are invalid")
        name = match.group("name")
        if name in labels:
            raise VMLXError("Qwen214 metrics labels are duplicated")
        try:
            labels[name] = json.loads(f'"{match.group("value")}"')
        except json.JSONDecodeError:
            raise VMLXError("Qwen214 metrics labels are invalid") from None
        position = match.end()
    return labels


def parse_exact_model_metrics(text: str) -> dict[str, Any]:
    """Parse exact model/engine queue gauges and monotonic activity counters."""

    if not isinstance(text, str):
        raise VMLXError("Qwen214 metrics are not text")
    singleton_metrics: dict[str, list[tuple[dict[str, str], float]]] = {
        RUNNING_METRIC: [],
        WAITING_METRIC: [],
        PROMPT_TOKENS_METRIC: [],
        GENERATION_TOKENS_METRIC: [],
    }
    success_series: list[tuple[dict[str, str], float]] = []
    target_names = {*singleton_metrics, REQUEST_SUCCESS_METRIC}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SAMPLE_RE.fullmatch(line)
        if match is None:
            if any(line.startswith(name + "{") for name in target_names):
                raise VMLXError("Qwen214 target metric is malformed")
            continue
        name = match.group("name")
        if name not in target_names:
            continue
        labels = _parse_labels(match.group("labels"))
        if (
            labels.get("model_name") != DEFAULT_QWEN214_MODEL
            or labels.get("engine") != ENGINE_LABEL
        ):
            continue
        try:
            number = float(match.group("value"))
        except ValueError:
            raise VMLXError("Qwen214 target metric is invalid") from None
        if not math.isfinite(number) or number < 0:
            raise VMLXError("Qwen214 target metric is invalid")
        if name == REQUEST_SUCCESS_METRIC:
            success_series.append((labels, number))
        else:
            singleton_metrics[name].append((labels, number))

    values: dict[str, float] = {}
    for metric, key in (
        (RUNNING_METRIC, "num_running"),
        (WAITING_METRIC, "num_waiting"),
        (PROMPT_TOKENS_METRIC, "prompt_tokens_total"),
        (GENERATION_TOKENS_METRIC, "generation_tokens_total"),
    ):
        series = singleton_metrics[metric]
        if len(series) != 1:
            raise VMLXError("Qwen214 target metric is missing or duplicated")
        labels, number = series[0]
        if labels != {"engine": ENGINE_LABEL, "model_name": DEFAULT_QWEN214_MODEL}:
            raise VMLXError("Qwen214 target metric labels do not match")
        values[key] = number

    if not success_series:
        raise VMLXError("Qwen214 request success counter is missing")
    success_by_reason: dict[str, float] = {}
    for labels, number in success_series:
        if set(labels) != {"engine", "finished_reason", "model_name"}:
            raise VMLXError("Qwen214 request success labels do not match")
        reason = labels.get("finished_reason")
        if not reason or reason in success_by_reason:
            raise VMLXError("Qwen214 request success series is invalid or duplicated")
        success_by_reason[reason] = number

    return {
        "scheduler": {
            "num_running": values["num_running"],
            "num_waiting": values["num_waiting"],
        },
        "activity": {
            "prompt_tokens_total": values["prompt_tokens_total"],
            "generation_tokens_total": values["generation_tokens_total"],
            "request_success_total": math.fsum(success_by_reason.values()),
            "request_success_by_reason": dict(sorted(success_by_reason.items())),
        },
    }


class Qwen214Client(VMLXClient):
    """Exact-model OpenAI-compatible client with no credential surface."""

    def __init__(
        self,
        base_url: str,
        *,
        model: str = DEFAULT_QWEN214_MODEL,
        timeout: float = 3600.0,
        probe_timeout: float = 10.0,
        max_response_bytes: int = 4 * 1024 * 1024,
        opener: Any | None = None,
    ) -> None:
        if model != DEFAULT_QWEN214_MODEL:
            raise ValueError("Qwen214 requires the exact configured model")
        super().__init__(
            _validated_qwen_base_url(base_url),
            model=model,
            bearer_token=None,
            timeout=timeout,
            max_response_bytes=max_response_bytes,
            opener=opener,
        )
        if (
            isinstance(probe_timeout, bool)
            or not isinstance(probe_timeout, (int, float))
            or not math.isfinite(float(probe_timeout))
            or float(probe_timeout) <= 0
        ):
            raise ValueError("Qwen214 probe timeout must be a positive number")
        self.probe_timeout = float(probe_timeout)

    def models(self) -> list[dict[str, Any]]:
        payload = self._request_json("GET", "models", timeout=self.probe_timeout)
        items = payload.get("data")
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise VMLXError("Qwen214 models response has an invalid data field")
        if sum(str(item.get("id") or "") == DEFAULT_QWEN214_MODEL for item in items) != 1:
            raise VMLXError("Qwen214 exact model is missing or duplicated")
        return items

    def _metrics_text(self) -> str:
        root = self.base_url.removesuffix("/v1").rstrip("/")
        request = urllib.request.Request(
            f"{root}/metrics",
            headers={"Accept": "text/plain"},
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=self.probe_timeout) as response:
                status = getattr(response, "status", None)
                if status is not None and not 200 <= int(status) < 300:
                    raise VMLXError(f"Qwen214 request failed with HTTP status {int(status)}")
                raw = response.read(self.max_response_bytes + 1)
        except VMLXError:
            raise
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                exc.close()
            except Exception:
                pass
            raise VMLXError(f"Qwen214 request failed with HTTP status {status}") from None
        except (TimeoutError, socket.timeout):
            raise VMLXError("Qwen214 request timed out") from None
        except (urllib.error.URLError, http.client.HTTPException, OSError):
            raise VMLXError("Qwen214 request failed") from None
        except Exception:
            raise VMLXError("Qwen214 request failed") from None
        if not isinstance(raw, bytes):
            raise VMLXError("Qwen214 metrics response is invalid")
        if len(raw) > self.max_response_bytes:
            raise VMLXError("Qwen214 metrics response exceeded the configured size limit")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            raise VMLXError("Qwen214 metrics response is not UTF-8") from None

    def health(self) -> dict[str, Any]:
        self.models()
        metrics = parse_exact_model_metrics(self._metrics_text())
        return {
            "status": "healthy",
            "provider": INSIGHTS_PROVIDER_QWEN214,
            "model_loaded": True,
            "model_name": DEFAULT_QWEN214_MODEL,
            **metrics,
        }

    def chat_completion(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        max_tokens: int = 2048,
        temperature: float = 0.1,
        schema: Mapping[str, Any] | None = None,
        schema_name: str = "feishu_insights",
    ) -> dict[str, Any]:
        if schema is None:
            response_format: dict[str, Any] = {"type": "json_object"}
        else:
            if (
                not isinstance(schema, Mapping)
                or schema.get("type") != "object"
                or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", schema_name) is None
            ):
                raise ValueError("Qwen214 JSON schema must be a named object schema")
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": dict(schema),
                },
            }
        payload = super().chat_completion(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            response_format=response_format,
            reasoning_effort="none",
            thinking_token_budget=0,
            include_reasoning=False,
            chat_template_kwargs={"enable_thinking": False},
        )
        if payload.get("model") != DEFAULT_QWEN214_MODEL:
            raise VMLXResponseError("Qwen214 completion model does not match")
        return payload

    def chat_json(
        self,
        messages: Sequence[Mapping[str, Any]],
        *,
        max_tokens: int = 2048,
        temperature: float = 0.1,
        schema: Mapping[str, Any] | None = None,
        schema_name: str = "feishu_insights",
    ) -> dict[str, Any]:
        payload = self.chat_completion(
            messages,
            max_tokens=max_tokens,
            temperature=temperature,
            schema=schema,
            schema_name=schema_name,
        )
        choices = payload.get("choices")
        if not isinstance(choices, list) or len(choices) != 1:
            raise VMLXResponseError("Qwen214 completion must contain exactly one choice")
        choice = choices[0]
        if not isinstance(choice, Mapping):
            raise VMLXResponseError("Qwen214 completion choice is invalid")
        message = choice.get("message")
        if isinstance(message, Mapping):
            refusal = message.get("refusal")
            if refusal is not None and refusal != "":
                raise VMLXResponseError("Qwen214 completion was refused")
        finish_reason = choice.get("finish_reason")
        if finish_reason == "length":
            raise VMLXRetryableResponseError(
                "Qwen214 completion JSON reached the token limit"
            )
        if finish_reason != "stop":
            raise VMLXResponseError("Qwen214 completion finish reason is not stop")
        if not isinstance(message, Mapping):
            raise VMLXResponseError("Qwen214 completion choice has no message")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise VMLXRetryableResponseError(
                "Qwen214 completion JSON content is empty"
            )
        try:
            result = json.loads(
                content,
                parse_constant=_reject_nonstandard_json_number,
            )
        except (ValueError, json.JSONDecodeError):
            raise VMLXRetryableResponseError(
                "Qwen214 completion is not valid JSON"
            ) from None
        if not isinstance(result, dict):
            # Keep terminal Qwen response errors out of the legacy vMLX
            # message-based invalid-JSON retry path in insights.py.
            raise VMLXResponseError("Qwen214 completion result must be an object")
        return result


def current_boot_id() -> str:
    linux_boot_id = Path("/proc/sys/kernel/random/boot_id")
    try:
        value = linux_boot_id.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        value = ""
    if value:
        return f"linux:{value}"
    try:
        completed = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.boottime"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        completed = None
    match = re.search(r"\bsec\s*=\s*(\d+)\b", completed.stdout if completed else "")
    if completed is None or completed.returncode != 0 or match is None:
        raise VMLXError("Qwen214 idle gate could not identify the local boot")
    return f"darwin:{match.group(1)}"


class Qwen214IdleObservationStore:
    """Persist exact-model zero-queue and stable-counter evidence across runs."""

    def __init__(self, path: Path, *, boot_id: str | None = None) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self.boot_id = boot_id or current_boot_id()
        if not self.boot_id or len(self.boot_id) > 200:
            raise ValueError("Qwen214 boot identity is invalid")

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {"version": IDLE_OBSERVATION_VERSION, "observations": {}}

    def _read(self) -> dict[str, Any]:
        try:
            value = json.loads(
                self.path.read_text(encoding="utf-8"),
                parse_constant=_reject_nonstandard_json_number,
            )
        except (FileNotFoundError, OSError, UnicodeError, ValueError):
            return self._empty_state()
        if (
            not isinstance(value, dict)
            or value.get("version") != IDLE_OBSERVATION_VERSION
            or not isinstance(value.get("observations"), dict)
        ):
            return self._empty_state()
        return value

    def _write(self, value: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=self.path.parent,
            prefix=self.path.name + ".",
            delete=False,
        )
        temp_path = Path(handle.name)
        try:
            os.chmod(temp_path, 0o600)
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(temp_path, self.path)
        finally:
            try:
                handle.close()
            except Exception:
                pass
            temp_path.unlink(missing_ok=True)

    def _locked_update(self, update: Any) -> dict[str, Any]:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.lock_path.open("a+", encoding="utf-8") as lock:
            os.chmod(self.lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            state = self._read()
            result = update(state)
            self._write(state)
            return result

    def reset(
        self,
        *,
        reason: str,
        state_name: str = "unknown",
        summary: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        def update(state: dict[str, Any]) -> dict[str, Any]:
            state.setdefault("observations", {}).pop(IDLE_OBSERVATION_KEY, None)
            return {
                "ready": False,
                "state": state_name,
                "reason": reason,
                "summary": {
                    "provider": INSIGHTS_PROVIDER_QWEN214,
                    "model_name": DEFAULT_QWEN214_MODEL,
                    **dict(summary or {}),
                },
            }

        return self._locked_update(update)

    @staticmethod
    def _nonnegative_number(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else None

    def probe(
        self,
        client: Qwen214Client,
        *,
        now_seconds: float | None = None,
        minimum_idle_seconds: float = 60.0,
        maximum_sample_gap: float = 35.0,
        minimum_samples: int = 3,
    ) -> dict[str, Any]:
        try:
            health = client.health()
        except VMLXError:
            return self.reset(reason="qwen214_probe_failed")
        return self.observe(
            health,
            now_seconds=time.monotonic() if now_seconds is None else now_seconds,
            minimum_idle_seconds=minimum_idle_seconds,
            maximum_sample_gap=maximum_sample_gap,
            minimum_samples=minimum_samples,
        )

    def observe(
        self,
        health: Mapping[str, Any],
        *,
        now_seconds: float,
        minimum_idle_seconds: float = 60.0,
        maximum_sample_gap: float = 35.0,
        minimum_samples: int = 3,
    ) -> dict[str, Any]:
        if (
            health.get("provider") != INSIGHTS_PROVIDER_QWEN214
            or health.get("model_name") != DEFAULT_QWEN214_MODEL
        ):
            return self.reset(reason="qwen214_provider_or_model_mismatch")
        scheduler = health.get("scheduler")
        if not isinstance(scheduler, Mapping):
            return self.reset(reason="qwen214_scheduler_missing")
        running = self._nonnegative_number(scheduler.get("num_running"))
        waiting = self._nonnegative_number(scheduler.get("num_waiting"))
        queue_summary = {"num_running": running, "num_waiting": waiting}
        if running is None or waiting is None:
            return self.reset(reason="qwen214_scheduler_invalid", summary=queue_summary)
        if running > 0 or waiting > 0:
            return self.reset(
                reason="qwen214_scheduler_busy",
                state_name="busy",
                summary=queue_summary,
            )

        activity = health.get("activity")
        if not isinstance(activity, Mapping):
            return self.reset(reason="qwen214_activity_counters_missing", summary=queue_summary)
        prompt_tokens = self._nonnegative_number(activity.get("prompt_tokens_total"))
        generation_tokens = self._nonnegative_number(activity.get("generation_tokens_total"))
        success_total = self._nonnegative_number(activity.get("request_success_total"))
        success_by_reason = activity.get("request_success_by_reason")
        if (
            prompt_tokens is None
            or generation_tokens is None
            or success_total is None
            or not isinstance(success_by_reason, Mapping)
            or not success_by_reason
        ):
            return self.reset(reason="qwen214_activity_counters_missing", summary=queue_summary)
        normalized_success: dict[str, float] = {}
        for reason, value in success_by_reason.items():
            number = self._nonnegative_number(value)
            if not isinstance(reason, str) or not reason or number is None:
                return self.reset(reason="qwen214_activity_counters_invalid", summary=queue_summary)
            normalized_success[reason] = number
        if success_total != math.fsum(normalized_success.values()):
            return self.reset(reason="qwen214_activity_counters_invalid", summary=queue_summary)
        activity_signature = {
            "prompt_tokens_total": prompt_tokens,
            "generation_tokens_total": generation_tokens,
            "request_success_total": success_total,
            "request_success_by_reason": dict(sorted(normalized_success.items())),
        }
        try:
            now = float(now_seconds)
            minimum_idle = float(minimum_idle_seconds)
            maximum_gap = float(maximum_sample_gap)
            required_samples = int(minimum_samples)
        except (TypeError, ValueError, OverflowError):
            return self.reset(reason="qwen214_idle_policy_invalid", summary=queue_summary)
        if (
            not math.isfinite(now)
            or now < 0
            or not math.isfinite(minimum_idle)
            or not math.isfinite(maximum_gap)
            or minimum_idle < 0
            or maximum_gap <= 0
            or required_samples < 2
        ):
            return self.reset(reason="qwen214_idle_policy_invalid", summary=queue_summary)

        def update(state: dict[str, Any]) -> dict[str, Any]:
            observations = state.setdefault("observations", {})
            prior = observations.get(IDLE_OBSERVATION_KEY)
            valid_prior = isinstance(prior, dict) and prior.get("boot_id") == self.boot_id
            activity_changed = False
            if valid_prior:
                zero_since = self._nonnegative_number(prior.get("zero_since"))
                last_sample = self._nonnegative_number(prior.get("last_sample"))
                raw_samples = prior.get("samples")
                if (
                    zero_since is None
                    or last_sample is None
                    or zero_since > last_sample
                    or isinstance(raw_samples, bool)
                    or not isinstance(raw_samples, int)
                    or raw_samples < 1
                ):
                    valid_prior = False
                else:
                    samples = raw_samples
                    if prior.get("activity") != activity_signature:
                        valid_prior = False
                        activity_changed = True
            if not valid_prior or now < last_sample or now - last_sample > maximum_gap:
                zero_since = now
                samples = 1
            else:
                samples += 1
            observations[IDLE_OBSERVATION_KEY] = {
                "boot_id": self.boot_id,
                "zero_since": zero_since,
                "last_sample": now,
                "samples": samples,
                "activity": activity_signature,
            }
            idle_seconds = max(0.0, now - zero_since)
            ready = idle_seconds >= minimum_idle and samples >= required_samples
            fingerprint = hashlib.sha256(
                json.dumps(
                    activity_signature,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            return {
                "ready": ready,
                "state": "idle" if ready else "cooldown",
                "reason": (
                    "qwen214_idle"
                    if ready
                    else "qwen214_activity_changed"
                    if activity_changed
                    else "qwen214_idle_cooldown"
                ),
                "summary": {
                    "provider": INSIGHTS_PROVIDER_QWEN214,
                    "model_name": DEFAULT_QWEN214_MODEL,
                    **queue_summary,
                    "idle_seconds": idle_seconds,
                    "idle_samples": samples,
                    "activity_fingerprint": fingerprint,
                },
            }

        return self._locked_update(update)

    def reset_for_submission(self) -> None:
        self.reset(reason="qwen214_local_submission")


def provider_identity() -> dict[str, str]:
    return {
        "provider": INSIGHTS_PROVIDER_QWEN214,
        "model": DEFAULT_QWEN214_MODEL,
        "structured_output_version": DEFAULT_QWEN214_STRUCTURED_OUTPUT_VERSION,
    }
