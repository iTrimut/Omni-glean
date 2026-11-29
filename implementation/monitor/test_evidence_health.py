import json
import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from evidence_health import inspect_evidence
from platform_support import is_private_file


class EvidenceHealthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE deliveries (client_id TEXT PRIMARY KEY,status TEXT);
            CREATE TABLE grok_webhook_items (client_id TEXT PRIMARY KEY,event_id TEXT);
            CREATE TABLE grok_webhook_events (event_id TEXT PRIMARY KEY,last_attempt REAL,status TEXT);
            CREATE TABLE runtime (key TEXT PRIMARY KEY,value TEXT);
            INSERT INTO deliveries VALUES ('client-1','pending');
            INSERT INTO grok_webhook_items VALUES ('client-1','event-1');
            INSERT INTO grok_webhook_events VALUES ('event-1',1000,'dispatched');
        """)

    def evidence(self, *, mtime=1001, name="evidence.json", **fields):
        value = {"client_id": "client-1", "event_id": "event-1", **fields}
        path = self.directory / name
        path.write_text(json.dumps(value), encoding="utf-8")
        os.chmod(path, 0o644)
        os.utime(path, (mtime, mtime))
        return path

    def block(self):
        row = self.db.execute("SELECT value FROM runtime WHERE key='grok_delivery_blocked'").fetchone()
        return json.loads(row[0]) if row else None

    def test_recursive_secrets_removed_ret_ids_media_and_ack_retained(self):
        path = self.evidence(tool_result={
            "ret": 0, "context_token": "context-secret", "to_user_id": "actual-user",
            "media": {"width": 123, "height": 456, "filekey": "file-id", "aes_key": "key-secret"},
            "nested": [{"contextToken": "second-secret", "Authorization": "bearer-secret"}],
        }, token="token-secret", bot_token="bot-secret", headers={"Cookie": "cookie-secret"},
            api_key="api-secret", secret="secret-value", ack={"returncode": 0, "output": "ACK ok"},
            receipt_id="actual-receipt")
        report = inspect_evidence(self.db, self.directory)
        saved = json.loads(path.read_text())
        for secret in ("context-secret", "key-secret", "second-secret", "bearer-secret", "token-secret", "bot-secret", "cookie-secret", "api-secret", "secret-value"):
            self.assertNotIn(secret, path.read_text())
        self.assertEqual(saved["tool_result"]["ret"], 0)
        self.assertEqual(saved["tool_result"]["to_user_id"], "actual-user")
        self.assertEqual(saved["tool_result"]["media"], {"width": 123, "height": 456, "filekey": "file-id"})
        self.assertEqual(saved["ack"], {"returncode": 0, "output": "ACK ok"})
        self.assertEqual(saved["receipt_id"], "actual-receipt")
        self.assertTrue(is_private_file(path))
        self.assertEqual(path.stat().st_mtime, 1001)
        self.assertEqual(report["credential_fields_removed"], 9)
        self.assertIsNone(self.block())

    def test_old_failure_never_blocks_even_after_repeated_sanitization(self):
        path = self.evidence(mtime=999, tool_result={"ret": -2, "context_token": "secret"})
        self.assertFalse(inspect_evidence(self.db, self.directory)["block_written"])
        self.assertFalse(inspect_evidence(self.db, self.directory)["block_written"])
        self.assertEqual(path.stat().st_mtime, 999)
        self.assertIsNone(self.block())

    def test_fresh_matching_nonzero_ret_blocks_without_changing_delivery_or_event(self):
        self.evidence(tool_result={"ret": -2, "error": "do not log arbitrary error text"})
        before_delivery = self.db.execute("SELECT * FROM deliveries").fetchall()
        before_event = self.db.execute("SELECT * FROM grok_webhook_events").fetchall()
        report = inspect_evidence(self.db, self.directory)
        self.assertTrue(report["block_written"])
        block = self.block()
        self.assertEqual(block["reason"], "verified_grok_delivery_failure")
        self.assertEqual(block["evidence"][0]["ret"], -2)
        self.assertEqual(block["evidence"][0]["evidence_file"], "evidence.json")
        self.assertNotIn("do not log arbitrary error text", json.dumps(block))
        self.assertEqual(before_delivery, self.db.execute("SELECT * FROM deliveries").fetchall())
        self.assertEqual(before_event, self.db.execute("SELECT * FROM grok_webhook_events").fetchall())

    def test_known_prepare_failed_error_blocks_but_public_text_does_not(self):
        self.evidence(payload="ret=-2 prepare failed", result={"error": "ret = -2: prepare failed"})
        self.assertTrue(inspect_evidence(self.db, self.directory)["block_written"])
        self.assertEqual(self.block()["evidence"][0]["reason"], "prepare_failed")
        self.db.execute("DELETE FROM runtime")
        self.evidence(payload="ret=-2 prepare failed", ack={"ret": -2}, tool_result={"error": "unrelated timeout"})
        self.assertFalse(inspect_evidence(self.db, self.directory)["block_written"])
        self.assertIsNone(self.block())

    def test_mismatched_ids_and_accepted_items_do_not_block(self):
        for fields in ({"client_id": "other-client"}, {"event_id": "old-event"}):
            with self.subTest(fields=fields):
                self.evidence(**fields, wechat_send={"ret": -2})
                self.assertFalse(inspect_evidence(self.db, self.directory)["block_written"])
        self.db.execute("UPDATE deliveries SET status='accepted'")
        path = self.evidence(wechat_send={"ret": -2, "contextToken": "secret"}, ack_rc=0)
        self.assertFalse(inspect_evidence(self.db, self.directory)["block_written"])
        self.assertNotIn("secret", path.read_text())
        self.assertEqual(json.loads(path.read_text())["ack_rc"], 0)

    def test_json_serialized_tool_response_is_scrubbed_and_checked(self):
        path = self.evidence(tool_result=json.dumps({"ret": -2, "context_token": "nested-secret"}))
        self.assertTrue(inspect_evidence(self.db, self.directory)["block_written"])
        inner = json.loads(json.loads(path.read_text())["tool_result"])
        self.assertEqual(inner, {"ret": -2})

    def test_unknown_results_do_not_ack_or_clear_existing_block(self):
        self.db.execute("INSERT INTO runtime VALUES ('grok_delivery_blocked','{\"reason\":\"existing\"}')")
        self.evidence(tool_result={"ok": True}, ack={"returncode": 0})
        report = inspect_evidence(self.db, self.directory)
        self.assertFalse(report["block_written"])
        self.assertEqual(self.block(), {"reason": "existing"})
        self.assertEqual(self.db.execute("SELECT status FROM deliveries").fetchone()[0], "pending")

    def test_acl_verified_file_is_not_rewritten_just_for_posix_mode_bits(self):
        path=self.evidence(tool_result={"ret":0})
        inode=path.stat().st_ino
        with patch("evidence_health.is_private_file",return_value=True):
            report=inspect_evidence(self.db,self.directory)
        self.assertEqual(report["files_sanitized"],0)
        self.assertEqual(path.stat().st_ino,inode)

    def test_failed_private_output_setup_leaves_original_and_closes_temp_handle(self):
        path=self.evidence(tool_result={"ret":0,"context_token":"temporary-secret"})
        captured=[]
        def fail(_path,*,fd):
            captured.append(fd)
            raise PermissionError("ACL setup failed")
        with patch("evidence_health.prepare_private_output",side_effect=fail):
            report=inspect_evidence(self.db,self.directory)
        self.assertEqual(report["files_sanitized"],0)
        self.assertTrue(report["errors"])
        self.assertIn("temporary-secret",path.read_text())
        self.assertEqual(list(self.directory.glob('.evidence-redact-*')),[])
        for descriptor in captured:
            with self.assertRaises(OSError):os.fstat(descriptor)


if __name__ == "__main__":
    unittest.main()
