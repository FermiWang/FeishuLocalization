from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from feishu_archive.config import ArchivePaths
from feishu_archive.database import ArchiveDatabase
from feishu_archive.wiki import (
    WIKI_ASSET_TOTAL_CAPACITY_ERROR,
    WIKI_RENDER_VERSION,
    WikiSyncer,
    block_text,
    render_blocks,
)


class FakeResponse(io.BytesIO):
    def __init__(self, body: bytes, *, filename: str, content_type: str) -> None:
        super().__init__(body)
        self.headers = {
            "Content-Length": str(len(body)),
            "Content-Type": content_type,
            "Content-Disposition": f'attachment; filename="{filename}"',
        }


class FakeWikiClient:
    def __init__(self) -> None:
        self.media_opens = 0
        self.file_opens = 0

    def iter_wiki_space_pages(self):
        yield {
            "items": [
                {
                    "space_id": "spc_1",
                    "name": "可持续发展知识库",
                    "description": "离线测试空间",
                    "space_type": "team",
                }
            ]
        }

    def iter_wiki_node_pages(self, space_id, *, parent_node_token=None):
        self.last_space_id = space_id
        if parent_node_token is None:
            yield {
                "items": [
                    {
                        "node_token": "wik_doc",
                        "obj_token": "doc_1",
                        "obj_type": "docx",
                        "title": "离线知识库方案",
                        "obj_edit_time": "1720000000",
                        "has_child": True,
                    },
                    {
                        "node_token": "wik_file",
                        "obj_token": "file_1",
                        "obj_type": "file",
                        "title": "证据清单.pdf",
                        "obj_edit_time": "1720000001",
                        "has_child": False,
                    },
                ]
            }
        elif parent_node_token == "wik_doc":
            yield {
                "items": [
                    {
                        "node_token": "wik_sheet",
                        "obj_token": "sheet_1",
                        "obj_type": "sheet",
                        "title": "指标表",
                        "obj_edit_time": "1720000002",
                        "has_child": False,
                    }
                ]
            }
        else:
            yield {"items": []}

    def get_docx_document(self, document_id):
        return {"document_id": document_id, "title": "离线知识库方案", "revision_id": 7}

    def iter_docx_block_pages(self, document_id):
        yield {
            "items": [
                {
                    "block_id": "root",
                    "block_type": 1,
                    "page": {"elements": "离线知识库方案"},
                },
                {
                    "block_id": "text_1",
                    "parent_id": "root",
                    "block_type": 2,
                    "text": {
                        "elements": [
                            {"text_run": {"content": "正文可以本机全文搜索，"}},
                            {
                                "text_run": {
                                    "content": "打开参考网页",
                                    "text_element_style": {
                                        "link": {"url": "https://example.com/reference"}
                                    },
                                }
                            },
                        ]
                    },
                },
                {
                    "block_id": "image_1",
                    "parent_id": "root",
                    "block_type": 27,
                    "image": {"token": "img_1", "name": "架构图.png"},
                },
            ]
        }

    def get_docx_raw_content(self, document_id):
        return "离线知识库方案\n正文可以本机全文搜索"

    def open_drive_media(self, file_token):
        self.media_opens += 1
        return FakeResponse(b"fake-png", filename="architecture.png", content_type="image/png")

    def open_drive_file(self, file_token):
        self.file_opens += 1
        return FakeResponse(b"fake-pdf", filename="evidence.pdf", content_type="application/pdf")


class FlakyWikiClient(FakeWikiClient):
    def __init__(self, *, fail_media_once: bool = False, fail_file_once: bool = False) -> None:
        super().__init__()
        self.fail_media_once = fail_media_once
        self.fail_file_once = fail_file_once

    def open_drive_media(self, file_token):
        self.media_opens += 1
        if self.fail_media_once:
            self.fail_media_once = False
            raise TimeoutError("synthetic media read timeout")
        return FakeResponse(b"fake-png", filename="architecture.png", content_type="image/png")

    def open_drive_file(self, file_token):
        self.file_opens += 1
        if self.fail_file_once:
            self.fail_file_once = False
            raise TimeoutError("synthetic file read timeout")
        return FakeResponse(b"fake-pdf", filename="evidence.pdf", content_type="application/pdf")


