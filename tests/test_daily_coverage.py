"""Synthetic day windows, local SQLite archives and a fake chat provider only."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from feishu_archive.automation import SyncFileLock
from feishu_archive.config import ArchivePaths
from feishu_archive.daily_coverage import coverage_issue, repair_chat_window
from feishu_archive.database import ArchiveDatabase
from feishu_archive.insights_sources import calendar_day_window
from feishu_archive.mail_database import MailDatabase


class FakeClient:
    def __init__(self, start, end, *, fail=False, account="me"):
        self.start = start
        self.end = end
        self.fail = fail
        self.account = account
        self.calls = []

    def current_user_open_id(self):
        return self.account

    def iter_message_pages(self, kind, chat, *, start_time, end_time):
        self.calls.append((kind, chat, start_time, end_time))
        if self.fail and chat == "b":
            raise RuntimeError("private data")
        items = []
        for key, created in (("before", self.start - 1), ("new", self.start), ("after", self.end)):
            items.append({
                "message_id": f"{chat}-{key}", "chat_id": chat, "create_time": str(created),
                "msg_type": "file", "sender": {"id": "other"},
                "body": {"content": json.dumps({"file_key": "remote", "file_name": "test.txt"})},
            })
        yield {"items": items, "has_more": False}


class DailyCoverageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.paths = ArchivePaths(Path(temp.name))
        self.paths.ensure()
        self.archive = ArchiveDatabase(self.paths.database)
        self.archive.initialize()
        for chat in ("a", "b"):
            self.archive.ensure_conversation(chat)
        self.archive.set_metadata("current_user_open_id", "me")
        self.mail = MailDatabase(self.paths.mail_database)
        self.mail.initialize()
        self.today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        self.day = (self.today - timedelta(days=3)).isoformat()
        self.window = calendar_day_window(self.day, "Asia/Shanghai")
        self.start, self.end = self.window["start_ms"], self.window["end_ms"]
        now = int(time.time() * 1000)
        with self.archive.connection() as con:
            con.execute(
                """INSERT INTO sync_jobs(trigger,started_at,finished_at,status,conversations_discovered)
                   VALUES('scheduled', ?, ?, 'success', 2)""", (now - 5000, now - 1000),
            )
        recent = {"started_at": now - 1000, "finished_at": now, "status": "success"}
        self.source = {
            "window": self.window,
            "coverage": {"complete": True, "latest_sync": {"wiki": recent, "meeting": recent}},
        }
        self.add_mail(self.start, self.end)

    def add_mail(self, start, end, *, scope="all_folders", status="success", error=None):
        with self.mail.connection() as con:
            con.execute(
                """INSERT INTO sync_runs(trigger,started_at,finished_at,window_start,
                   window_end,status,coverage_scope,error) VALUES('scheduled',?,?,?,?,?,?,?)""",
                (end, end + 100, start, end, status, scope, error),
            )

    def add_run(self, at, *, chats=("a", "b"), days=2, status="success", duration=0):
        with self.archive.connection() as con:
            con.execute(
                """INSERT INTO sync_runs(started_at,finished_at,requested_days,chat_ids_json,status)
                   VALUES(?,?,?,?,?)""",
                (at, at + duration, days, json.dumps(chats), status),
            )

    def gap(self):
        # A full morning scan two days later starts 78 s beyond the first one's end.
        first = self.start + (3 * 3600 + 42 * 60 + 9) * 1000
        second = first + (2 * 86400 + 78) * 1000
        self.add_run(first, duration=400000)
        self.add_run(second, duration=400000)
        for chat in ("a", "b"):
            self.archive.set_sync_state(
                "chat", chat, window_start=second // 1000 - 2 * 86400,
                window_end=second // 1000, status="success", page_token=None,
            )

    def issue(self):
        return coverage_issue(self.paths, self.source)

    def test_incomplete_source_is_redacted_and_does_not_open_archive(self):
        self.source["coverage"].update(complete=False, blocking_issues=["mail private address"])
        with patch("feishu_archive.daily_coverage._read_connection") as reader:
            self.assertEqual(self.issue(), "等待邮件同步完成并通过完整性检查")
            reader.assert_not_called()

    def test_every_chat_must_cover_every_second(self):
        self.gap()
        self.add_run(self.end, chats=["a"])
        self.add_run(self.end, days=None)  # an attachment-only retry
        self.add_run(self.end, days=0)
        self.add_run(self.end, status="partial")
        self.archive.upsert_message({"message_id": "msg", "chat_id": "b", "created_at": self.start})
        self.assertEqual(self.issue(), "chat_window_gap")
        self.add_run(self.end, chats=["b"])
        self.assertIsNone(self.issue())

    def test_exact_cursor_can_prove_boundary_when_duration_is_uncertain(self):
        self.add_run(self.end, days=1, duration=90000)
        self.assertEqual(self.issue(), "chat_window_gap")
        for chat in ("a", "b"):
            self.archive.set_sync_state(
                "chat", chat, window_start=self.start // 1000, window_end=self.end // 1000,
                status="success", page_token=None,
            )
        self.assertIsNone(self.issue())

    def test_discovery_and_post_day_scans_required(self):
        self.add_run(self.end)
        latest = self.source["coverage"]["latest_sync"]
        for lane in ("meeting", "wiki"):
            prior = latest[lane]
            latest[lane] = dict(prior, started_at=self.end - 1)
            self.assertIn("目标日结束后", self.issue())
            latest[lane] = prior
        self.archive.ensure_conversation("c")
        self.assertIn("完整会话发现", self.issue())

    def test_mail_one_millisecond_gap_and_partial_metadata(self):
        self.add_run(self.end)
        with self.mail.connection() as con:
            con.execute("DELETE FROM sync_runs")
        middle = (self.start + self.end) // 2
        self.add_mail(None, middle)
        self.add_mail(middle + 1, self.end)
        self.add_mail(self.start, self.end, scope="selected")
        self.add_mail(self.start, self.end, status="partial", error="邮件 X 的附件有其他故障")
        self.assertIn("邮件", self.issue())
        self.add_mail(middle, middle + 1, status="partial", error="邮件 X 的附件因磁盘阈值未下载")
        self.assertIsNone(self.issue())

    def sync_rows(self):
        with self.archive.connection() as con:
            return {
                table: [tuple(row) for row in con.execute(f"SELECT * FROM {table}")]
                for table in ("sync_jobs", "sync_state", "sync_runs")
            }

    def test_repair_is_bounded_atomic_and_does_not_replace_existing_assets(self):
        self.gap()
        before = self.sync_rows()
        self.archive.upsert_message({
            "message_id": "a-new", "chat_id": "a", "created_at": self.start,
            "body_text": "preserve", "sender_id": "me",
        })
        asset = self.paths.attachments / "preserve.txt"
        asset.write_text("original")
        aid = self.archive.ensure_attachment("a-new", "original", "file", asset.name)
        self.archive.update_attachment(aid, local_path=str(asset), status="downloaded")
        client = FakeClient(self.start, self.end)
        with patch("feishu_archive.cli._client", return_value=client) as factory:
            self.assertTrue(repair_chat_window(self.paths, self.day))
            self.assertIsNone(self.issue())
            self.assertTrue(repair_chat_window(self.paths, self.day))
            factory.assert_called_once()
        self.assertEqual(client.calls, [
            ("chat", chat, self.start // 1000, self.end // 1000) for chat in ("a", "b")
        ])
        self.assertEqual(before, self.sync_rows())
        self.assertEqual(asset.read_text(), "original")
        with self.archive.connection() as con:
            self.assertEqual(dict(con.execute("SELECT message_id,body_text FROM messages")),
                             {"a-new": "preserve", "b-new": "test.txt"})
            self.assertEqual(dict(con.execute("SELECT message_id,file_key FROM attachments")),
                             {"a-new": "original", "b-new": "remote"})
        self.archive.set_metadata("current_user_open_id", "another")
        self.assertEqual(self.issue(), "chat_window_gap")
        self.assertEqual(list(self.paths.root.glob(".daily-chat-*")), [])

    def test_failed_scan_or_wrong_identity_leaves_no_progress(self):
        self.gap()
        before = self.sync_rows()
        for options in ({"fail": True}, {"account": "wrong"}):
            client = FakeClient(self.start, self.end, **options)
            with patch("feishu_archive.cli._client", return_value=client):
                self.assertFalse(repair_chat_window(self.paths, self.day))
            if "account" in options:
                self.assertEqual(client.calls, [])
            self.assertEqual(self.issue(), "chat_window_gap")
        self.assertEqual(self.sync_rows(), before)
        with self.archive.connection() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

    def test_merge_failure_rolls_back_messages_and_attachment_metadata(self):
        self.gap()
        with self.archive.connection() as con:
            con.execute(
                """CREATE TRIGGER fail_receipt BEFORE INSERT ON metadata
                   WHEN NEW.key LIKE 'daily-chat-window:%'
                   BEGIN SELECT RAISE(ABORT, 'synthetic receipt failure'); END"""
            )
        with patch("feishu_archive.cli._client", return_value=FakeClient(self.start, self.end)):
            self.assertFalse(repair_chat_window(self.paths, self.day))
        with self.archive.connection() as con:
            self.assertEqual(con.execute("SELECT count(*) FROM messages").fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT count(*) FROM attachments").fetchone()[0], 0)
        self.assertEqual(self.issue(), "chat_window_gap")

    def test_changed_discovery_invalidates_receipt(self):
        self.gap()
        with patch("feishu_archive.cli._client", return_value=FakeClient(self.start, self.end)):
            self.assertTrue(repair_chat_window(self.paths, self.day))
        self.assertIsNone(self.issue())
        self.archive.ensure_conversation("c")
        with self.archive.connection() as con:
            con.execute("UPDATE sync_jobs SET conversations_discovered=3")
        self.assertEqual(self.issue(), "chat_window_gap")

    def test_repair_rejects_future_old_busy_and_stale_discovery_before_network(self):
        with patch("feishu_archive.cli._client") as factory:
            for offset in (-1, 0, 8):
                day = (self.today - timedelta(days=offset)).isoformat()
                self.assertFalse(repair_chat_window(self.paths, day))
            lock = SyncFileLock(self.paths.sync_lock)
            try:
                self.assertFalse(repair_chat_window(self.paths, self.day))
            finally:
                lock.release()
            with self.archive.connection() as con:
                con.execute("UPDATE sync_jobs SET started_at=?,finished_at=?", (self.end, self.end))
            self.assertFalse(repair_chat_window(self.paths, self.day))
            factory.assert_not_called()
