"""Read-only daily coverage checks and an explicit, isolated chat repair."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .config import ArchivePaths, DEFAULT_INSIGHTS_SOURCE_MAX_AGE_SECONDS
from .database import ArchiveDatabase
from .insights_sources import _mail_partial_is_metadata_complete, _read_connection, calendar_day_window
from .mail_database import _sync_run_has_usable_content


_ZONE = "Asia/Shanghai"
_LANES = {"chat": "聊天", "mail": "邮件", "wiki": "知识库", "meeting": "会议记录"}


def _covers(intervals: list[tuple[int, int]], start: int, end: int) -> bool:
    frontier = start
    for left, right in sorted(intervals):
        if left > frontier:
            break
        frontier = max(frontier, right)
        if frontier >= end:
            return True
    return False


def _mail_covered(paths: ArchivePaths, start: int, end: int) -> bool:
    intervals = []
    with _read_connection(paths.mail_database) as con:
        rows = con.execute(
            """SELECT trigger, coverage_scope, status, error, window_start, window_end
               FROM sync_runs
               WHERE finished_at >= started_at AND window_end > ?
                 AND (window_start IS NULL OR window_start < ?)
                 AND mailbox_id IS (SELECT mailbox_id FROM sync_runs ORDER BY id DESC LIMIT 1)""",
            (start, end),
        )
        for row in rows:
            run = dict(row)
            if not _sync_run_has_usable_content(run):
                continue
            if run["status"] != "success" and not _mail_partial_is_metadata_complete(run):
                continue
            intervals.append((int(run["window_start"] or start), int(run["window_end"])))
    return _covers(intervals, start, end)


def _metadata(con: sqlite3.Connection, key: str) -> str:
    row = con.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return str(row[0]) if row else ""


def _chat_scope(
    con: sqlite3.Connection, end: int, *, now_ms: int | None = None
) -> tuple[str, list[str]] | None:
    job = con.execute(
        """SELECT status, started_at, finished_at, conversations_discovered
           FROM sync_jobs ORDER BY id DESC LIMIT 1"""
    ).fetchone()
    if not job or job["status"] != "success" or not (
        end <= int(job["started_at"]) <= int(job["finished_at"] or 0)
    ):
        return None
    if now_ms is not None and not (
        0 <= now_ms - job["finished_at"] <= DEFAULT_INSIGHTS_SOURCE_MAX_AGE_SECONDS * 1000
    ):
        return None
    chats = [r[0] for r in con.execute("SELECT chat_id FROM conversations ORDER BY chat_id")]
    if not chats or len(chats) != job["conversations_discovered"]:
        return None
    return _metadata(con, "current_user_open_id"), chats


def _receipt(window: dict, scope: tuple[str, list[str]]) -> tuple[str, str]:
    # Bind the receipt to the exact interval, account and complete discovered set.
    payload = json.dumps([window["start_ms"], window["end_ms"], *scope])
    return "daily-chat-window:" + window["date"], hashlib.sha256(payload.encode()).hexdigest()


def _chat_covered(con: sqlite3.Connection, window: dict, scope: tuple[str, list[str]]) -> bool:
    key, digest = _receipt(window, scope)
    if scope[0] and _metadata(con, key) == digest:
        return True
    start, end = window["start_ms"], window["end_ms"]
    intervals: dict[str, list[tuple[int, int]]] = {chat: [] for chat in scope[1]}
    # The latest completed per-chat cursor retains the actual second boundaries.
    for row in con.execute(
        """SELECT container_id, window_start, window_end FROM sync_state
           WHERE container_type='chat' AND status='success' AND page_token IS NULL
             AND window_start IS NOT NULL AND window_end * 1000 <= last_synced_at"""
    ):
        if row["container_id"] in intervals:
            intervals[row["container_id"]].append(
                (int(row["window_start"]) * 1000, int(row["window_end"]) * 1000)
            )
    for row in con.execute(
        """SELECT started_at, finished_at, requested_days, chat_ids_json, messages_seen
           FROM sync_runs WHERE status='success' AND finished_at >= started_at
             AND started_at >= ?""",
        (start,),
    ):
        # The actual clock sample falls between start and finish. Only credit
        # the intersection of all possible windows, never the optimistic union.
        right = int(row["started_at"]) // 1000 * 1000
        days = row["requested_days"]
        if days is None:
            # Attachment-only retries also use NULL. They never enumerate messages.
            if int(row["messages_seen"] or 0) <= 0:
                continue
            left = start
        elif isinstance(days, int) and days > 0:
            left = (int(row["finished_at"]) // 1000 - days * 86400) * 1000
        else:
            continue
        try:
            chats = json.loads(row["chat_ids_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(chats, list) or not all(isinstance(chat, str) for chat in chats):
            continue
        for chat in set(chats).intersection(intervals):
            intervals[chat].append((left, right))
    return all(_covers(parts, start, end) for parts in intervals.values())


def coverage_issue(paths: ArchivePaths, source: dict) -> str | None:
    """Check one extracted day without opening a writable DB or contacting Feishu."""
    coverage = source.get("coverage") or {}
    if coverage.get("complete") is not True or coverage.get("blocking_issues"):
        for issue in coverage.get("blocking_issues") or ():
            lane = str(issue).partition(" ")[0]
            if lane in _LANES:
                return f"等待{_LANES[lane]}同步完成并通过完整性检查"
        return "等待来源同步完成并通过完整性检查"
    try:
        raw = source["window"]
        window = calendar_day_window(raw["date"], raw["timezone"])
        start, end = window["start_ms"], window["end_ms"]
        if (start, end) != (raw["start_ms"], raw["end_ms"]):
            return "目标日期窗口无效"
        for lane in ("wiki", "meeting"):
            state = (coverage.get("latest_sync") or {}).get(lane) or {}
            if state.get("status") not in ("success", "succeeded", "completed", "ok") or not (
                end <= int(state.get("started_at") or 0) <= int(state.get("finished_at") or 0)
            ):
                return f"等待{_LANES[lane]}在目标日结束后完成同步"
        with _read_connection(paths.database) as con:
            scope = _chat_scope(con, end)
            if scope is None:
                return "等待目标日结束后的完整会话发现"
            if not _chat_covered(con, window, scope):
                return "chat_window_gap"
        if not _mail_covered(paths, start, end):
            return "等待邮件完整覆盖目标日期"
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error, OverflowError):
        return "暂时无法核验目标日期的来源覆盖"
    return None


def _merge_repair(
    live: ArchiveDatabase, stage: ArchiveDatabase, scope: tuple[str, list[str]], window: dict
) -> bool:
    """Atomically insert only missing in-day rows, then record the verified scope."""
    with live.transaction() as con:
        if _chat_scope(con, window["end_ms"], now_ms=int(time.time() * 1000)) != scope:
            return False
        con.execute("ATTACH DATABASE ? AS repair", (str(stage.path),))
        con.execute(
            """CREATE TEMP TABLE incoming AS SELECT message_id FROM repair.messages AS r
               WHERE created_at >= ? AND created_at < ?
                 AND NOT EXISTS (SELECT 1 FROM main.messages m WHERE m.message_id=r.message_id)""",
            (window["start_ms"], window["end_ms"]),
        )
        columns = """message_id, chat_id, thread_id, parent_id, root_id, message_type,
                     sender_id, sender_type, sender_name, created_at, updated_at,
                     deleted, recalled, body_text, raw_json, archived_at"""
        con.execute(
            f"""INSERT INTO main.messages({columns})
                SELECT {columns} FROM repair.messages JOIN incoming USING(message_id)"""
        )
        con.execute(
            """INSERT INTO main.attachments(message_id, file_key, resource_type, filename)
               SELECT message_id, file_key, resource_type, filename
               FROM repair.attachments JOIN incoming USING(message_id)"""
        )
        for chat, first, last in con.execute(
            """SELECT chat_id, MIN(created_at), MAX(created_at)
               FROM repair.messages JOIN incoming USING(message_id) GROUP BY chat_id"""
        ):
            con.execute(
                """UPDATE conversations SET first_message_at=MIN(COALESCE(first_message_at, ?), ?),
                   last_message_at=MAX(COALESCE(last_message_at, ?), ?) WHERE chat_id=?""",
                (first, first, last, last, chat),
            )
        con.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)", _receipt(window, scope))
    return True


def repair_chat_window(paths: ArchivePaths, report_date: str) -> bool:
    """Explicitly check one of the previous seven Shanghai dates in an isolated DB.

    Keep ordinary sync jobs, discovery, per-chat cursors and attachment files
    untouched. The caller must re-extract sources after a successful repair.
    """
    from .automation import SyncFileLock, run_sync_cycle
    from .cli import _client
    from .sync import ArchiveSyncer

    try:
        day = date.fromisoformat(report_date)
        today = datetime.now(ZoneInfo(_ZONE)).date()
        if day.isoformat() != report_date or not 1 <= (today - day).days <= 7:
            return False
        window = calendar_day_window(day, _ZONE)
        if not paths.database.is_file():
            return False
        lock = SyncFileLock(paths.sync_lock)
    except (TypeError, ValueError, OSError, RuntimeError):
        return False
    try:
        with _read_connection(paths.database) as con:
            scope = _chat_scope(con, window["end_ms"], now_ms=int(time.time() * 1000))
            if not scope or not scope[0]:
                return False
            if _chat_covered(con, window, scope):
                return True
        account, chats = scope
        client = _client()
        if client.current_user_open_id() != account:
            return False
        live = ArchiveDatabase(paths.database)

        class WindowSyncer(ArchiveSyncer):
            def discover(self):
                # Preseeded from the latest successful complete discovery.
                return []

            def _sync_members(self, chat_id):
                with _read_connection(paths.database) as con:
                    return dict(con.execute(
                        "SELECT member_id, name FROM members WHERE chat_id=? AND name<>''", (chat_id,)
                    ))

            def _prune_sent_attachments(self, current_user_id):
                return 0, 0

            def sync(self, chat_ids, *, days=None, skip_attachments=False):
                return super().sync(chat_ids, days=1, skip_attachments=True)

            def _sync_chat(self, chat_id, start_s, end_s, counts, current_user_id):
                if current_user_id != account:
                    raise RuntimeError("同步账号已变化")
                super()._sync_chat(chat_id, window["start_s"], window["end_s"], counts, current_user_id)

        with tempfile.TemporaryDirectory(prefix=".daily-chat-", dir=paths.root) as tmp:
            isolated = ArchivePaths(Path(tmp))
            isolated.ensure()
            stage = ArchiveDatabase(isolated.database)
            stage.initialize()
            for chat in chats:
                stage.ensure_conversation(chat)
            job = run_sync_cycle(
                stage, isolated, lambda: client, trigger="daily_coverage_repair",
                overlap_days=1, max_attachment_bytes=0, syncer_factory=WindowSyncer,
            )
            if (job["status"] != "success" or stage.get_metadata("current_user_open_id") != account
                    or sorted(stage.conversation_ids()) != chats):
                return False
            with stage.connection() as con:
                if con.execute("SELECT 1 FROM messages WHERE created_at IS NULL LIMIT 1").fetchone():
                    return False
                scanned = con.execute(
                    """SELECT container_id FROM sync_state WHERE container_type='chat'
                       AND status='success' AND page_token IS NULL AND window_start=? AND window_end=?
                       ORDER BY container_id""",
                    (window["start_s"], window["end_s"]),
                )
                if [row[0] for row in scanned] != chats:
                    return False
            return _merge_repair(live, stage, scope, window)
    except Exception:
        # Do not propagate vendor payloads or chat identifiers to worker status.
        return False
    finally:
        lock.release()
