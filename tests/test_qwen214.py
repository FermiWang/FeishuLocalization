from __future__ import annotations

import http.client
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from feishu_archive.config import (
    DEFAULT_QWEN214_MODEL,
    DEFAULT_QWEN214_STRUCTURED_OUTPUT_VERSION,
)
from feishu_archive.qwen214 import (
    ENGINE_LABEL,
    GENERATION_TOKENS_METRIC,
    PROMPT_TOKENS_METRIC,
    REQUEST_SUCCESS_METRIC,
    RUNNING_METRIC,
    WAITING_METRIC,
    Qwen214Client,
    Qwen214IdleObservationStore,
    parse_exact_model_metrics,
    provider_identity,
)
from feishu_archive.vmlx import (
    VMLXError,
    VMLXResponseError,
    VMLXRetryableResponseError,
)


class FakeResponse:
    def __init__(self, payload: bytes, *, status: int = 200) -> None:
        self.payload = payload
        self.status = status
        self.headers: dict[str, str] = {}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        return False

    def read(self, limit: int) -> bytes:
        return self.payload[:limit]


class ScriptedOpener:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[urllib.request.Request, float]] = []

    def open(self, request: urllib.request.Request, *, timeout: float):
        self.calls.append((request, timeout))
        if not self.responses:
            raise AssertionError("unexpected request")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response


def model_catalog() -> bytes:
    return json.dumps(
        {
            "data": [
                {"id": DEFAULT_QWEN214_MODEL},
                {"id": "Qwen3.6-27B-FP8"},
                {"id": "old-logical-name"},
                {"id": "qwen38-balanced"},
            ]
        }
    ).encode()


def metrics(
    *,
    running: str = "0.0",
    waiting: str = "0.0",
    prompt_tokens: str = "1200",
    generation_tokens: str = "300",
    successes: dict[str, str] | None = None,
) -> bytes:
    success_values = successes if successes is not None else {
        "stop": "10",
        "length": "2",
        "abort": "0",
        "error": "0",
        "repetition": "0",
    }
    lines = [
        f'{RUNNING_METRIC}{{engine="{ENGINE_LABEL}",model_name="{DEFAULT_QWEN214_MODEL}"}} {running}',
        f'{WAITING_METRIC}{{engine="{ENGINE_LABEL}",model_name="{DEFAULT_QWEN214_MODEL}"}} {waiting}',
        f'{PROMPT_TOKENS_METRIC}{{engine="{ENGINE_LABEL}",model_name="{DEFAULT_QWEN214_MODEL}"}} {prompt_tokens}',
        f'{GENERATION_TOKENS_METRIC}{{engine="{ENGINE_LABEL}",model_name="{DEFAULT_QWEN214_MODEL}"}} {generation_tokens}',
    ]
    lines.extend(
        f'{REQUEST_SUCCESS_METRIC}{{engine="{ENGINE_LABEL}",finished_reason="{reason}",model_name="{DEFAULT_QWEN214_MODEL}"}} {value}'
        for reason, value in success_values.items()
    )
    lines.append(f'{RUNNING_METRIC}{{engine="0",model_name="other-model"}} 99')
    return ("\n".join(lines) + "\n").encode()


def idle_health(
    *,
    running: float = 0.0,
    waiting: float = 0.0,
    prompt_tokens: float = 1200.0,
    generation_tokens: float = 300.0,
    successes: dict[str, float] | None = None,
) -> dict:
    success_values = successes if successes is not None else {
        "stop": 10.0,
        "length": 2.0,
        "abort": 0.0,
        "error": 0.0,
        "repetition": 0.0,
    }
    return {
        "provider": "qwen214",
        "model_name": DEFAULT_QWEN214_MODEL,
        "scheduler": {"num_running": running, "num_waiting": waiting},
        "activity": {
            "prompt_tokens_total": prompt_tokens,
            "generation_tokens_total": generation_tokens,
            "request_success_total": sum(success_values.values()),
            "request_success_by_reason": success_values,
        },
    }


