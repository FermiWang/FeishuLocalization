#!/usr/bin/env python3
"""Local credential enrollment and explicit synthetic verification for Feishu 214."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import termios
import time

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from feishu_archive.config import DEFAULT_QWEN214_MODEL as MODEL
from feishu_archive.inference_api import APIError, KEYCHAIN_ACCOUNT, PRINCIPAL, open_api
from feishu_archive.keychain import KEYCHAIN_SERVICE

# Frozen protocol. Neither caller time nor retry count may change this request.
# Omitting dispatch_before leaves the first submission's deadline to the server.
_KEY = "feishu-archive-insights:v21:enrollment:1"
_EXPECTED = {"ok": True}
_REQUEST = {
    "model": MODEL, "n": 1, "stream": False, "max_tokens": 64, "temperature": 0,
    "messages": [{"role": "user", "content": 'Reply with exactly this JSON object: {"ok":true}'}],
    "response_format": {"type": "json_object"}, "reasoning_effort": "none",
    "thinking_token_budget": 0, "include_reasoning": False,
    "chat_template_kwargs": {"enable_thinking": False},
}
_ENVELOPE = {
    "stage": "daily_map", "path": "/v1/chat/completions", "request": _REQUEST,
    "execution_timeout_seconds": 120,
}
_SHA = hashlib.sha256(json.dumps(
    _REQUEST, sort_keys=True, ensure_ascii=False, separators=(",", ":")
).encode()).hexdigest()
_FINAL = {"succeeded", "expired", "cancelled", "failed", "interrupted"}


class Stop(Exception):
    """Local, non-sensitive reason only."""


def require(ok, reason):
    if not ok:
        raise Stop(reason)


def read_token(stream):
    tty = stream.isatty()
    if tty:
        fd = stream.fileno()
        old = termios.tcgetattr(fd)
        silent = old.copy()
        silent[3] &= ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSAFLUSH, silent)
    try:
        if tty:
            print("请粘贴单行专用凭据并回车，输入不回显。", file=sys.stderr, flush=True)
        token = stream.readline(4099).removesuffix(b"\n").removesuffix(b"\r")
        require(re.fullmatch(rb"[!-~]{32,4096}", token), "凭据格式不正确，未写入。")
        return token
    finally:
        if tty:
            termios.tcsetattr(fd, termios.TCSAFLUSH, old)


def store_token(token, replace=False):
    # security's interactive parser consumes a private pipe. Neither argv nor
    # interactive command syntax receives unescaped user data. No -A or shell.
    security = "/usr/bin/security"
    read = [security, "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT]
    opts = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    exists = subprocess.run(read, stdin=subprocess.DEVNULL, **opts).returncode
    require(exists in (0, 44), "无法检查专用钥匙串账户。")
    require(exists != 0 or replace, "专用账户已存在，请核验。轮换时才可指定 --replace。")
    update = "-U " if replace else ""
    line = f"add-generic-password {update}-s {KEYCHAIN_SERVICE} -a {KEYCHAIN_ACCOUNT} -X "
    data = line.encode("ascii") + token.hex().encode("ascii") + b"\n"
    result = subprocess.run([security, "-i"], input=data, **opts)
    require(result.returncode == 0, "钥匙串写入未确认。")
    checked = subprocess.run(read + ["-w"], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    require(checked.returncode == 0 and hmac.compare_digest(checked.stdout.rstrip(b"\n"), token),
            "钥匙串回读不一致，请核对，勿自动重试。")


def check_status(api):
    status = api.status()
    items = [b for b in status["backends"] if isinstance(b, dict) and b.get("id") == "214"]
    require(len(items) == 1 and items[0].get("model") == MODEL, "214 模型不匹配。")
    backend = items[0]
    require(status.get("maintenance_paused") is False, "正在维护或维护状态未知。")
    require(backend.get("healthy") is True and backend.get("guard_ok") is True,
            "健康或硬件保护条件未满足。")
    observed = backend.get("observed_at")
    require(type(observed) in (float, int) and -5 <= time.time() - observed <= 30,
            "214 健康快照过期或时钟不一致。")
    cap = backend.get("effective_cap")
    require(type(cap) is int and 0 < cap <= 16, "214 当前无可用上限。")
    return status["jobs"], cap


def synthetic(api, jobs, wait):
    # No automatic second attempt, cancellation or change of identity/key.
    require(all(j.get("state") in _FINAL or j.get("original_sha256") == _SHA for j in jobs),
            "已有其他未结请求，请先完成对账。")
    receipt = api.submit(_KEY, _ENVELOPE)
    job_id = receipt["job_id"]
    until = time.monotonic() + wait
    while True:
        job = api.get(job_id)
        require(job.get("principal") == PRINCIPAL and job.get("job_id") == job_id
                and job.get("esg_eligible") is False and job.get("original_sha256") == _SHA
                and job.get("model") == MODEL, "身份、路由或请求摘要不匹配。")
        if job["state"] == "succeeded":
            require(job.get("backend") == "214", "结果后端不匹配。")
            break
        require(job["state"] in ("queued", "reserved", "dispatching", "running", "result_staged"),
                "任务结果不确定或未成功，请按原键核实，禁止换键补发。")
        remaining = until - time.monotonic()
        if remaining <= 0:
            return "pending"
        time.sleep(min(5, remaining))
    result = api.result(job_id)
    choices = result.get("choices")
    require(result.get("model") == MODEL and isinstance(choices, list) and len(choices) == 1,
            "结果模型或候选数量不符。")
    choice = choices[0]
    require(isinstance(choice, dict) and choice.get("finish_reason") == "stop",
            "合成结果未正常结束。")
    message = choice.get("message")
    require(isinstance(message, dict) and not message.get("refusal"), "合成结果被拒绝。")
    content = message.get("content")
    require(isinstance(content, str) and re.fullmatch(r'\s*\{\s*"ok"\s*:\s*true\s*\}\s*', content)
            and json.loads(content) == _EXPECTED, "合成结果校验未通过。")
    return "created" if receipt["created"] else "replayed"


def offline_test():
    """No OS keychain, network, queue, archive, files or persistent state."""
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import patch

    sample = b"synthetic-only." * 4
    require(read_token(BytesIO(sample + b"\n")) == sample, "stdin")
    with patch.object(subprocess, "run", side_effect=[
        SimpleNamespace(returncode=44), SimpleNamespace(returncode=0),
        SimpleNamespace(returncode=0, stdout=sample + b"\n"),
    ]) as runner:
        store_token(sample)
        call = runner.call_args_list[1]
        require(call.args[0] == ["/usr/bin/security", "-i"] and
                sample.hex().encode() in call.kwargs["input"], "private pipe")

    class Fake:
        calls = 0

        def status(self):
            return {"jobs": [], "maintenance_paused": False, "backends": [
                {"id": "214", "model": MODEL, "healthy": True, "guard_ok": True,
                 "effective_cap": 16, "observed_at": time.time()}]}

        def submit(self, key, envelope):
            require(key == _KEY and envelope == _ENVELOPE, "idempotency")
            self.calls += 1
            return {"job_id": "a" * 32, "created": self.calls == 1}

        def get(self, ident):
            return {"job_id": ident, "principal": PRINCIPAL, "model": MODEL,
                    "original_sha256": _SHA, "backend": "214", "esg_eligible": False,
                    "state": "queued" if self.calls == 1 else "succeeded"}

        def result(self, ident):
            return {"model": MODEL, "choices": [
                {"finish_reason": "stop", "message": {"content": '{"ok":true}'}}]}

    fake = Fake()
    jobs, _ = check_status(fake)
    require(fake.calls == 0, "status submitted a job")
    require(synthetic(fake, jobs, 0) == "pending", "pending")
    require(synthetic(fake, jobs, 0) == "replayed", "replay")


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        # Never echo accidental secrets in invalid command-line input.
        self.exit(2, "参数错误。请使用 --help，勿在命令行参数中传入凭据。\n")


def main():
    parser = Parser(description="飞书 214 专用身份录入与验证。不会修改中央配置或启动日报。")
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("offline-test", help="纯合成自测，不访问网络及钥匙串")
    store = sub.add_parser("store-token", help="仅从标准输入写入当前用户专用钥匙串账户")
    store.add_argument("--stdin", action="store_true", required=True)
    store.add_argument("--replace", action="store_true", help="明确允许轮换已有专用凭据")
    sub.add_parser("status", help="只读认证状态检查，绝不提交推理")
    smoke = sub.add_parser("smoke", help="显式提交或按原键查询一份固定合成任务")
    smoke.add_argument("--submit", action="store_true", required=True)
    smoke.add_argument("--wait-seconds", type=int, default=180, help="本地轮询时限，0 到 900")
    args = parser.parse_args()
    if args.mode == "offline-test":
        offline_test()
        print("离线验证通过。未连接 214 或真实钥匙串。")
        return 0
    require(sys.platform == "darwin" and os.getuid() != 0, "请在阅读器用户的 macOS 登录会话执行。")
    if args.mode == "store-token":
        store_token(read_token(sys.stdin.buffer), args.replace)
        print("专用钥匙串凭据已写入并回读一致。尚未验证服务端身份。")
        return 0
    if args.mode == "smoke":
        require(0 <= args.wait_seconds <= 900, "轮询时限不合规。")
    with open_api() as api:
        jobs, cap = check_status(api)
        print(f"认证状态接口通过，214 有效上限 {cap}，本身份近期任务 {len(jobs)}。")
        if args.mode == "status":
            print("未提交推理。空列表不能证明身份或写权限。")
            return 0
        outcome = synthetic(api, jobs, args.wait_seconds)
    if outcome == "pending":
        print("任务仍在排队或执行。保留原键，稍后重跑完全相同的命令。")
        return 3
    verb = "新提交" if outcome == "created" else "复用原任务"
    print(f"合成验证通过，{verb}。已核验主体、任务、模型、后端、摘要和响应。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Stop as exc:
        print(str(exc), file=sys.stderr)
    except APIError as exc:
        print(f"214 接口异常 HTTP {exc.status}，代码 {exc.code}。请按原键对账。", file=sys.stderr)
    except KeyboardInterrupt:
        print("已中止本地检查，远端任务可能仍在执行。", file=sys.stderr)
    except Exception:
        print("未能确认结果，请检查本地环境与原任务，勿自动创建新请求。", file=sys.stderr)
    sys.exit(1)