class OversizedFileWikiClient(FakeWikiClient):
    def open_drive_file(self, file_token):
        self.file_opens += 1
        response = FakeResponse(
            b"oversized-placeholder",
            filename="oversized.pdf",
            content_type="application/pdf",
        )
        response.headers["Content-Length"] = str(101 * 1024 * 1024)
        return response


class WikiSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.paths = ArchivePaths(Path(self.tempdir.name))
        self.paths.ensure()
        self.database = ArchiveDatabase(self.paths.database)
        self.database.initialize()
        self.client = FakeWikiClient()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_space_tree_docx_file_assets_and_incremental_sync(self) -> None:
        syncer = WikiSyncer(self.database, self.client, self.paths)
        counts, errors = syncer.sync()

        self.assertEqual(errors, [])
        self.assertEqual(counts.spaces_seen, 1)
        self.assertEqual(counts.nodes_seen, 3)
        self.assertEqual(counts.documents_written, 3)
        self.assertEqual(counts.assets_downloaded, 2)
        self.assertEqual(self.client.media_opens, 1)
        self.assertEqual(self.client.file_opens, 1)

        status = self.database.wiki_status()
        self.assertEqual(status["spaces"], 1)
        self.assertEqual(status["nodes"], 3)
        self.assertEqual(status["synced_documents"], 2)
        self.assertEqual(status["metadata_only_documents"], 1)
        matches = self.database.search_wiki_documents("全文搜索")
        self.assertEqual(matches[0]["node_token"], "wik_doc")

        document = self.database.wiki_document_for_node("wik_doc")
        self.assertIn("/api/wiki/assets/", document["rendered_html"])
        self.assertIn('href="https://example.com/reference"', document["rendered_html"])
        self.assertIn('target="_blank"', document["rendered_html"])
        self.assertFalse(Path(document["local_export_path"]).is_absolute())
        export_path = self.paths.root / document["local_export_path"]
        self.assertTrue(export_path.is_file())
        export_text = export_path.read_text(encoding="utf-8")
        self.assertIn("../assets/", export_text)
        self.assertNotIn("/api/wiki/assets/", export_text)
        for asset in self.database.list_wiki_assets("doc_1"):
            self.assertFalse(Path(asset["local_path"]).is_absolute())
            self.assertTrue((self.paths.root / asset["local_path"]).is_file())
            legacy_path = (
                Path("/Users/previous/Library/Application Support/Feishu Archive")
                / asset["local_path"]
            )
            self.database.update_wiki_asset(
                int(asset["id"]),
                local_path=str(legacy_path),
            )
        file_document = self.database.wiki_document_for_node("wik_file")
        self.assertIn("/api/wiki/preview/", file_document["rendered_html"])
        self.assertIn('target="_blank"', file_document["rendered_html"])

        second_counts, second_errors = syncer.sync()
        self.assertEqual(second_errors, [])
        self.assertEqual(second_counts.documents_written, 0)
        self.assertEqual(self.client.media_opens, 1)
        self.assertEqual(self.client.file_opens, 1)

    def test_local_rebuild_uses_saved_blocks_without_api_calls(self) -> None:
        syncer = WikiSyncer(self.database, self.client, self.paths)
        syncer.sync()
        for asset in self.database.list_wiki_assets("doc_1"):
            legacy_path = (
                Path("/Users/previous/Library/Application Support/Feishu Archive")
                / asset["local_path"]
            )
            self.database.update_wiki_asset(
                int(asset["id"]),
                local_path=str(legacy_path),
            )
        self.database.update_wiki_rendered_view("doc_1", "<p>旧正文</p>")
        media_opens = self.client.media_opens
        file_opens = self.client.file_opens

        result = WikiSyncer(self.database, None, self.paths).rebuild_views(force=True)

        self.assertEqual(result["render_version"], WIKI_RENDER_VERSION)
        self.assertEqual(result["documents_seen"], 2)
        self.assertEqual(result["documents_skipped"], 1)
        self.assertGreaterEqual(result["documents_updated"], 1)
        rebuilt = self.database.get_wiki_document("doc_1")
        self.assertIn('href="https://example.com/reference"', rebuilt["rendered_html"])
        self.assertFalse(Path(rebuilt["local_export_path"]).is_absolute())
        export_text = (self.paths.root / rebuilt["local_export_path"]).read_text(
            encoding="utf-8"
        )
        self.assertIn("../assets/", export_text)
        self.assertNotIn("/Users/previous/", export_text)
        self.assertEqual(self.database.get_metadata("wiki_render_version"), WIKI_RENDER_VERSION)
        self.assertEqual(self.client.media_opens, media_opens)
        self.assertEqual(self.client.file_opens, file_opens)

        unchanged = WikiSyncer(self.database, None, self.paths).rebuild_views()
        self.assertEqual(unchanged["documents_seen"], 0)

    def test_incremental_sync_retries_docx_asset_transport_error(self) -> None:
        client = FlakyWikiClient(fail_media_once=True)
        syncer = WikiSyncer(self.database, client, self.paths)

        first_counts, first_errors = syncer.sync()

        self.assertEqual(first_errors, [])
        self.assertEqual(first_counts.assets_downloaded, 1)
        failed_asset = self.database.list_wiki_assets("doc_1")[0]
        self.assertEqual(failed_asset["status"], "error")
        self.assertEqual(client.media_opens, 1)

        second_counts, second_errors = syncer.sync()

        self.assertEqual(second_errors, [])
        self.assertEqual(second_counts.assets_downloaded, 1)
        recovered_asset = self.database.list_wiki_assets("doc_1")[0]
        self.assertEqual(recovered_asset["status"], "downloaded")
        self.assertIsNone(recovered_asset["error"])
        self.assertEqual(client.media_opens, 2)
        self.assertEqual(client.file_opens, 1)
        document = self.database.get_wiki_document("doc_1")
        self.assertIn("/api/wiki/assets/", document["rendered_html"])

    def test_incremental_sync_retries_metadata_only_file_transport_error(self) -> None:
        client = FlakyWikiClient(fail_file_once=True)
        syncer = WikiSyncer(self.database, client, self.paths)

        _, first_errors = syncer.sync()

        self.assertEqual(first_errors, [])
        document = self.database.get_wiki_document("file_1")
        self.assertEqual(document["status"], "metadata_only")
        self.assertEqual(self.database.list_wiki_assets("file_1")[0]["status"], "error")

        second_counts, second_errors = syncer.sync()

        self.assertEqual(second_errors, [])
        self.assertEqual(second_counts.assets_downloaded, 1)
        document = self.database.get_wiki_document("file_1")
        self.assertEqual(document["status"], "synced")
        self.assertEqual(self.database.list_wiki_assets("file_1")[0]["status"], "downloaded")
        self.assertEqual(client.file_opens, 2)
        self.assertEqual(client.media_opens, 1)

    def test_incremental_sync_does_not_retry_permanent_size_skip(self) -> None:
        client = OversizedFileWikiClient()
        syncer = WikiSyncer(self.database, client, self.paths)

        _, first_errors = syncer.sync()

        self.assertEqual(first_errors, [])
        asset = self.database.list_wiki_assets("file_1")[0]
        self.assertEqual(asset["status"], "skipped")
        self.assertIn("超过 100 MB", asset["error"])
        self.assertEqual(self.database.get_wiki_document("file_1")["status"], "metadata_only")

        second_counts, second_errors = syncer.sync()

        self.assertEqual(second_errors, [])
        self.assertEqual(second_counts.documents_written, 0)
        self.assertEqual(client.file_opens, 1)
        self.assertEqual(client.media_opens, 1)

    def test_incremental_sync_retries_total_capacity_skip_after_space_is_available(self) -> None:
        initial = WikiSyncer(self.database, self.client, self.paths)
        initial.sync()
        asset = self.database.list_wiki_assets("file_1")[0]
        self.database.update_wiki_asset(
            int(asset["id"]),
            status="skipped",
            error=WIKI_ASSET_TOTAL_CAPACITY_ERROR,
        )
        used_bytes = self.database.wiki_asset_bytes()

        blocked = WikiSyncer(
            self.database,
            self.client,
            self.paths,
            max_asset_bytes=used_bytes,
        )
        blocked_counts, blocked_errors = blocked.sync()

        self.assertEqual(blocked_errors, [])
        self.assertEqual(blocked_counts.documents_written, 0)
        self.assertEqual(self.client.file_opens, 1)

        available = WikiSyncer(
            self.database,
            self.client,
            self.paths,
            max_asset_bytes=used_bytes + 1024,
        )
        recovered_counts, recovered_errors = available.sync()

        self.assertEqual(recovered_errors, [])
        self.assertEqual(recovered_counts.assets_downloaded, 1)
        self.assertEqual(self.client.file_opens, 2)
        recovered = self.database.list_wiki_assets("file_1")[0]
        self.assertEqual(recovered["status"], "downloaded")
        self.assertIsNone(recovered["error"])

    def test_incremental_sync_redownloads_missing_local_asset(self) -> None:
        syncer = WikiSyncer(self.database, self.client, self.paths)
        syncer.sync()
        asset = self.database.list_wiki_assets("doc_1")[0]
        local_path = self.paths.root / asset["local_path"]
        local_path.unlink()

        second_counts, second_errors = syncer.sync()

        self.assertEqual(second_errors, [])
        self.assertEqual(second_counts.assets_downloaded, 1)
        self.assertEqual(self.client.media_opens, 2)
        self.assertTrue(local_path.is_file())

    def test_incremental_sync_treats_unresolvable_asset_path_as_incomplete(self) -> None:
        syncer = WikiSyncer(self.database, self.client, self.paths)
        syncer.sync()
        asset = self.database.list_wiki_assets("doc_1")[0]
        loop = self.paths.root / "synthetic-symlink-loop"
        loop.symlink_to(loop)
        self.database.update_wiki_asset(int(asset["id"]), local_path=str(loop))

        second_counts, second_errors = syncer.sync()

        self.assertEqual(second_errors, [])
        self.assertEqual(second_counts.assets_downloaded, 1)
        self.assertEqual(self.client.media_opens, 2)
        recovered = self.database.list_wiki_assets("doc_1")[0]
        self.assertNotEqual(recovered["local_path"], str(loop))

    def test_rendering_escapes_document_text(self) -> None:
        block = {
            "block_id": "text",
            "block_type": 2,
            "text": {"elements": [{"text_run": {"content": "<script>bad()</script>"}}]},
        }
        self.assertEqual(block_text(block), "<script>bad()</script>")
        rendered = render_blocks([block], {})
        self.assertIn("&lt;script&gt;", rendered)
        self.assertNotIn("<script>", rendered)

    def test_rendering_preserves_only_safe_links_and_resource_states(self) -> None:
        block = {
            "block_id": "text",
            "block_type": 2,
            "text": {
                "elements": [
                    {
                        "text_run": {
                            "content": "安全链接",
                            "text_element_style": {
                                "link": {"url": "https%3A%2F%2Fexample.com%2Fa%3Fb%3D1"}
                            },
                        }
                    },
                    {
                        "text_run": {
                            "content": "危险链接",
                            "text_element_style": {"link": {"url": "javascript%3Aalert%281%29"}},
                        }
                    },
                    {"mention_doc": {"title": "飞书文档", "url": "https://example.com/doc"}},
                ]
            },
        }
        image = {
            "block_id": "image",
            "block_type": 27,
            "image": {"token": "image_token", "name": "示意图.png"},
        }
        missing_file = {
            "block_id": "file",
            "block_type": 23,
            "file": {"token": "file_token", "name": "证据.pdf"},
        }

        rendered = render_blocks(
            [block, image, missing_file],
            {("image_token", "image"): 7, ("file_token", "file"): 8},
            {
                ("image_token", "image"): {"status": "downloaded"},
                ("file_token", "file"): {"status": "error", "error": "资源不可见"},
            },
        )

        self.assertIn('href="https://example.com/a?b=1"', rendered)
        self.assertIn('rel="noopener noreferrer"', rendered)
        self.assertIn('href="https://example.com/doc"', rendered)
        self.assertNotIn("javascript:", rendered)
        self.assertIn("危险链接", rendered)
        self.assertIn('href="/api/wiki/assets/7"', rendered)
        self.assertIn('decoding="async"', rendered)
        self.assertIn("证据.pdf：资源不可见", rendered)
        self.assertNotIn("/api/wiki/preview/8", rendered)


if __name__ == "__main__":
    unittest.main()