class Qwen214ClientTests(unittest.TestCase):
    def test_provider_identity_includes_no_thinking_request_profile(self) -> None:
        self.assertEqual(
            provider_identity(),
            {
                "provider": "qwen214",
                "model": DEFAULT_QWEN214_MODEL,
                "structured_output_version": (
                    DEFAULT_QWEN214_STRUCTURED_OUTPUT_VERSION
                ),
            },
        )

    def test_requires_literal_loopback_and_exact_model(self) -> None:
        for invalid in (
            "http://localhost:18137",
            "http://192.168.100.214:8007",
            "https://127.0.0.1:18137",
            "http://user:pass@127.0.0.1:18137",
            "http://127.0.0.1:18137?token=secret",
            "http://127.0.0.1:18137/other",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Qwen214Client(invalid)
        with self.assertRaises(ValueError):
            Qwen214Client("http://127.0.0.1:18137", model="other-model")
        self.assertEqual(
            Qwen214Client(
                "http://[::1]:18137/v1/", opener=ScriptedOpener([])
            ).base_url,
            "http://[::1]:18137/v1",
        )

    def test_health_uses_exact_catalog_metrics_and_short_probe_timeout(self) -> None:
        opener = ScriptedOpener(
            [FakeResponse(model_catalog()), FakeResponse(metrics())]
        )
        health = Qwen214Client(
            "http://127.0.0.1:18137", opener=opener, timeout=3600, probe_timeout=10
        ).health()
        self.assertEqual(health["model_name"], DEFAULT_QWEN214_MODEL)
        self.assertEqual(health["scheduler"], {"num_running": 0.0, "num_waiting": 0.0})
        self.assertEqual(health["activity"]["request_success_total"], 12.0)
        self.assertEqual([timeout for _, timeout in opener.calls], [10.0, 10.0])
        self.assertEqual(opener.calls[0][0].full_url, "http://127.0.0.1:18137/v1/models")
        self.assertEqual(opener.calls[1][0].full_url, "http://127.0.0.1:18137/metrics")

    def test_metrics_fail_closed_for_missing_duplicate_or_invalid_series(self) -> None:
        duplicate = metrics().decode() + (
            f'{RUNNING_METRIC}{{engine="0",model_name="{DEFAULT_QWEN214_MODEL}"}} 0\n'
        )
        with self.assertRaises(VMLXError):
            parse_exact_model_metrics(duplicate)
        with self.assertRaises(VMLXError):
            parse_exact_model_metrics(metrics(waiting="NaN").decode())
        with self.assertRaises(VMLXError):
            parse_exact_model_metrics(metrics(running="-1").decode())
        without_prompt = metrics().decode().replace(
            f'{PROMPT_TOKENS_METRIC}{{engine="0",model_name="{DEFAULT_QWEN214_MODEL}"}} 1200\n',
            "",
        )
        with self.assertRaises(VMLXError):
            parse_exact_model_metrics(without_prompt)
        with self.assertRaises(VMLXError):
            parse_exact_model_metrics(metrics(successes={}).decode())

    def test_json_object_and_schema_have_no_bearer_and_check_response_model(self) -> None:
        completion = {
            "model": DEFAULT_QWEN214_MODEL,
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": '{"ok":true}'},
                }
            ],
        }
        opener = ScriptedOpener([FakeResponse(json.dumps(completion).encode())])
        client = Qwen214Client("http://127.0.0.1:18137", opener=opener)
        self.assertEqual(
            client.chat_json(
                [{"role": "user", "content": "synthetic"}],
                max_tokens=20,
                temperature=0,
            ),
            {"ok": True},
        )
        request, timeout = opener.calls[0]
        payload = json.loads(request.data)
        self.assertEqual(timeout, 3600.0)
        self.assertEqual(payload["model"], DEFAULT_QWEN214_MODEL)
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["reasoning_effort"], "none")
        self.assertEqual(payload["thinking_token_budget"], 0)
        self.assertFalse(payload["include_reasoning"])
        self.assertEqual(
            payload["chat_template_kwargs"], {"enable_thinking": False}
        )
        self.assertIsNone(request.get_header("Authorization"))

        opener = ScriptedOpener([FakeResponse(json.dumps(completion).encode())])
        Qwen214Client("http://127.0.0.1:18137", opener=opener).chat_json(
            [{"role": "user", "content": "synthetic"}],
            schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
            schema_name="synthetic_result",
        )
        schema_format = json.loads(opener.calls[0][0].data)["response_format"]
        self.assertEqual(schema_format["type"], "json_schema")
        self.assertTrue(schema_format["json_schema"]["strict"])

        mismatch = {
            "model": "Qwen3.6-27B-FP8",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": '{"ok":true}'},
                }
            ],
        }
        with self.assertRaises(VMLXResponseError):
            Qwen214Client(
                "http://127.0.0.1:18137",
                opener=ScriptedOpener([FakeResponse(json.dumps(mismatch).encode())]),
            ).chat_json([{"role": "user", "content": "synthetic"}])

        nonstandard_number = {
            "model": DEFAULT_QWEN214_MODEL,
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"content": '{"ok":NaN}'},
                }
            ],
        }
        with self.assertRaises(VMLXResponseError):
            Qwen214Client(
                "http://127.0.0.1:18137",
                opener=ScriptedOpener(
                    [FakeResponse(json.dumps(nonstandard_number).encode())]
                ),
            ).chat_json([{"role": "user", "content": "synthetic"}])

    def test_finish_reason_and_empty_content_fail_closed_with_bounded_retry_class(self) -> None:
        def completion(content, finish_reason):
            return {
                "model": DEFAULT_QWEN214_MODEL,
                "choices": [
                    {
                        "finish_reason": finish_reason,
                        "message": {"content": content},
                    }
                ],
            }

        for content, finish_reason in (
            ('{"ok":true}', "length"),
            ("", "stop"),
            (None, "stop"),
            ('{"ok":', "stop"),
        ):
            opener = ScriptedOpener(
                [FakeResponse(json.dumps(completion(content, finish_reason)).encode())]
            )
            with self.subTest(
                content=content, finish_reason=finish_reason
            ), self.assertRaises(VMLXRetryableResponseError):
                Qwen214Client(
                    "http://127.0.0.1:18137", opener=opener
                ).chat_json([{"role": "user", "content": "synthetic"}])

        opener = ScriptedOpener(
            [
                FakeResponse(
                    json.dumps(completion('{"ok":true}', "content_filter")).encode()
                )
            ]
        )
        with self.assertRaises(VMLXResponseError) as raised:
            Qwen214Client(
                "http://127.0.0.1:18137", opener=opener
            ).chat_json([{"role": "user", "content": "synthetic"}])
        self.assertNotIsInstance(raised.exception, VMLXRetryableResponseError)

        refusal = completion("", "stop")
        refusal["choices"][0]["message"]["refusal"] = "request refused"
        opener = ScriptedOpener(
            [FakeResponse(json.dumps(refusal).encode())]
        )
        with self.assertRaises(VMLXResponseError) as raised:
            Qwen214Client(
                "http://127.0.0.1:18137", opener=opener
            ).chat_json([{"role": "user", "content": "synthetic"}])
        self.assertNotIsInstance(raised.exception, VMLXRetryableResponseError)

        length_refusal = completion('{"ok":true}', "length")
        length_refusal["choices"][0]["message"]["refusal"] = "request refused"
        opener = ScriptedOpener(
            [FakeResponse(json.dumps(length_refusal).encode())]
        )
        with self.assertRaises(VMLXResponseError) as raised:
            Qwen214Client(
                "http://127.0.0.1:18137", opener=opener
            ).chat_json([{"role": "user", "content": "synthetic"}])
        self.assertNotIsInstance(raised.exception, VMLXRetryableResponseError)

        non_object = completion("[]", "stop")
        opener = ScriptedOpener(
            [FakeResponse(json.dumps(non_object).encode())]
        )
        with self.assertRaises(VMLXResponseError) as raised:
            Qwen214Client(
                "http://127.0.0.1:18137", opener=opener
            ).chat_json([{"role": "user", "content": "synthetic"}])
        self.assertNotIsInstance(raised.exception, VMLXRetryableResponseError)
        self.assertNotIn("JSON", str(raised.exception))


