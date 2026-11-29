import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import archive_md
import media_cache

PNG = bytes.fromhex("89504e470d0a1a0a") + b"test-bitmap-payload"
IMAGE = "https://u.thsi.cn/imgsrc/example.png?signature=a%2Bb&expires=1"


def record(**changes):
    value = {"source": "tonghuashun", "author": "示例作者", "id": "123456",
             "title": "", "text": "原始主题\n完整原文。\r\n保留结尾\r",
             "published_at": "2026-11-08T12:34:56+08:00", "url": "https://t.10jqka.com.cn/post/123456",
             "images": [IMAGE], "fetched_at": "2026-11-09T01:00:00+08:00"}
    value.update(changes)
    return value


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "示例作者"
        self.download = patch.object(media_cache, "_download_image", return_value=(PNG, ".png"))
        self.mock_download = self.download.start()

    def tearDown(self):
        self.download.stop()
        self.temp.cleanup()

    def test_full_text_title_time_and_actual_local_file_roundtrip(self):
        original = record(text="标题\n" + "完整原文。" * 3000 + "\r\n末尾\r")
        result = archive_md.sync_source_records([original], self.root)
        self.assertEqual(result["created"], 1)
        entry, = archive_md.read_entries(self.root)
        self.assertEqual(entry["text"], original["text"])
        self.assertEqual(entry["title"], "标题")
        self.assertEqual(entry["published_at"], original["published_at"])
        self.assertEqual(entry["images"], [IMAGE])
        local, = entry["local_images"]
        self.assertEqual(local["status"], "downloaded")
        self.assertEqual((self.root / local["path"]).read_bytes(), PNG)
        self.assertTrue(Path(entry["md_path"]).name.startswith("2026-11-08_12-34-56_同花顺_"))

    def test_source_unchanged_preserves_manual_md_and_updates_only_signed_transport_url(self):
        original = record()
        archive_md.sync_source_records([original], self.root)
        path = next(self.root.glob("*.md"))
        edited = path.read_text().replace('title: "原始主题"', 'title: "手工主题"').replace("完整原文。", "手工修改的全文。")
        path.write_text(edited)
        stamp = path.stat().st_mtime_ns
        refreshed = dict(original, fetched_at="later", images=[IMAGE.replace("expires=1", "expires=2")])
        result = archive_md.sync_source_records([refreshed], self.root)
        self.assertEqual(result["unchanged"], 1)
        self.assertEqual(path.stat().st_mtime_ns, stamp)
        self.assertEqual(path.read_text(), edited)
        entry, = archive_md.read_entries(self.root)
        self.assertEqual(entry["title"], "手工主题")
        self.assertIn("手工修改的全文。", entry["text"])
        self.assertEqual(entry["images"], refreshed["images"])
        self.assertEqual(self.mock_download.call_count, 1)

    def test_source_update_moves_date_name_and_preserves_user_version_in_history(self):
        original = record()
        archive_md.sync_source_records([original], self.root)
        old_path = next(self.root.glob("*.md"))
        old_text = old_path.read_text() + "\n用户备注\n"
        old_path.write_text(old_text)
        changed = dict(original, text="来源的新内容", published_at="2026-11-09T00:00:01+08:00")
        result = archive_md.sync_source_records([changed], self.root)
        self.assertEqual((result["updated"], result["moved"]), (1, 1))
        self.assertFalse(old_path.exists())
        history = list((self.root / ".history").rglob("*.md"))
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].read_text(), old_text)
        entries = archive_md.read_entries(self.root)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["text"], changed["text"])

    def test_failed_image_can_retry_without_rewriting_md(self):
        self.mock_download.side_effect = media_cache.MediaCacheError("image_http_503")
        result = archive_md.sync_source_records([record()], self.root)
        self.assertEqual(result["image_failed"], 1)
        path = next(self.root.glob("*.md"))
        stamp = path.stat().st_mtime_ns
        entry, = archive_md.read_entries(self.root)
        self.assertEqual(entry["local_images"][0]["status"], "failed")
        self.mock_download.side_effect = None
        result = archive_md.sync_source_records([record()], self.root)
        self.assertEqual(result["image_downloaded"], 1)
        self.assertEqual(path.stat().st_mtime_ns, stamp)
        entry, = archive_md.read_entries(self.root)
        self.assertEqual(entry["local_images"][0]["status"], "downloaded")
        self.assertTrue(Path(entry["local_images"][0]["absolute_path"]).is_file())

    def test_manual_picture_refs_and_image_removal_are_visible(self):
        archive_md.sync_source_records([record()], self.root)
        path = next(self.root.glob("*.md"))
        text = path.read_text()
        text = text[:text.index("## 配图")] + "## 配图\n\n![自行配图](<配图/custom.png>)\n"
        (self.root / "配图/custom.png").write_bytes(PNG)
        path.write_text(text)
        entry, = archive_md.read_entries(self.root)
        self.assertEqual(entry["images"], [])
        self.assertEqual(entry["manual_image_refs"], ["配图/custom.png"])
        self.assertEqual(entry["local_images"][0]["status"], "manual")
        self.assertEqual(entry["image_file_hashes"], ["配图/custom.png|" + hashlib.sha256(PNG).hexdigest()])

    def test_same_image_path_replacement_uses_actual_bytes_not_manifest_hash(self):
        archive_md.sync_source_records([record()], self.root)
        first, = archive_md.read_entries(self.root)
        md_path = Path(first["md_path"])
        md_stamp = md_path.stat().st_mtime_ns
        image_path = self.root / first["local_images"][0]["path"]
        changed = PNG + b"replacement image bytes"
        image_path.write_bytes(changed)
        second, = archive_md.read_entries(self.root)
        self.assertNotEqual(first["image_file_hashes"], second["image_file_hashes"])
        self.assertEqual(second["image_file_hashes"], [media_cache.canonical_image_url(IMAGE) + "|" + hashlib.sha256(changed).hexdigest()])
        self.assertEqual(second["local_images"][0]["sha256"], hashlib.sha256(PNG).hexdigest())
        self.assertEqual(second["local_images"][0]["status"], "downloaded")
        self.assertEqual(md_path.stat().st_mtime_ns, md_stamp)

    def test_image_stat_cache_and_touch_with_same_bytes_do_not_change_fingerprint(self):
        archive_md.sync_source_records([record()], self.root)
        with archive_md._FILE_HASH_LOCK:
            archive_md._FILE_HASH_CACHE.clear()
        original_sha = hashlib.sha256
        with patch.object(archive_md.hashlib, "sha256", wraps=original_sha) as sha:
            first, = archive_md.read_entries(self.root)
            second, = archive_md.read_entries(self.root)
            self.assertEqual(sha.call_count, 1)
            image_path = self.root / first["local_images"][0]["path"]
            stamp = image_path.stat()
            os.utime(image_path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
            touched, = archive_md.read_entries(self.root)
            final, = archive_md.read_entries(self.root)
            self.assertEqual(sha.call_count, 2)
        self.assertEqual(first["image_file_hashes"], second["image_file_hashes"])
        self.assertEqual(first["image_file_hashes"], touched["image_file_hashes"])
        self.assertEqual(first["image_file_hashes"], final["image_file_hashes"])

    def test_oversized_picture_has_empty_hash_without_losing_text_or_changing_status(self):
        archive_md.sync_source_records([record()], self.root)
        first, = archive_md.read_entries(self.root)
        image_path = self.root / first["local_images"][0]["path"]
        with image_path.open("r+b") as image:
            image.truncate(media_cache.MAX_IMAGE_BYTES + 1)
        second, = archive_md.read_entries(self.root)
        self.assertEqual(second["image_file_hashes"], [media_cache.canonical_image_url(IMAGE) + "|"])
        self.assertEqual(second["text"], first["text"])
        self.assertEqual(second["local_images"][0]["status"], first["local_images"][0]["status"])

    def test_unregistered_md_symlinks_and_history_are_not_dashboard_entries(self):
        archive_md.sync_source_records([record(images=[])], self.root)
        (self.root / "用户自己的文件.md").write_text("# 普通文件")
        outside = Path(self.temp.name) / "outside.md"
        outside.write_text(next(self.root.glob("2026*.md")).read_text())
        try:
            (self.root / "linked.md").symlink_to(outside)
        except OSError:
            # Windows may require Developer Mode or elevated rights for symlinks.
            # Still test that the unrelated ordinary document is not indexed.
            if os.name != 'nt':
                raise
        self.assertEqual(len(archive_md.read_entries(self.root)), 1)

    def test_fingerprint_ignores_signature_and_fetch_time_but_not_source_content(self):
        first = record()
        refreshed = dict(first, images=[IMAGE.replace("signature=a%2Bb", "signature=another")], fetched_at="later")
        self.assertEqual(archive_md.core_fingerprint(first), archive_md.core_fingerprint(refreshed))
        self.assertNotEqual(archive_md.core_fingerprint(first), archive_md.core_fingerprint(dict(first, text="更改")))

    def test_only_observed_pc_cover_mirrors_share_a_fingerprint(self):
        first = record(cover_url="https://p3-pc-sign.douyinpic.com/tos-asset/photo.jpg?sig=one")
        mirrored = dict(first, cover_url="https://p9-pc-sign.douyinpic.com/tos-asset/photo.jpg?sig=two")
        self.assertEqual(archive_md.core_fingerprint(first), archive_md.core_fingerprint(mirrored))
        self.assertNotEqual(archive_md.core_fingerprint(first), archive_md.core_fingerprint(dict(mirrored, cover_url="https://p9-pc-sign.douyinpic.com/different-asset/photo.jpg")))
        regular_images = record(images=[first["cover_url"]])
        self.assertNotEqual(archive_md.core_fingerprint(regular_images), archive_md.core_fingerprint(dict(regular_images, images=[mirrored["cover_url"]])))
        self.assertNotEqual(archive_md.canonical_cover_url("https://p3-sign.douyinpic.com/asset.jpg"), archive_md.canonical_cover_url("https://p9-sign.douyinpic.com/asset.jpg"))

    def test_legacy_cover_hash_migration_preserves_md_edits_and_only_updates_index(self):
        old_cover = "https://p3-pc-sign.douyinpic.com/tos-asset/photo.jpg?sig=one"
        source = record(images=[], cover_url=old_cover)
        archive_md.sync_source_records([source], self.root)
        path = next(self.root.glob("*.md"))
        canonical_hash = archive_md.core_fingerprint(source)
        legacy_values = archive_md.core_values(source)
        legacy_values["cover_url"] = media_cache.canonical_image_url(old_cover)
        legacy_hash = archive_md._values_fingerprint(legacy_values)
        edited = path.read_text().replace(canonical_hash, legacy_hash).replace("完整原文。", "用户手改全文。")
        path.write_text(edited)
        index_path = self.root / ".archive/source_index.json"
        index = json.loads(index_path.read_text())
        index["records"]["tonghuashun:123456"]["source_hash"] = legacy_hash
        index_path.write_text(json.dumps(index))
        before = path.stat().st_mtime_ns
        fresh_cover = old_cover.replace("p3-pc-sign", "p9-pc-sign").replace("sig=one", "sig=two")
        result = archive_md.sync_source_records([dict(source, cover_url=fresh_cover)], self.root)
        self.assertEqual((result["unchanged"], result["updated"]), (1, 0))
        self.assertEqual(path.read_text(), edited)
        self.assertEqual(path.stat().st_mtime_ns, before)
        entry, = archive_md.read_entries(self.root)
        self.assertEqual(entry["cover_url"], fresh_cover)
        self.assertEqual(json.loads(index_path.read_text())["records"]["tonghuashun:123456"]["source_hash"], canonical_hash)


class MediaTests(unittest.TestCase):
    def test_dns_uses_the_same_total_download_deadline(self):
        def slow_dns(*args, **kwargs):
            time.sleep(0.1)
            return []

        started = time.monotonic()
        with patch.object(media_cache.socket, "getaddrinfo", side_effect=slow_dns):
            with self.assertRaisesRegex(media_cache.MediaCacheError, "timeout"):
                media_cache._validate_url(IMAGE, deadline=started + 0.01)
        self.assertLess(time.monotonic() - started, 0.08)

    def test_untrusted_host_is_marked_failed_without_network(self):
        with tempfile.TemporaryDirectory() as root, patch.object(media_cache, "_download_image") as download:
            cached = media_cache.cache_images(["https://not-thsi.cn/example.png"], Path(root))
            row, = cached.values()
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["error"], "untrusted_image_url")
            download.assert_not_called()

    def test_bounded_credential_free_download_and_redirect_validation(self):
        from curl_cffi import requests
        original_validate = media_cache._validate_url
        validate = lambda url, **kwargs: original_validate(url, check_dns=False)

        def oversized(url, **kwargs):
            self.assertNotIn("Cookie", kwargs["headers"])
            self.assertNotIn("Authorization", kwargs["headers"])
            self.assertFalse(kwargs["allow_redirects"])
            self.assertLessEqual(kwargs["timeout"], 20)
            self.assertEqual(kwargs["content_callback"](b"x" * 9), 0)
            raise OSError("write callback aborted")

        with patch.object(media_cache, "_validate_url", side_effect=validate), patch.object(media_cache, "MAX_IMAGE_BYTES", 8), patch.object(requests, "get", side_effect=oversized):
            with self.assertRaisesRegex(media_cache.MediaCacheError, "20mb"):
                media_cache._download_image(IMAGE)

        class Redirect:
            status_code = 302
            headers = {"location": "https://example.com/private.png"}

        with patch.object(media_cache, "_validate_url", side_effect=validate), patch.object(requests, "get", return_value=Redirect()) as get:
            with self.assertRaisesRegex(media_cache.MediaCacheError, "untrusted"):
                media_cache._download_image(IMAGE)
            self.assertEqual(get.call_count, 1)


if __name__ == "__main__":
    unittest.main()
