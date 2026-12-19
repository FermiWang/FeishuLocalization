#!/bin/sh
set -eu

SERVICE_LABEL="com.fermiwang.feishu-archive"
SYNC_LABEL="com.fermiwang.feishu-archive-sync"
WIKI_SYNC_LABEL="com.fermiwang.feishu-archive-wiki-sync"
MAIL_SYNC_LABEL="com.fermiwang.feishu-archive-mail-sync"
MEETING_SYNC_LABEL="com.fermiwang.feishu-archive-meeting-records-sync"
INSIGHTS_LABEL="com.fermiwang.feishu-archive-insights"
INSIGHTS_BACKFILL_LABEL="com.fermiwang.feishu-archive-insights-backfill"
PROJECT_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
ARCHIVE_DIR=${FEISHU_ARCHIVE_DIR:-"$HOME/Library/Application Support/Feishu Archive"}
RUNTIME_DIR="$ARCHIVE_DIR/runtime"
LOG_DIR="$ARCHIVE_DIR/logs"
SERVICE_PLIST_PATH="$HOME/Library/LaunchAgents/$SERVICE_LABEL.plist"
SYNC_PLIST_PATH="$HOME/Library/LaunchAgents/$SYNC_LABEL.plist"
WIKI_SYNC_PLIST_PATH="$HOME/Library/LaunchAgents/$WIKI_SYNC_LABEL.plist"
MAIL_SYNC_PLIST_PATH="$HOME/Library/LaunchAgents/$MAIL_SYNC_LABEL.plist"
MEETING_SYNC_PLIST_PATH="$HOME/Library/LaunchAgents/$MEETING_SYNC_LABEL.plist"
INSIGHTS_PLIST_PATH="$HOME/Library/LaunchAgents/$INSIGHTS_LABEL.plist"
INSIGHTS_BACKFILL_PLIST_PATH="$HOME/Library/LaunchAgents/$INSIGHTS_BACKFILL_LABEL.plist"
PYTHON_BIN=$(command -v python3)
INSIGHTS_BACKFILL_INTERVAL_SECONDS=$(PYTHONPATH="$PROJECT_ROOT/src" "$PYTHON_BIN" -c 'from feishu_archive.config import DEFAULT_INSIGHTS_BACKFILL_INTERVAL_SECONDS; print(DEFAULT_INSIGHTS_BACKFILL_INTERVAL_SECONDS)')
INSIGHTS_TIMEZONE=$(PYTHONPATH="$PROJECT_ROOT/src" "$PYTHON_BIN" -c 'from feishu_archive.config import DEFAULT_INSIGHTS_TIMEZONE; print(DEFAULT_INSIGHTS_TIMEZONE)')
INSIGHTS_PROVIDER=$(PYTHONPATH="$PROJECT_ROOT/src" "$PYTHON_BIN" -c 'from feishu_archive.config import DEFAULT_INSIGHTS_PROVIDER; print(DEFAULT_INSIGHTS_PROVIDER)')
INSIGHTS_MODEL=$(PYTHONPATH="$PROJECT_ROOT/src" "$PYTHON_BIN" -c 'from feishu_archive.config import DEFAULT_INSIGHTS_MODEL; print(DEFAULT_INSIGHTS_MODEL)')
INSIGHTS_DAILY_LOCAL_PORT=$(PYTHONPATH="$PROJECT_ROOT/src" "$PYTHON_BIN" -c 'from feishu_archive.config import DEFAULT_QWEN214_DAILY_LOCAL_PORT; print(DEFAULT_QWEN214_DAILY_LOCAL_PORT)')
INSIGHTS_BACKFILL_LOCAL_PORT=$(PYTHONPATH="$PROJECT_ROOT/src" "$PYTHON_BIN" -c 'from feishu_archive.config import DEFAULT_QWEN214_BACKFILL_LOCAL_PORT; print(DEFAULT_QWEN214_BACKFILL_LOCAL_PORT)')
INSIGHTS_MIN_IDLE_SECONDS=$(PYTHONPATH="$PROJECT_ROOT/src" "$PYTHON_BIN" -c 'from feishu_archive.config import DEFAULT_INSIGHTS_BACKFILL_MIN_IDLE_SECONDS; print(DEFAULT_INSIGHTS_BACKFILL_MIN_IDLE_SECONDS)')
MEETING_SYNC_INTERVAL_SECONDS=$(PYTHONPATH="$PROJECT_ROOT/src" "$PYTHON_BIN" -c 'from feishu_archive.config import DEFAULT_MEETING_RECORDS_SYNC_INTERVAL_SECONDS; print(DEFAULT_MEETING_RECORDS_SYNC_INTERVAL_SECONDS)')
USER_DOMAIN="gui/$(id -u)"
INSTALL_INSIGHTS=""
STAGING_DIR=""
BACKUP_DIR=""
TEMP_SERVICE_PLIST=""
TEMP_SYNC_PLIST=""
TEMP_WIKI_SYNC_PLIST=""
TEMP_MAIL_SYNC_PLIST=""
TEMP_MEETING_SYNC_PLIST=""
TEMP_INSIGHTS_PLIST=""
TEMP_INSIGHTS_BACKFILL_PLIST=""
SERVICES_STOPPED=0
INSTALL_COMPLETE=0