class Qwen214IdleObservationTests(unittest.TestCase):
    def test_wall_clock_forward_jump_cannot_shorten_monotonic_idle_gate(self) -> None:
        class Client:
            @staticmethod
            def health():
                return idle_health()

        with tempfile.TemporaryDirectory() as directory:
            store = Qwen214IdleObservationStore(
                Path(directory) / "idle.json",
                boot_id="boot-A",
            )
            with (
                patch(
                    "feishu_archive.qwen214.time.monotonic",
                    side_effect=[1000.0, 1015.0, 1031.0, 1060.0],
                ),
                patch(
                    "feishu_archive.qwen214.time.time",
                    side_effect=[1000.0, 1015.0, 1061.0, 1090.0],
                ) as wall_clock,
            ):
                first = store.probe(Client())
                second = store.probe(Client())
                third = store.probe(Client())
                fourth = store.probe(Client())

            self.assertFalse(first["ready"])
            self.assertFalse(second["ready"])
            self.assertFalse(third["ready"])
            self.assertEqual(third["summary"]["idle_seconds"], 31.0)
            self.assertTrue(fourth["ready"])
            wall_clock.assert_not_called()

    def test_legacy_wall_clock_observation_is_invalidated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "idle.json"
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "observations": {
                            "legacy": {
                                "boot_id": "boot-A",
                                "zero_since": 1.0,
                                "last_sample": 10_000.0,
                                "samples": 99,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            observed = Qwen214IdleObservationStore(
                path,
                boot_id="boot-A",
            ).observe(idle_health(), now_seconds=1000.0)

            self.assertFalse(observed["ready"])
            self.assertEqual(observed["summary"]["idle_seconds"], 0.0)
            self.assertEqual(observed["summary"]["idle_samples"], 1)
            self.assertEqual(json.loads(path.read_text())["version"], 2)

    def test_stable_counters_survive_instances_and_require_sixty_seconds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "idle.json"
            health = idle_health()
            first = Qwen214IdleObservationStore(path, boot_id="boot-A").observe(
                health, now_seconds=1000
            )
            second = Qwen214IdleObservationStore(path, boot_id="boot-A").observe(
                health, now_seconds=1030
            )
            third = Qwen214IdleObservationStore(path, boot_id="boot-A").observe(
                health, now_seconds=1060
            )
            self.assertFalse(first["ready"])
            self.assertFalse(second["ready"])
            self.assertTrue(third["ready"])
            self.assertEqual(third["summary"]["idle_samples"], 3)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_short_request_between_zero_samples_and_series_changes_reset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "idle.json"
            store = Qwen214IdleObservationStore(path, boot_id="boot-A")
            before = idle_health()
            store.observe(before, now_seconds=1000)
            store.observe(before, now_seconds=1030)
            after = idle_health(
                prompt_tokens=1210,
                generation_tokens=305,
                successes={
                    "stop": 11.0,
                    "length": 2.0,
                    "abort": 0.0,
                    "error": 0.0,
                    "repetition": 0.0,
                },
            )
            changed = store.observe(after, now_seconds=1060)
            self.assertFalse(changed["ready"])
            self.assertEqual(changed["reason"], "qwen214_activity_changed")
            self.assertEqual(changed["summary"]["idle_seconds"], 0)
            self.assertEqual(changed["summary"]["idle_samples"], 1)
            self.assertFalse(store.observe(after, now_seconds=1090)["ready"])
            self.assertTrue(store.observe(after, now_seconds=1120)["ready"])

            decreased = idle_health(prompt_tokens=1, generation_tokens=1)
            self.assertEqual(
                store.observe(decreased, now_seconds=1121)["reason"],
                "qwen214_activity_changed",
            )
            new_series = idle_health(
                prompt_tokens=1,
                generation_tokens=1,
                successes={"stop": 10.0, "synthetic-new-reason": 0.0},
            )
            self.assertEqual(
                store.observe(new_series, now_seconds=1122)["reason"],
                "qwen214_activity_changed",
            )
            removed_series = idle_health(
                prompt_tokens=1,
                generation_tokens=1,
                successes={"stop": 10.0},
            )
            self.assertEqual(
                store.observe(removed_series, now_seconds=1123)["reason"],
                "qwen214_activity_changed",
            )

    def test_busy_and_http_protocol_failure_clear_persisted_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "idle.json"
            store = Qwen214IdleObservationStore(path, boot_id="boot-A")
            health = idle_health()
            store.observe(health, now_seconds=1000)
            store.observe(health, now_seconds=1030)
            busy = store.observe(idle_health(running=1), now_seconds=1031)
            self.assertEqual(busy["state"], "busy")
            restarted = store.observe(health, now_seconds=1032)
            self.assertEqual(restarted["summary"]["idle_samples"], 1)
            store.observe(health, now_seconds=1062)

            client = Qwen214Client(
                "http://127.0.0.1:18137",
                opener=ScriptedOpener([http.client.BadStatusLine("synthetic bad status")]),
            )
            failed = store.probe(client, now_seconds=1063)
            self.assertEqual(failed["reason"], "qwen214_probe_failed")
            after_failure = store.observe(health, now_seconds=1064)
            self.assertEqual(after_failure["summary"]["idle_samples"], 1)

    def test_corrupt_cache_boot_clock_and_sample_gap_restart_idle_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "idle.json"
            health = idle_health()
            store = Qwen214IdleObservationStore(path, boot_id="boot-A")
            store.observe(health, now_seconds=1000)
            store.observe(health, now_seconds=1030)

            cached = json.loads(path.read_text(encoding="utf-8"))
            observation = next(iter(cached["observations"].values()))
            observation["zero_since"] = float("-inf")
            path.write_text(json.dumps(cached), encoding="utf-8")
            corrupt = store.observe(health, now_seconds=1060)
            self.assertFalse(corrupt["ready"])
            self.assertEqual(corrupt["summary"]["idle_samples"], 1)
            self.assertEqual(corrupt["summary"]["idle_seconds"], 0)

            store.observe(health, now_seconds=1090)
            bool_samples = json.loads(path.read_text(encoding="utf-8"))
            next(iter(bool_samples["observations"].values()))["samples"] = True
            path.write_text(json.dumps(bool_samples), encoding="utf-8")
            invalid_samples = store.observe(health, now_seconds=1120)
            self.assertFalse(invalid_samples["ready"])
            self.assertEqual(invalid_samples["summary"]["idle_samples"], 1)

            rebooted = Qwen214IdleObservationStore(path, boot_id="boot-B").observe(
                health, now_seconds=1150
            )
            self.assertEqual(rebooted["summary"]["idle_samples"], 1)
            clock_rollback = Qwen214IdleObservationStore(
                path, boot_id="boot-B"
            ).observe(health, now_seconds=1149)
            self.assertEqual(clock_rollback["summary"]["idle_samples"], 1)
            long_gap = Qwen214IdleObservationStore(path, boot_id="boot-B").observe(
                health, now_seconds=1190
            )
            self.assertEqual(long_gap["summary"]["idle_samples"], 1)


if __name__ == "__main__":
    unittest.main()
