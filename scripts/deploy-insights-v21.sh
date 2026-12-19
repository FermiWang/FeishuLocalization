#!/bin/bash
# Existing macOS 0.6.4 installation only. Use the logged-in reader account.
# Wrappers may call /bin/bash "$DIR/scripts/deploy-insights-v21.sh" install
# from any working directory. No sudo, git, shell profile or credentials needed.
set -eu
umask 077
case "${1:-}" in
  preflight|install|rollback|status) [ "$#" -eq 1 ] || exit 2 ;;
  *) echo "Usage: $0 preflight|install|status|rollback"; exit 2 ;;
esac
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
PYTHON=$(command -v python3 || true)
if [ -x /usr/local/bin/python3 ]; then PYTHON=/usr/local/bin/python3; fi
if [ -z "$PYTHON" ]; then echo "需要可用的 Python 3.11 或更高版本。" >&2; exit 1; fi
exec "$PYTHON" -IBu - "$ROOT" "$1" <<'PY'
import contextlib
import ctypes
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib

SOURCE, ACTION = Path(sys.argv[1]), sys.argv[2]
HOME = Path.home()
ARCHIVE = Path(os.environ.get("FEISHU_ARCHIVE_DIR") or HOME/"Library/Application Support/Feishu Archive").resolve()
LIVE = ARCHIVE/"runtime"
AGENTS = HOME/"Library/LaunchAgents"
BACKUPS = ARCHIVE/"deploy-backups"
CURRENT = BACKUPS/"insights-v21-current.json"
DOMAIN = f"gui/{os.getuid()}"
READER = "com.fermiwang.feishu-archive"
OLD = (READER+"-insights", READER+"-insights-backfill")
WORKER = READER+"-insights-worker"
SYNC = tuple(READER+s for s in ("-sync", "-wiki-sync", "-mail-sync", "-meeting-records-sync"))
PACKAGE = Path("src/feishu_archive")
ENTRY = Path("bin/feishu-archive")
PROJECT = Path("pyproject.toml")
PKG_INFO = Path("src/feishu_archive.egg-info/PKG-INFO")
# Digest of tracked package files and unchanged launcher from f5a8eb4.
BASE = "490da459152cbf95d5945e13577ae33d1b28cdf4d0aed61cc6de33015d64b185"
BIN = "13633dde6c03cd0451409b671d00c1320a39ed0f46bc39942effe411f5871350"
BASE_PROJECT = "d515e569a7dd6e231546b4732b8279bd14167ab41e84370784ff33010c7eef0e"

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def sha(data):
    return hashlib.sha256(data).hexdigest()

def inventory(package):
    require(package.is_dir() and not package.is_symlink(), f"无效运行包 {package}")
    result = {}
    for path in package.rglob("*"):
        rel = path.relative_to(package)
        if "__pycache__" in rel.parts or path.name == ".DS_Store":
            continue
        require(not path.is_symlink(), f"包内存在链接 {rel}")
        if not path.is_dir():
            require(path.is_file() and path.suffix in (".py", ".js", ".html", ".css", ".svg"),
                    f"包内存在未识别文件 {rel}")
            result[rel.as_posix()] = sha(path.read_bytes())
    return result

def digest(package):
    files = inventory(package)
    return sha("".join(name+" "+files[name]+"\n" for name in sorted(files)).encode())

def copy_package(src, dst):
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
    require(digest(src) == digest(dst), "运行包复制校验失败")

def atomic_write(path, data, mode=0o600):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)

def exchange(other):
    # RENAME_SWAP is atomic on macOS. Never fall back to removing a live directory.
    swap = ctypes.CDLL(None, use_errno=True).renamex_np
    swap.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    swap.restype = ctypes.c_int
    if swap(os.fsencode(LIVE/PACKAGE), os.fsencode(other), 2):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))

def plist(label):
    return AGENTS/(label+".plist")

def launch(*args):
    result = subprocess.run(["/bin/launchctl", *args], capture_output=True,
                            text=True, timeout=35, stdin=subprocess.DEVNULL)
    if result.returncode:
        if args[0] == "print" and result.returncode == 113:
            return ""
        raise RuntimeError(f"launchctl {args[0]} {args[-1]} 失败，退出码 {result.returncode}")
    return result.stdout

def state(label):
    return launch("print", DOMAIN+"/"+label)

