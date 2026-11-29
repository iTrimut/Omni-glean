"""Offline checks for the single-file HTML export; no network, no browser."""
import json
import tempfile
import unittest
from pathlib import Path

import archive_md
import export_html

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000a49444154789c6360000002000100ffff0300000600"
    "0557bfabd40000000049454e44ae426082"
)


def write_document(root: Path, *, name: str, source: str, post_id: str, author: str,
                   title: str, text: str, published: str, image: str = "") -> Path:
    """Write a registered archive document directly, without any network call."""
    body = [
        "---",
        'schema: "local-content-monitor.archive.v1"',
        'source: %s' % json.dumps(source),
        'id: %s' % json.dumps(post_id),
        'author: %s' % json.dumps(author, ensure_ascii=False),
        'title: %s' % json.dumps(title, ensure_ascii=False),
        'published_at: %s' % json.dumps(published),
        'source_url: %s' % json.dumps("https://example.com/%s/%s" % (source, post_id)),
        "---",
        "",
        "# %s" % title,
        "",
        "## 原文",
        "",
        archive_md.TEXT_START,
        text,
        archive_md.TEXT_END,
        "",
        "## 配图",
        "",
    ]
    if image:
        body.append("![配图 1](<%s>)" % image)
    path = root / name
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path


class ExportHtmlTests(unittest.TestCase):
    def test_page_carries_author_time_title_text_and_escapes_markup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_document(root, name="2026-11-29_10-00-00_抖音_a1.md", source="douyin",
                           post_id="a1", author="测试作者", title="标题 <script>alert(1)</script>",
                           text="正文第一段\n\n第二段 & 符号", published="2026-11-29T10:00:00+08:00")
            write_document(root, name="2026-11-28_09-00-00_同花顺_b2.md", source="tonghuashun",
                           post_id="b2", author="另一位", title="另一篇",
                           text="同花顺正文", published="2026-11-28T09:00:00+08:00")
            summary = export_html.build(root)
            page = (root / "index.html").read_text(encoding="utf-8")
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["entries"], 2)
        self.assertEqual(summary["authors"], 2)
        self.assertIn("测试作者", page)
        self.assertIn("2026-11-29 10:00", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("2026-11-29_10-00-00_抖音_a1.md", page)
        self.assertIn("同花顺", page)

    def test_unknown_time_is_labelled_instead_of_guessed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_document(root, name="未知发布时间_抖音_c3.md", source="douyin", post_id="c3",
                           author="无时间作者", title="没有发布时间", text="内容",
                           published="")
            summary = export_html.build(root)
            page = (root / "index.html").read_text(encoding="utf-8")
        self.assertEqual(summary["entries"], 1)
        self.assertIn(export_html.UNKNOWN_TIME, page)

    def test_local_image_is_referenced_or_embedded(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "配图" / "aa").mkdir(parents=True)
            (root / "配图" / "aa" / "shot.png").write_bytes(PNG)
            write_document(root, name="2026-11-29_11-00-00_抖音_d4.md", source="douyin",
                           post_id="d4", author="图作者", title="带图", text="看图",
                           published="2026-11-29T11:00:00+08:00", image="配图/aa/shot.png")
            plain = export_html.build(root)
            linked = (root / "index.html").read_text(encoding="utf-8")
            embedded = export_html.build(root, root / "single.html", embed_images=True)
            inlined = (root / "single.html").read_text(encoding="utf-8")
        self.assertEqual(plain["images"], 1)
        self.assertIn("配图/aa/shot.png", linked)
        self.assertEqual(embedded["images"], 1)
        self.assertIn("data:image/png;base64,", inlined)
        self.assertGreater(embedded["bytes"], plain["bytes"])

    def test_date_sidebar_lists_each_day_with_counts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_document(root, name="2026-11-29_a.md", source="douyin", post_id="a",
                           author="作者甲", title="当天一", text="x",
                           published="2026-11-29T09:00:00+08:00")
            write_document(root, name="2026-11-29_b.md", source="douyin", post_id="b",
                           author="作者乙", title="当天二", text="x",
                           published="2026-11-29T21:00:00+08:00")
            write_document(root, name="2026-11-28_c.md", source="tonghuashun", post_id="c",
                           author="作者甲", title="前一天", text="x",
                           published="2026-11-28T10:00:00+08:00")
            write_document(root, name="未知时间_d.md", source="douyin", post_id="d",
                           author="作者丙", title="没时间", text="x", published="")
            summary = export_html.build(root)
            page = (root / "index.html").read_text(encoding="utf-8")
        self.assertEqual(summary["entries"], 4)
        self.assertIn('class="dates"', page)
        self.assertIn('data-day="2026-11-29"', page)
        self.assertIn('data-day="2026-11-28"', page)
        self.assertIn('11-29', page)
        self.assertIn('未知时间', page)
        # 每张卡片都带 data-day，未知时间的卡片为空值
        self.assertEqual(page.count('data-day="2026-11-29"'), 3)  # 1 个日期按钮 + 2 张卡片
        self.assertIn('data-day=""', page)

    def test_empty_archive_still_writes_a_readable_page(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            summary = export_html.build(root)
            page = (root / "index.html").read_text(encoding="utf-8")
        self.assertEqual(summary["entries"], 0)
        self.assertIn("归档里还没有文章", page)

    def test_missing_archive_is_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "nope"
            with self.assertRaises(ValueError):
                export_html.build(missing)


if __name__ == "__main__":
    unittest.main()