usage() {
  cat <<'EOF'
Usage: ./scripts/install-local.sh [--with-insights|--without-insights]

  --with-insights     Install and immediately start daily Insights and backfill.
  --without-insights  Install reader plus chat, Wiki, Mail, and meeting-record sync.

With no option, a new installation defaults to core-only. An existing
installation preserves whether Insights is already installed.
EOF
}

if [ "$#" -gt 1 ]; then
  usage >&2
  exit 2
fi
if [ "$#" -eq 1 ]; then
  case "$1" in
    --with-insights) INSTALL_INSIGHTS=1 ;;
    --without-insights) INSTALL_INSIGHTS=0 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
  esac
fi
if [ -z "$INSTALL_INSIGHTS" ]; then
  if [ -f "$INSIGHTS_PLIST_PATH" ] || [ -f "$INSIGHTS_BACKFILL_PLIST_PATH" ]; then
    INSTALL_INSIGHTS=1
  else
    INSTALL_INSIGHTS=0
  fi
fi

if [ -f "$ARCHIVE_DIR/deploy-backups/insights-v21-current.json" ] || \
   [ -f "$HOME/Library/LaunchAgents/$SERVICE_LABEL-insights-worker.plist" ]; then
  echo "检测到统一调度。请使用 scripts/deploy-insights-v21.sh status 查看状态，避免双重启动。" >&2
  exit 1
fi

restore_plist() {
  backup_name=$1
  destination=$2
  if [ -f "$BACKUP_DIR/plists/$backup_name" ]; then
    install -m 600 "$BACKUP_DIR/plists/$backup_name" "$destination" || true
  else
    rm -f -- "$destination" || true
  fi
}