def pid(label):
    m = re.search(r"(?m)^\s*pid = (\d+)\s*$", state(label))
    return m[1] if m else None

def stop(label):
    if not state(label):
        return
    launch("bootout", DOMAIN+"/"+label)
    for _ in range(40):
        if not state(label):
            return
        time.sleep(0.25)
    raise RuntimeError(f"服务未退出 {label}")

def start(label):
    launch("enable", DOMAIN+"/"+label)
    if not state(label):
        launch("bootstrap", DOMAIN, str(plist(label)))
    require(state(label), f"注册失败 {label}")

def check_reader():
    for _ in range(25):
        con = http.client.HTTPConnection("127.0.0.1", 8765, timeout=3)
        try:
            if pid(READER):
                con.request("GET", "/api/status")
                response = con.getresponse()
                if response.status == 200 and isinstance(json.load(response), dict):
                    return
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            con.close()
        time.sleep(0.5)
    raise RuntimeError("阅读器未通过 /api/status 检查")

def check_worker():
    last = None
    for _ in range(15):
        current = pid(WORKER)
        if current and current == last:
            return
        last = current
        time.sleep(2)
    raise RuntimeError("新调度进程未稳定启动")

def launch_env():
    cfg = plistlib.loads(plist(READER).read_bytes())
    env = cfg["EnvironmentVariables"]
    exe = env["FEISHU_ARCHIVE_PYTHON"]
    require(os.path.isabs(exe) and os.access(exe, os.X_OK), "原阅读器 Python 不可用")
    return {"PATH": env["PATH"], "FEISHU_ARCHIVE_PYTHON": exe,
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}

