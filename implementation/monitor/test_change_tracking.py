import hashlib
import json
import sqlite3
import unittest

from change_tracking import content_hash, ensure_schema, image_identity, sync_entries


def record(**changes):
    result = {"source": "tonghuashun", "author": "示例作者", "id": "post-1", "title": "",
        "text": "原文首行。\n完整第二行。", "published_at": "2026-11-09T00:20:00+08:00",
        "url": "https://t.10jqka.com.cn/post/1", "images": ["https://u.thsi.cn/image/a.jpg?sign=old#one"],
        "local_images": [], "md_path": "/desktop/post.md"}
    result.update(changes)
    return result


def parts(post):
    return [("text", post["text"])] + [("image", url) for url in post.get("images", [])]


class ChangeTrackingTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE posts (source TEXT NOT NULL,id TEXT NOT NULL,data TEXT NOT NULL,
                discovered_at TEXT NOT NULL,PRIMARY KEY(source,id));
            CREATE TABLE deliveries (
                client_id TEXT PRIMARY KEY,source TEXT NOT NULL,post_id TEXT NOT NULL,
                part INTEGER NOT NULL,kind TEXT NOT NULL,payload TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
                last_attempt TEXT,accepted_at TEXT,last_result TEXT,
                next_attempt REAL NOT NULL DEFAULT 0,custom_meta TEXT DEFAULT 'keep',
                UNIQUE(source,post_id,part));
            CREATE INDEX deliveries_status ON deliveries(status);
            CREATE TABLE grok_webhook_items (client_id TEXT PRIMARY KEY,event_id TEXT);
            CREATE TABLE grok_webhook_events (event_id TEXT PRIMARY KEY,status TEXT);
        """)

    def baseline(self):
        post = record()
        self.db.execute("INSERT INTO posts VALUES (?,?,?,?)", (post["source"],post["id"],json.dumps(post,ensure_ascii=False),"old-time"))
        self.db.execute("""INSERT INTO deliveries (client_id,source,post_id,part,kind,payload,status,attempts,accepted_at,last_result,custom_meta)
            VALUES ('old-text','tonghuashun','post-1',0,'text','old text','accepted',3,'accepted-time','receipt','custom-value')""")
        self.db.execute("""INSERT INTO deliveries (client_id,source,post_id,part,kind,payload,status)
            VALUES ('old-image','tonghuashun','post-1',1,'image',?,'pending')""",(post["images"][0],))
        self.db.execute("INSERT INTO grok_webhook_items VALUES ('old-text','event-1')")
        self.db.execute("INSERT INTO grok_webhook_events VALUES ('event-1','dispatched')")
        self.db.commit()
        return post

    def test_migration_preserves_all_existing_state_and_links(self):
        self.baseline()
        before = self.db.execute("SELECT client_id,status,attempts,accepted_at,last_result,custom_meta FROM deliveries ORDER BY client_id").fetchall()
        report = ensure_schema(self.db)
        self.assertTrue(report["deliveries_migrated"])
        self.assertEqual(report["existing_posts_initialized"],1)
        self.assertEqual(before,self.db.execute("SELECT client_id,status,attempts,accepted_at,last_result,custom_meta FROM deliveries ORDER BY client_id").fetchall())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM grok_webhook_items wi JOIN deliveries d USING(client_id)").fetchone()[0],1)
        self.assertEqual(len(self.db.execute("PRAGMA table_info(posts)").fetchall()),4)
        self.assertEqual(self.db.execute("SELECT revision FROM deliveries WHERE client_id='old-text'").fetchone()[0],1)
        self.db.execute("""INSERT INTO deliveries (client_id,source,post_id,revision,part,kind,payload)
            VALUES ('new-revision','tonghuashun','post-1',2,0,'text','new text')""")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name='deliveries_status'").fetchone()[0],1)
        again = ensure_schema(self.db)
        self.assertFalse(again["deliveries_migrated"])
        self.assertEqual(again["existing_posts_initialized"],0)

    def test_bootstrap_title_fallback_and_metadata_changes_create_no_notification(self):
        post = self.baseline()
        changed = {**post,"title":"原文首行。","fetched_at":"now","updated_at":"different","mtime":500,"view_count":999,"local_images":[{"path":"/cache/rebuilt","status":"cached"}]}
        result = sync_entries(self.db,[changed],parts)
        self.assertEqual((result["new"],result["updated"],result["unchanged"],result["messages_queued"]),(0,0,1,0))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT data FROM posts").fetchone()[0],json.dumps(changed,ensure_ascii=False,sort_keys=True,separators=(",",":")))

    def test_new_post_uses_legacy_client_id_and_replay_is_idempotent(self):
        first = sync_entries(self.db,[record()],parts)
        expected="local-monitor-"+hashlib.sha256(b"tonghuashun:post-1:0").hexdigest()[:40]
        self.assertEqual(first["new"],1)
        self.assertEqual(self.db.execute("SELECT client_id FROM deliveries WHERE part=0").fetchone()[0],expected)
        replay=sync_entries(self.db,[record()],parts)
        self.assertEqual(replay["messages_queued"],0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0],2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM post_revisions").fetchone()[0],1)

    def test_original_text_update_creates_revision_and_preserves_old_receipts(self):
        self.baseline()
        captured=[]
        long_text="完整原文"*3000
        def callback(post):
            captured.append(post)
            return parts(post)
        result=sync_entries(self.db,[record(text=long_text)],callback)
        self.assertEqual(result["updated"],1)
        self.assertEqual(captured[0]["_revision"],2)
        self.assertIn("text",captured[0]["_change"]["fields"])
        self.assertEqual(captured[0]["_change"]["before"]["text"],"原文首行。\n完整第二行。")
        self.assertEqual(captured[0]["_change"]["after"]["text"],long_text)
        self.assertEqual(self.db.execute("SELECT payload FROM deliveries WHERE revision=2 AND kind='text'").fetchone()[0],long_text)
        self.assertEqual(self.db.execute("SELECT status FROM deliveries WHERE client_id='old-text'").fetchone()[0],"accepted")
        self.assertEqual(self.db.execute("SELECT COUNT(DISTINCT client_id) FROM deliveries").fetchone()[0],4)
        self.assertEqual(sync_entries(self.db,[record(text=long_text)],callback)["updated"],0)

    def test_signed_url_refreshes_only_current_revision_pending_images(self):
        self.baseline()
        ensure_schema(self.db)
        result=sync_entries(self.db,[record(images=["https://u.thsi.cn/image/a.jpg?sign=new#two"])],parts)
        self.assertEqual(result["updated"],0)
        self.assertEqual(result["image_urls_refreshed"],1)
        self.assertIn("sign=new",self.db.execute("SELECT payload FROM deliveries WHERE client_id='old-image'").fetchone()[0])
        sync_entries(self.db,[record(text="真实更新",images=["https://u.thsi.cn/image/a.jpg?sign=version2"])],parts)
        before=self.db.execute("SELECT payload FROM deliveries WHERE client_id='old-image'").fetchone()[0]
        refreshed=sync_entries(self.db,[record(text="真实更新",images=["https://u.thsi.cn/image/a.jpg?sign=latest"])],parts)
        self.assertEqual(refreshed["image_urls_refreshed"],1)
        self.assertEqual(self.db.execute("SELECT payload FROM deliveries WHERE client_id='old-image'").fetchone()[0],before)
        self.assertIn("sign=latest",self.db.execute("SELECT payload FROM deliveries WHERE revision=2 AND kind='image'").fetchone()[0])

    def test_image_identity_manual_image_and_cover_changes_are_core(self):
        sync_entries(self.db,[record()],parts)
        changed=record(images=["https://u.thsi.cn/image/b.jpg?sign=x"])
        self.assertEqual(sync_entries(self.db,[changed],parts)["updated"],1)
        changed={**changed,"manual_image_refs":["manual/picture.png"],"cover_url":"https://p3.douyinpic.com/cover.jpg?sign=one"}
        result=sync_entries(self.db,[changed],parts)
        self.assertEqual(result["updated"],1)
        self.assertEqual(result["revisions"][0]["change_fields"],["manual_image_refs","cover_url"])
        changed["cover_url"]="https://p3.douyinpic.com/cover.jpg?sign=two#fragment"
        self.assertEqual(sync_entries(self.db,[changed],parts)["updated"],0)

    def test_equivalent_time_and_image_scheme_are_not_core_changes(self):
        post=record()
        other=record(published_at="2026-11-08T16:20:00Z",images=["http://u.thsi.cn/image/a.jpg?different=query"])
        self.assertEqual(content_hash(post),content_hash(other))

    def test_callback_failure_rolls_back_revision_and_new_queue(self):
        self.baseline()
        ensure_schema(self.db)
        def fail(_):
            raise RuntimeError("format failed")
        with self.assertRaises(RuntimeError):sync_entries(self.db,[record(text="changed")],fail)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM post_revisions").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0],2)
        self.assertEqual(json.loads(self.db.execute("SELECT data FROM posts").fetchone()[0])["text"],record()["text"])

    def test_first_real_image_hash_is_learned_without_notifying_history(self):
        post=self.baseline()
        post["image_file_hashes"]=["https://u.thsi.cn/image/a.jpg|"+"a"*64]
        result=sync_entries(self.db,[post],parts)
        self.assertEqual((result["new"],result["updated"],result["messages_queued"]),(0,0,0))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM post_revisions").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0],2)
        self.assertEqual(json.loads(self.db.execute("SELECT data FROM posts").fetchone()[0])["image_file_hashes"],post["image_file_hashes"])
        self.assertEqual(self.db.execute("SELECT sha256 FROM post_image_hash_baselines").fetchone()[0],"a"*64)

    def test_same_image_reference_real_bytes_change_creates_one_revision(self):
        self.baseline()
        post=record(image_file_hashes=["https://u.thsi.cn/image/a.jpg|"+"a"*64])
        sync_entries(self.db,[post],parts)
        captured=[]
        def callback(value):
            captured.append(value)
            return parts(value)
        changed={**post,"image_file_hashes":["https://u.thsi.cn/image/a.jpg?new-signature|"+"b"*64]}
        result=sync_entries(self.db,[changed],callback)
        self.assertEqual(result["updated"],1)
        self.assertEqual(captured[0]["_revision"],2)
        self.assertEqual(captured[0]["_change"]["fields"],["image_file_hashes"])
        self.assertIn("a"*64,captured[0]["_change"]["before"]["image_file_hashes"][0])
        self.assertIn("b"*64,captured[0]["_change"]["after"]["image_file_hashes"][0])
        self.assertEqual(sync_entries(self.db,[changed],callback)["updated"],0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM post_revisions").fetchone()[0],2)

    def test_image_mtime_and_temporary_missing_file_do_not_erase_learned_hash(self):
        self.baseline()
        post=record(image_file_hashes=["https://u.thsi.cn/image/a.jpg|"+"a"*64],mtime=1)
        sync_entries(self.db,[post],parts)
        post["mtime"]=9999
        self.assertEqual(sync_entries(self.db,[post],parts)["updated"],0)
        post["image_file_hashes"]=["https://u.thsi.cn/image/a.jpg|"]
        self.assertEqual(sync_entries(self.db,[post],parts)["updated"],0)
        post["image_file_hashes"]=["https://u.thsi.cn/image/a.jpg|"+"b"*64]
        self.assertEqual(sync_entries(self.db,[post],parts)["updated"],1)

    def test_original_source_url_edit_notifies_once(self):
        self.baseline()
        changed=record(url="https://t.10jqka.com.cn/post/updated-source")
        result=sync_entries(self.db,[changed],parts)
        self.assertEqual(result["updated"],1)
        self.assertEqual(result["revisions"][0]["change_fields"],["url"])
        self.assertEqual(sync_entries(self.db,[changed],parts)["messages_queued"],0)

    def test_signed_url_refresh_does_not_require_callback_to_repeat_unchanged_images(self):
        self.baseline()
        updated=record(images=["https://u.thsi.cn/image/new.jpg?sign=first"])
        sync_entries(self.db,[updated],parts)
        refreshed=record(images=["https://u.thsi.cn/image/new.jpg?sign=second"])
        result=sync_entries(self.db,[refreshed],lambda post:[("text",post["text"])])
        self.assertEqual(result["messages_queued"],0)
        self.assertEqual(result["image_urls_refreshed"],1)
        payload=self.db.execute("SELECT payload FROM deliveries WHERE revision=2 AND kind='image'").fetchone()[0]
        self.assertIn("sign=second",payload)

    def test_observed_douyin_cover_mirrors_do_not_notify_but_normal_image_host_changes_do(self):
        self.baseline()
        old_cover="https://p3-pc-sign.douyinpic.com/tos-cover/asset.jpeg?sign=one"
        mirror_cover="https://p9-pc-sign.douyinpic.com/tos-cover/asset.jpeg?sign=two"
        original=record(cover_url=old_cover,image_file_hashes=[old_cover+"|"+"a"*64])
        sync_entries(self.db,[original],parts)
        mirrored={**original,"cover_url":mirror_cover,"image_file_hashes":[mirror_cover+"|"+"a"*64]}
        self.assertEqual(sync_entries(self.db,[mirrored],parts)["updated"],0)
        self.assertEqual(content_hash(original),content_hash(mirrored))
        mirrored["image_file_hashes"]=[mirror_cover+"|"+"b"*64]
        self.assertEqual(sync_entries(self.db,[mirrored],parts)["revisions"][0]["change_fields"],["image_file_hashes"])
        one=record(images=[old_cover])
        two=record(images=[mirror_cover])
        self.assertNotEqual(content_hash(one),content_hash(two))
        self.assertEqual(image_identity(old_cover,original),image_identity(mirror_cover,mirrored))
        self.assertNotEqual(image_identity(old_cover),image_identity(mirror_cover))
        canonical=image_identity(old_cover,original)
        self.assertEqual(image_identity(canonical,original),canonical)


if __name__=="__main__":
    unittest.main()