rollback_install() {
  if [ "$SERVICES_STOPPED" -ne 1 ] || [ "$INSTALL_COMPLETE" -eq 1 ]; then
    return
  fi
  echo "安装未完成，正在恢复上一版运行时与 LaunchAgent。" >&2
  launchctl bootout "$USER_DOMAIN/$SERVICE_LABEL" >/dev/null 2>&1 || true
  launchctl bootout "$USER_DOMAIN/$SYNC_LABEL" >/dev/null 2>&1 || true
  launchctl bootout "$USER_DOMAIN/$WIKI_SYNC_LABEL" >/dev/null 2>&1 || true
  launchctl bootout "$USER_DOMAIN/$MAIL_SYNC_LABEL" >/dev/null 2>&1 || true
  launchctl bootout "$USER_DOMAIN/$MEETING_SYNC_LABEL" >/dev/null 2>&1 || true
  launchctl bootout "$USER_DOMAIN/$INSIGHTS_LABEL" >/dev/null 2>&1 || true
  launchctl bootout "$USER_DOMAIN/$INSIGHTS_BACKFILL_LABEL" >/dev/null 2>&1 || true
  if [ -d "$BACKUP_DIR/runtime" ]; then
    mkdir -p "$RUNTIME_DIR"
    rsync -a --delete "$BACKUP_DIR/runtime/" "$RUNTIME_DIR/" || true
  fi
  restore_plist "$SERVICE_LABEL.plist" "$SERVICE_PLIST_PATH"
  restore_plist "$SYNC_LABEL.plist" "$SYNC_PLIST_PATH"
  restore_plist "$WIKI_SYNC_LABEL.plist" "$WIKI_SYNC_PLIST_PATH"
  restore_plist "$MAIL_SYNC_LABEL.plist" "$MAIL_SYNC_PLIST_PATH"
  restore_plist "$MEETING_SYNC_LABEL.plist" "$MEETING_SYNC_PLIST_PATH"
  restore_plist "$INSIGHTS_LABEL.plist" "$INSIGHTS_PLIST_PATH"
  restore_plist "$INSIGHTS_BACKFILL_LABEL.plist" "$INSIGHTS_BACKFILL_PLIST_PATH"
  for restored_plist in \
    "$SERVICE_PLIST_PATH" \
    "$SYNC_PLIST_PATH" \
    "$WIKI_SYNC_PLIST_PATH" \
    "$MAIL_SYNC_PLIST_PATH" \
    "$MEETING_SYNC_PLIST_PATH" \
    "$INSIGHTS_PLIST_PATH" \
    "$INSIGHTS_BACKFILL_PLIST_PATH"
  do
    if [ -f "$restored_plist" ]; then
      launchctl bootstrap "$USER_DOMAIN" "$restored_plist" >/dev/null 2>&1 || true
    fi
  done
}