def probe(runtime, option):
    # No shell startup files, implicit PYTHONPATH, or report data in deployment logs.
    env = {key: os.environ[key] for key in ("HOME", "TMPDIR", "USER", "LOGNAME", "LANG")
           if key in os.environ}
    env.update(launch_env())
    result = subprocess.run(["/bin/sh", str(runtime/ENTRY), "--archive-dir", str(ARCHIVE),
                             "insights-worker", option], cwd=runtime, env=env, timeout=180,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    if option == "--safe-stop-check":
        require(result.returncode == 0, "异步请求尚未结清或状态未知，保留新调度，结清后重试 rollback。")
    else:
        require(result.returncode == 0, "新调度预检失败，请检查本机专属身份、SSH 和模型服务。")

def worker_config():
    return plistlib.dumps({
        "Label": WORKER, "WorkingDirectory": str(LIVE),
        "ProgramArguments": [str(LIVE/ENTRY), "--archive-dir", str(ARCHIVE),
                             "insights-worker", "--loop"],
        "EnvironmentVariables": launch_env(), "ProcessType": "Background",
        "KeepAlive": True, "RunAtLoad": True, "ThrottleInterval": 30,
        "ExitTimeOut": 45, "Umask": 0o077,
        "StandardOutPath": str(ARCHIVE/"logs/insights-worker.log"),
        "StandardErrorPath": str(ARCHIVE/"logs/insights-worker.error.log"),
    })

@contextlib.contextmanager
def locked(path, wait):
    # Never truncate an existing lock or interrupt an active analysis.
    with path.open("a+b") as f:
        until = time.monotonic()+wait
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                require(time.monotonic() < until, f"{path.name} 正忙，请等本次任务结束后重试。")
                time.sleep(0.5)
        yield

def precheck():
    require(not CURRENT.exists(), "已有部署记录，请先查看 status 或使用 rollback。")
    require(not plist(WORKER).exists() and not state(WORKER), "检测到其他统一调度实例。")
    require(digest(LIVE/PACKAGE) == BASE, "运行包已变化，与 f5a8eb4 基线不符。")
    require(sha((LIVE/PROJECT).read_bytes()) == BASE_PROJECT, "原版本声明不符合基线。")
    for label, command in zip((READER, *OLD), ("serve", "insights-run", "insights-backfill-step")):
        cfg = plistlib.loads(plist(label).read_bytes())
        require(cfg["Label"] == label and cfg["ProgramArguments"][:4] ==
                [str(LIVE/ENTRY), "--archive-dir", str(ARCHIVE), command]
                and str(plist(label)) in state(label), f"服务基线不符 {label}")
    check_reader()

def candidate(stage):
    require(sha((SOURCE/ENTRY).read_bytes()) == BIN, "候选启动器与基线不一致。")
    (stage/ENTRY).parent.mkdir()
    shutil.copyfile(LIVE/ENTRY, stage/ENTRY)
    (stage/ENTRY).chmod(0o700)
    project = (SOURCE/PROJECT).read_bytes()
    details = tomllib.loads(project.decode())["project"]
    require(details["name"] == "feishu-archive" and details["version"] == "0.6.5",
            "候选包必须为 Feishu Archive 0.6.5。")
    atomic_write(stage/PROJECT, project, 0o644)
    if (LIVE/PKG_INFO).exists():
        info = (LIVE/PKG_INFO).read_bytes()
        require(b"\nVersion: 0.6.4\n" in info, "运行时包元数据版本与基线不符。")
        (stage/PKG_INFO).parent.mkdir(parents=True)
        atomic_write(stage/PKG_INFO, info.replace(b"\nVersion: 0.6.4\n",
                     b"\nVersion: 0.6.5\n", 1), 0o644)
    copy_package(SOURCE/PACKAGE, stage/PACKAGE)
    files = inventory(stage/PACKAGE)
    require(files.keys() >= inventory(LIVE/PACKAGE).keys(), "候选包遗漏现有模块或静态资源。")
    require({"daily_worker.py", "dispatch_state.py", "inference_api.py"} <= files.keys(),
            "统一调度模块不完整。")
    for name in files:
        if name.endswith(".py"):
            compile((stage/PACKAGE/name).read_bytes(), name, "exec")
    probe(stage, "--preflight")
    probe(stage, "--safe-stop-check")
    return digest(stage/PACKAGE)

def remember(backup, phase):
    atomic_write(CURRENT, json.dumps({"backup": backup.name, "phase": phase}).encode())

def check_sync(labels):
    for label in labels:
        require(state(label), f"原同步任务未加载 {label}")

def rollback():
    data = json.loads(CURRENT.read_text())
    name = data["backup"]
    require(re.fullmatch(r"insights-v21-[A-Za-z0-9_-]+", name), "备份名称无效。")
    backup = BACKUPS/name
    info = json.loads((backup/"manifest.json").read_text())
    require(digest(backup/PACKAGE) == BASE, "原始运行包备份校验失败。")
    for rel in info["meta"]:
        require(Path(rel) in (PROJECT, PKG_INFO) and
                sha((backup/rel).read_bytes()) == info["meta"][rel]["old"] and
                sha((LIVE/rel).read_bytes()) in info["meta"][rel].values(),
                "版本声明或备份已发生变化，请核对。")
    for label, expected in info["plists"].items():
        require(sha((backup/plist(label).name).read_bytes()) == expected and
                sha(plist(label).read_bytes()) == expected, f"原服务定义已更改 {label}")
    require(digest(LIVE/PACKAGE) in (BASE, info["new"]), "运行包已变化，请先核对版本。")
    require(not plist(WORKER).exists() or sha(plist(WORKER).read_bytes()) == info["worker"],
            "统一调度服务定义已更改，请核对。")
    with locked(ARCHIVE/"insights.lock", 90):
        if digest(LIVE/PACKAGE) == info["new"]:
            probe(LIVE, "--safe-stop-check")
            stop(WORKER)
            try:
                probe(LIVE, "--safe-stop-check")
            except BaseException:
                if plist(WORKER).exists():
                    start(WORKER)
                raise
        require(not state(WORKER), "新调度仍在运行，禁止启动旧调度。")
        plist(WORKER).unlink(missing_ok=True)
        if digest(LIVE/PACKAGE) != BASE:
            with tempfile.TemporaryDirectory(dir=ARCHIVE) as tmp:
                restored = Path(tmp)/"restored"
                copy_package(backup/PACKAGE, restored)
                stop(READER)
                exchange(restored)
        for rel in info["meta"]:
            if sha((LIVE/rel).read_bytes()) != info["meta"][rel]["old"]:
                atomic_write(LIVE/rel, (backup/rel).read_bytes(), 0o644)
        require(digest(LIVE/PACKAGE) == BASE, "回退运行包校验失败。")
        start(READER)
        check_reader()
        for label in OLD:
            start(label)
        check_sync(info["sync"])
        CURRENT.unlink()
    print(f"已恢复原阅读器和两项洞察任务，保留全部业务数据与备份 {backup}")

def install(stage, new):
    worker = worker_config()
    backup = Path(tempfile.mkdtemp(prefix="insights-v21-", dir=BACKUPS))
    copy_package(LIVE/PACKAGE, backup/PACKAGE)
    require(digest(backup/PACKAGE) == BASE, "备份时运行包发生变化。")
    meta = {}
    for rel in (PROJECT, PKG_INFO):
        if (stage/rel).exists():
            original = (LIVE/rel).read_bytes()
            (backup/rel).parent.mkdir(parents=True, exist_ok=True)
            atomic_write(backup/rel, original)
            meta[str(rel)] = dict(old=sha(original), new=sha((stage/rel).read_bytes()))
    plists = {}
    for label in (READER, *OLD):
        original = plist(label).read_bytes()
        atomic_write(backup/plist(label).name, original)
        plists[label] = sha(original)
    active_sync = [label for label in SYNC if state(label)]
    manifest = dict(new=new, old=BASE, plists=plists, meta=meta, worker=sha(worker), sync=active_sync)
    atomic_write(backup/"manifest.json", json.dumps(manifest, indent=2).encode())
    print(f"回退包已保留在 {backup}")
    try:
        with locked(ARCHIVE/"insights.lock", 90):
            require(digest(LIVE/PACKAGE) == BASE and digest(stage/PACKAGE) == new,
                    "切换前文件发生变化。")
            remember(backup, "installing")
            for label in OLD:
                launch("disable", DOMAIN+"/"+label)
                stop(label)
            stop(READER)
            exchange(stage/PACKAGE)
            for rel in meta:
                atomic_write(LIVE/rel, (stage/rel).read_bytes(), 0o644)
                require(sha((LIVE/rel).read_bytes()) == meta[rel]["new"], "版本声明校验失败。")
            require(digest(LIVE/PACKAGE) == new, "已安装运行包校验失败。")
            start(READER)
            check_reader()
            check_sync(active_sync)
            require(not any(state(label) for label in OLD), "原洞察任务仍在运行。")
            atomic_write(plist(WORKER), worker)
        # No legacy trigger remains. Release the per-pass lock before the
        # first worker tick, while retaining the separate deployment lock.
        start(WORKER)
        check_worker()
        remember(backup, "installed")
    except BaseException:
        if CURRENT.exists():
            print("部署未完成，正在尝试自动回退。", file=sys.stderr)
            try:
                rollback()
            except BaseException as problem:
                print(f"未完成回退，请保留备份并用 status 核查，再执行 rollback。{problem}",
                      file=sys.stderr)
        raise
    print("已切换到单一常驻调度，阅读器已通过检查。日报发布需另行核验。")

def main():
    require(sys.platform == "darwin" and sys.version_info >= (3, 11), "需要 macOS 和 Python 3.11+。")
    require(os.getuid() != 0 and ARCHIVE.is_dir(), "请在已安装的阅读器用户会话内执行。")
    if ACTION == "status":
        print("运行包", digest(LIVE/PACKAGE))
        print("部署状态", CURRENT.read_text() if CURRENT.exists() else "未安装或已回退")
        for label in (READER, *OLD, WORKER, *SYNC):
            print(label, ("已加载 PID "+str(pid(label) or "待命")) if state(label) else "未加载")
        return
    require(sha((LIVE/ENTRY).read_bytes()) == BIN and os.access(LIVE/ENTRY, os.X_OK),
            "原启动器与基线不符。")
    require(hasattr(ctypes.CDLL(None), "renamex_np"), "此主机不支持原子交换。")
    if ACTION == "preflight":
        precheck()
        with tempfile.TemporaryDirectory(dir=ARCHIVE) as tmp:
            print("预检通过，候选包", candidate(Path(tmp)))
        return
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    with locked(BACKUPS/"insights-v21-deploy.lock", 0):
        if ACTION == "rollback":
            require(CURRENT.exists(), "未找到待回退的部署记录。")
            rollback()
        else:
            precheck()
            with tempfile.TemporaryDirectory(dir=ARCHIVE) as tmp:
                stage = Path(tmp)
                install(stage, candidate(stage))

def interrupted(signum, frame):
    raise InterruptedError(f"收到中止信号 {signum}")

for sig in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(sig, interrupted)
try:
    main()
except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
    print(f"操作未完成。{exc}", file=sys.stderr)
    sys.exit(1)
PY