cleanup() {
  exit_status=$?
  trap - EXIT
  rollback_install
  if [ -n "$STAGING_DIR" ] && [ -d "$STAGING_DIR" ]; then
    rm -rf -- "$STAGING_DIR"
  fi
  if [ -n "$BACKUP_DIR" ] && [ -d "$BACKUP_DIR" ]; then
    rm -rf -- "$BACKUP_DIR"
  fi
  for temporary_file in \
    "$TEMP_SERVICE_PLIST" \
    "$TEMP_SYNC_PLIST" \
    "$TEMP_WIKI_SYNC_PLIST" \
    "$TEMP_MAIL_SYNC_PLIST" \
    "$TEMP_MEETING_SYNC_PLIST" \
    "$TEMP_INSIGHTS_PLIST" \
    "$TEMP_INSIGHTS_BACKFILL_PLIST"
  do
    if [ -n "$temporary_file" ]; then
      rm -f -- "$temporary_file"
    fi
  done
  exit "$exit_status"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

if ! "$PYTHON_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Feishu Archive 需要 Python 3.11 或更高版本。" >&2
  exit 1
fi

mkdir -p "$ARCHIVE_DIR" "$LOG_DIR" "$HOME/Library/LaunchAgents"
chmod 700 "$ARCHIVE_DIR" "$LOG_DIR"

# Build and exercise the exact candidate runtime before stopping the working
# reader. This validates the live Mail schema/FTS and reader.secret boundary;
# any failure leaves the existing chat/wiki service running.
STAGING_DIR=$(mktemp -d "$ARCHIVE_DIR/.runtime-stage.XXXXXX")
mkdir -p "$STAGING_DIR/bin" "$STAGING_DIR/src"
chmod 700 "$STAGING_DIR"
rsync -a --delete "$PROJECT_ROOT/src/" "$STAGING_DIR/src/"
install -m 755 "$PROJECT_ROOT/bin/feishu-archive" "$STAGING_DIR/bin/feishu-archive"
install -m 644 "$PROJECT_ROOT/pyproject.toml" "$STAGING_DIR/pyproject.toml"
"$STAGING_DIR/bin/feishu-archive" --archive-dir "$ARCHIVE_DIR" mail-preflight

# Keep a recoverable copy of the currently running code and agent definitions.
# It is removed after the new reader passes its health check.
BACKUP_DIR=$(mktemp -d "$ARCHIVE_DIR/.runtime-backup.XXXXXX")
mkdir -p "$BACKUP_DIR/plists"
chmod 700 "$BACKUP_DIR" "$BACKUP_DIR/plists"
if [ -d "$RUNTIME_DIR" ]; then
  mkdir -p "$BACKUP_DIR/runtime"
  rsync -a "$RUNTIME_DIR/" "$BACKUP_DIR/runtime/"
fi
for current_plist in \
  "$SERVICE_PLIST_PATH" \
  "$SYNC_PLIST_PATH" \
  "$WIKI_SYNC_PLIST_PATH" \
  "$MAIL_SYNC_PLIST_PATH" \
  "$MEETING_SYNC_PLIST_PATH" \
  "$INSIGHTS_PLIST_PATH" \
  "$INSIGHTS_BACKFILL_PLIST_PATH"
do
  if [ -f "$current_plist" ]; then
    install -m 600 "$current_plist" "$BACKUP_DIR/plists/$(basename "$current_plist")"
  fi
done

# Only after the candidate has passed Mail preflight may runtime replacement
# interrupt the existing services.
SERVICES_STOPPED=1
launchctl bootout "$USER_DOMAIN/$SERVICE_LABEL" >/dev/null 2>&1 || true
launchctl bootout "$USER_DOMAIN/$SYNC_LABEL" >/dev/null 2>&1 || true
launchctl bootout "$USER_DOMAIN/$WIKI_SYNC_LABEL" >/dev/null 2>&1 || true
launchctl bootout "$USER_DOMAIN/$MAIL_SYNC_LABEL" >/dev/null 2>&1 || true
launchctl bootout "$USER_DOMAIN/$MEETING_SYNC_LABEL" >/dev/null 2>&1 || true
launchctl bootout "$USER_DOMAIN/$INSIGHTS_LABEL" >/dev/null 2>&1 || true
launchctl bootout "$USER_DOMAIN/$INSIGHTS_BACKFILL_LABEL" >/dev/null 2>&1 || true

mkdir -p "$RUNTIME_DIR"
chmod 700 "$RUNTIME_DIR"
rsync -a --delete "$STAGING_DIR/" "$RUNTIME_DIR/"

# wiki-rebuild initializes only the mandatory chat/wiki database. Mail was
# already initialized and validated above, before the old reader was stopped.
"$RUNTIME_DIR/bin/feishu-archive" --archive-dir "$ARCHIVE_DIR" wiki-rebuild
chmod 600 "$ARCHIVE_DIR/archive.sqlite3"
if [ -f "$ARCHIVE_DIR/mail.sqlite3" ]; then
  chmod 600 "$ARCHIVE_DIR/mail.sqlite3"
fi
"$RUNTIME_DIR/bin/feishu-archive" --archive-dir "$ARCHIVE_DIR" meeting-records-status >/dev/null
chmod 600 "$ARCHIVE_DIR/meeting-records.sqlite3"
if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
  "$RUNTIME_DIR/bin/feishu-archive" --archive-dir "$ARCHIVE_DIR" insights-status >/dev/null
  chmod 600 "$ARCHIVE_DIR/insights.sqlite3"
elif [ -f "$ARCHIVE_DIR/insights.sqlite3" ]; then
  chmod 600 "$ARCHIVE_DIR/insights.sqlite3"
fi

TEMP_SERVICE_PLIST=$(mktemp)
TEMP_SYNC_PLIST=$(mktemp)
TEMP_WIKI_SYNC_PLIST=$(mktemp)
TEMP_MAIL_SYNC_PLIST=$(mktemp)
TEMP_MEETING_SYNC_PLIST=$(mktemp)
if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
  TEMP_INSIGHTS_PLIST=$(mktemp)
  TEMP_INSIGHTS_BACKFILL_PLIST=$(mktemp)
fi
rm -f "$TEMP_SERVICE_PLIST" "$TEMP_SYNC_PLIST" "$TEMP_WIKI_SYNC_PLIST" "$TEMP_MAIL_SYNC_PLIST" "$TEMP_MEETING_SYNC_PLIST"
if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
  rm -f "$TEMP_INSIGHTS_PLIST" "$TEMP_INSIGHTS_BACKFILL_PLIST"
fi

/usr/libexec/PlistBuddy -c "Add :Label string $SERVICE_LABEL" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments array" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:0 string $RUNTIME_DIR/bin/feishu-archive" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:1 string --archive-dir" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:2 string $ARCHIVE_DIR" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:3 string serve" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:4 string --host" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:5 string 127.0.0.1" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:6 string --port" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:7 string 8765" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:8 string --insights-provider" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:9 string $INSIGHTS_PROVIDER" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:10 string --insights-model" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:11 string $INSIGHTS_MODEL" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:12 string --insights-local-port" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:13 string $INSIGHTS_DAILY_LOCAL_PORT" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :WorkingDirectory string $RUNTIME_DIR" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables dict" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PATH string $(dirname "$PYTHON_BIN"):/usr/local/bin:/usr/bin:/bin" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:FEISHU_ARCHIVE_PYTHON string $PYTHON_BIN" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :RunAtLoad bool true" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :KeepAlive dict" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :KeepAlive:SuccessfulExit bool false" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProcessType string Interactive" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :ThrottleInterval integer 5" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :Umask integer 63" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardOutPath string $LOG_DIR/service.log" "$TEMP_SERVICE_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardErrorPath string $LOG_DIR/service.error.log" "$TEMP_SERVICE_PLIST"

/usr/libexec/PlistBuddy -c "Add :Label string $SYNC_LABEL" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments array" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:0 string $RUNTIME_DIR/bin/feishu-archive" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:1 string --archive-dir" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:2 string $ARCHIVE_DIR" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:3 string scheduled-sync" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:4 string --days" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:5 string 2" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :WorkingDirectory string $RUNTIME_DIR" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables dict" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PATH string $(dirname "$PYTHON_BIN"):/usr/local/bin:/usr/bin:/bin" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:FEISHU_ARCHIVE_PYTHON string $PYTHON_BIN" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval dict" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:Hour integer 3" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:Minute integer 30" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProcessType string Background" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ThrottleInterval integer 60" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :Umask integer 63" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardOutPath string $LOG_DIR/sync.log" "$TEMP_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardErrorPath string $LOG_DIR/sync.error.log" "$TEMP_SYNC_PLIST"

/usr/libexec/PlistBuddy -c "Add :Label string $WIKI_SYNC_LABEL" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments array" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:0 string $RUNTIME_DIR/bin/feishu-archive" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:1 string --archive-dir" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:2 string $ARCHIVE_DIR" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:3 string wiki-scheduled-sync" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :WorkingDirectory string $RUNTIME_DIR" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables dict" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PATH string $(dirname "$PYTHON_BIN"):/usr/local/bin:/usr/bin:/bin" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:FEISHU_ARCHIVE_PYTHON string $PYTHON_BIN" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval dict" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:Hour integer 3" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:Minute integer 45" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProcessType string Background" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ThrottleInterval integer 60" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :Umask integer 63" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardOutPath string $LOG_DIR/wiki-sync.log" "$TEMP_WIKI_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardErrorPath string $LOG_DIR/wiki-sync.error.log" "$TEMP_WIKI_SYNC_PLIST"

/usr/libexec/PlistBuddy -c "Add :Label string $MAIL_SYNC_LABEL" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments array" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:0 string $RUNTIME_DIR/bin/feishu-archive" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:1 string --archive-dir" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:2 string $ARCHIVE_DIR" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:3 string mail-scheduled-sync" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :WorkingDirectory string $RUNTIME_DIR" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables dict" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PATH string $(dirname "$PYTHON_BIN"):/usr/local/bin:/usr/bin:/bin" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:FEISHU_ARCHIVE_PYTHON string $PYTHON_BIN" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval dict" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:Hour integer 4" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:Minute integer 0" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProcessType string Background" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ThrottleInterval integer 60" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :Umask integer 63" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardOutPath string $LOG_DIR/mail-sync.log" "$TEMP_MAIL_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardErrorPath string $LOG_DIR/mail-sync.error.log" "$TEMP_MAIL_SYNC_PLIST"

/usr/libexec/PlistBuddy -c "Add :Label string $MEETING_SYNC_LABEL" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments array" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:0 string $RUNTIME_DIR/bin/feishu-archive" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:1 string --archive-dir" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:2 string $ARCHIVE_DIR" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:3 string meeting-records-sync" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:4 string --scheduled" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :WorkingDirectory string $RUNTIME_DIR" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables dict" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PATH string $(dirname "$PYTHON_BIN"):/usr/local/bin:/usr/bin:/bin" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:FEISHU_ARCHIVE_PYTHON string $PYTHON_BIN" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :RunAtLoad bool true" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartInterval integer $MEETING_SYNC_INTERVAL_SECONDS" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProcessType string Background" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :ThrottleInterval integer 60" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :Umask integer 63" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardOutPath string $LOG_DIR/meeting-records-sync.log" "$TEMP_MEETING_SYNC_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardErrorPath string $LOG_DIR/meeting-records-sync.error.log" "$TEMP_MEETING_SYNC_PLIST"

if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
/usr/libexec/PlistBuddy -c "Add :Label string $INSIGHTS_LABEL" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments array" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:0 string $RUNTIME_DIR/bin/feishu-archive" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:1 string --archive-dir" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:2 string $ARCHIVE_DIR" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:3 string insights-run" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:4 string --scheduled" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:5 string --timezone" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:6 string $INSIGHTS_TIMEZONE" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:7 string --provider" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:8 string $INSIGHTS_PROVIDER" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:9 string --model" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:10 string $INSIGHTS_MODEL" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:11 string --local-port" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:12 string $INSIGHTS_DAILY_LOCAL_PORT" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:13 string --minimum-idle-seconds" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:14 string $INSIGHTS_MIN_IDLE_SECONDS" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :WorkingDirectory string $RUNTIME_DIR" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables dict" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PATH string $(dirname "$PYTHON_BIN"):/usr/local/bin:/usr/bin:/bin" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:FEISHU_ARCHIVE_PYTHON string $PYTHON_BIN" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval array" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:0 dict" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:0:Hour integer 4" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:0:Minute integer 30" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:1 dict" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:1:Hour integer 5" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:1:Minute integer 0" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:2 dict" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:2:Hour integer 5" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StartCalendarInterval:2:Minute integer 30" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProcessType string Background" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :ThrottleInterval integer 60" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :Umask integer 63" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardOutPath string $LOG_DIR/insights.log" "$TEMP_INSIGHTS_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardErrorPath string $LOG_DIR/insights.error.log" "$TEMP_INSIGHTS_PLIST"

/usr/libexec/PlistBuddy -c "Add :Label string $INSIGHTS_BACKFILL_LABEL" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments array" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:0 string $RUNTIME_DIR/bin/feishu-archive" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:1 string --archive-dir" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:2 string $ARCHIVE_DIR" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:3 string insights-backfill-step" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:4 string --loop" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:5 string --timezone" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:6 string $INSIGHTS_TIMEZONE" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:7 string --provider" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:8 string $INSIGHTS_PROVIDER" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:9 string --model" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:10 string $INSIGHTS_MODEL" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:11 string --local-port" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:12 string $INSIGHTS_BACKFILL_LOCAL_PORT" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:13 string --minimum-idle-seconds" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProgramArguments:14 string $INSIGHTS_MIN_IDLE_SECONDS" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :WorkingDirectory string $RUNTIME_DIR" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables dict" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:PATH string $(dirname "$PYTHON_BIN"):/usr/local/bin:/usr/bin:/bin" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :EnvironmentVariables:FEISHU_ARCHIVE_PYTHON string $PYTHON_BIN" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :KeepAlive bool true" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ProcessType string Background" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :ThrottleInterval integer $INSIGHTS_BACKFILL_INTERVAL_SECONDS" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :Umask integer 63" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardOutPath string $LOG_DIR/insights-backfill.log" "$TEMP_INSIGHTS_BACKFILL_PLIST"
/usr/libexec/PlistBuddy -c "Add :StandardErrorPath string $LOG_DIR/insights-backfill.error.log" "$TEMP_INSIGHTS_BACKFILL_PLIST"
fi

plutil -lint "$TEMP_SERVICE_PLIST" >/dev/null
plutil -lint "$TEMP_SYNC_PLIST" >/dev/null
plutil -lint "$TEMP_WIKI_SYNC_PLIST" >/dev/null
plutil -lint "$TEMP_MAIL_SYNC_PLIST" >/dev/null
plutil -lint "$TEMP_MEETING_SYNC_PLIST" >/dev/null
if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
  plutil -lint "$TEMP_INSIGHTS_PLIST" >/dev/null
  plutil -lint "$TEMP_INSIGHTS_BACKFILL_PLIST" >/dev/null
fi
install -m 600 "$TEMP_SERVICE_PLIST" "$SERVICE_PLIST_PATH"
install -m 600 "$TEMP_SYNC_PLIST" "$SYNC_PLIST_PATH"
install -m 600 "$TEMP_WIKI_SYNC_PLIST" "$WIKI_SYNC_PLIST_PATH"
install -m 600 "$TEMP_MAIL_SYNC_PLIST" "$MAIL_SYNC_PLIST_PATH"
install -m 600 "$TEMP_MEETING_SYNC_PLIST" "$MEETING_SYNC_PLIST_PATH"
if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
  install -m 600 "$TEMP_INSIGHTS_PLIST" "$INSIGHTS_PLIST_PATH"
  install -m 600 "$TEMP_INSIGHTS_BACKFILL_PLIST" "$INSIGHTS_BACKFILL_PLIST_PATH"
else
  rm -f "$INSIGHTS_PLIST_PATH" "$INSIGHTS_BACKFILL_PLIST_PATH"
fi

launchctl enable "$USER_DOMAIN/$SERVICE_LABEL"
launchctl enable "$USER_DOMAIN/$SYNC_LABEL"
launchctl enable "$USER_DOMAIN/$WIKI_SYNC_LABEL"
launchctl enable "$USER_DOMAIN/$MAIL_SYNC_LABEL"
launchctl enable "$USER_DOMAIN/$MEETING_SYNC_LABEL"
if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
  launchctl enable "$USER_DOMAIN/$INSIGHTS_LABEL"
  launchctl enable "$USER_DOMAIN/$INSIGHTS_BACKFILL_LABEL"
fi
launchctl bootstrap "$USER_DOMAIN" "$SERVICE_PLIST_PATH"
launchctl bootstrap "$USER_DOMAIN" "$SYNC_PLIST_PATH"
launchctl bootstrap "$USER_DOMAIN" "$WIKI_SYNC_PLIST_PATH"
launchctl bootstrap "$USER_DOMAIN" "$MAIL_SYNC_PLIST_PATH"
launchctl bootstrap "$USER_DOMAIN" "$MEETING_SYNC_PLIST_PATH"
if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
  launchctl bootstrap "$USER_DOMAIN" "$INSIGHTS_PLIST_PATH"
fi

ATTEMPT=0
while [ "$ATTEMPT" -lt 20 ]; do
  if curl --fail --silent --max-time 2 http://127.0.0.1:8765/api/status >/dev/null \
    && launchctl print "$USER_DOMAIN/$SERVICE_LABEL" >/dev/null 2>&1 \
    && launchctl print "$USER_DOMAIN/$SYNC_LABEL" >/dev/null 2>&1 \
    && launchctl print "$USER_DOMAIN/$WIKI_SYNC_LABEL" >/dev/null 2>&1 \
    && launchctl print "$USER_DOMAIN/$MAIL_SYNC_LABEL" >/dev/null 2>&1 \
    && launchctl print "$USER_DOMAIN/$MEETING_SYNC_LABEL" >/dev/null 2>&1 \
    && { [ "$INSTALL_INSIGHTS" -eq 0 ] || launchctl print "$USER_DOMAIN/$INSIGHTS_LABEL" >/dev/null 2>&1; }; then
    # Start the mutating backfill agent only after the reader and all existing
    # scheduled lanes have passed deployment health checks. Until this point a
    # failed install can roll back code/plists without new-version data writes.
    if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
      launchctl bootstrap "$USER_DOMAIN" "$INSIGHTS_BACKFILL_PLIST_PATH"
      launchctl print "$USER_DOMAIN/$INSIGHTS_BACKFILL_LABEL" >/dev/null 2>&1
      launchctl kickstart "$USER_DOMAIN/$INSIGHTS_BACKFILL_LABEL"
    else
      launchctl disable "$USER_DOMAIN/$INSIGHTS_LABEL"
      launchctl disable "$USER_DOMAIN/$INSIGHTS_BACKFILL_LABEL"
    fi
    INSTALL_COMPLETE=1
    echo "Feishu Archive 已部署：http://127.0.0.1:8765"
    echo "档案目录：$ARCHIVE_DIR"
    echo "阅读器服务：$SERVICE_LABEL"
    echo "每日同步：${SYNC_LABEL}（每天 03:30）"
    echo "知识库同步：${WIKI_SYNC_LABEL}（每天 03:45）"
    echo "邮箱同步：${MAIL_SYNC_LABEL}（每天 04:00；未授权时安全跳过，不影响其他通道）"
    echo "会议记录同步：${MEETING_SYNC_LABEL}（每 ${MEETING_SYNC_INTERVAL_SECONDS} 秒增量拉取一次）"
    if [ "$INSTALL_INSIGHTS" -eq 1 ]; then
      echo "每日洞察：${INSIGHTS_LABEL}（${INSIGHTS_TIMEZONE} 每天 04:30，失败时 05:00/05:30 断点重试）"
      echo "洞察模型：${INSIGHTS_PROVIDER}/${INSIGHTS_MODEL}（daily=${INSIGHTS_DAILY_LOCAL_PORT}, backfill=${INSIGHTS_BACKFILL_LOCAL_PORT}）"
      echo "历史洞察回填：${INSIGHTS_BACKFILL_LABEL}（常驻；${INSIGHTS_PROVIDER} 空闲门禁通过后正序回填）"
    else
      echo "每日洞察与历史回填：未安装；验证模型和数据边界后使用 --with-insights 启用。"
    fi
    exit 0
  fi
  ATTEMPT=$((ATTEMPT + 1))
  sleep 0.5
done

echo "服务未在预期时间内就绪，请检查：$LOG_DIR/service.error.log" >&2
exit 1
