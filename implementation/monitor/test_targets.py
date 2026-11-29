import json
import subprocess
import sys
import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import patch

import targets


class TargetConfigurationTests(unittest.TestCase):
    def test_multiple_distinct_accounts_same_platform(self):
        result = targets.normalize_targets([
            {"platform": "douyin", "account_id": "MS4wLjAB-example_01", "name": "甲"},
            {"platform": "douyin", "account_id": "MS4wLjAB-example_02", "name": "乙"},
            {"platform": "tonghuashun", "account_id": "account_01"},
        ])
        self.assertEqual(len(result), 3)
        self.assertEqual(result[0]["name"], "甲")
        self.assertEqual(result[2]["account_id"], "account_01")

    def test_official_profile_urls_extract_stable_ids(self):
        result = targets.normalize_targets([
            {"platform": "douyin", "account_id": "https://www.douyin.com/user/MS4wLjAB-123?share=1"},
            {"platform": "tonghuashun", "account_id": "https://t.10jqka.com.cn/lgt/user_page/?user_code=user_123"},
        ])
        self.assertEqual([item["account_id"] for item in result], ["MS4wLjAB-123", "user_123"])

    def test_rejects_wrong_host_short_link_and_duplicate_ids(self):
        invalid = [
            {"platform": "douyin", "account_id": "https://www.douyin.com.attacker.example/user/example"},
            {"platform": "douyin", "account_id": "https://v.douyin.com/short"},
            {"platform": "tonghuashun", "account_id": "https://t.10jqka.com.cn/user?user_code=a&user_code=b"},
            {"platform": "douyin", "account_id": "safe_id", "author_uid": "not-numeric"},
            {"platform": "douyin", "account_id": "safe_id", "name": "line\nbreak"},
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                targets.normalize_target(value)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            targets.normalize_targets([{"platform": "douyin", "account_id": "safe_id"}] * 2)

    def test_config_file_does_not_silently_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "targets.json"
            with self.assertRaises(ValueError):
                targets.load_targets(path)
            path.write_text(json.dumps([]), encoding="utf-8")
            with self.assertRaises(ValueError):
                targets.load_targets(path)
            path.write_text(json.dumps([{"platform": "douyin", "account_id": "abc_123"}]), encoding="utf-8")
            self.assertEqual(targets.load_targets(path)[0]["account_id"], "abc_123")

    def test_add_and_remove_are_atomic_and_do_not_touch_other_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch.dict(os.environ, {"LOCAL_CONTENT_MONITOR_STATE_DIR": str(Path(temporary) / 'state')}):
                path = Path(temporary) / "targets.json"
                first = {"platform": "douyin", "account_id": "abc_123", "name": "甲"}
                second = {"platform": "tonghuashun", "account_id": "def_456", "name": "乙"}
                self.assertEqual(targets.update_targets(path, "add", first), [first])
                self.assertEqual(len(targets.update_targets(path, "add", second)), 2)
                original = path.read_bytes()
                with self.assertRaisesRegex(ValueError, "already"):
                    targets.update_targets(path, "add", first)
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(targets.update_targets(path, "remove", first), [second])
                self.assertEqual(targets.load_targets(path), [second])
                self.assertEqual(targets.update_targets(path, "remove", second), [])
                with self.assertRaises(ValueError):
                    targets.load_targets(path)
                self.assertEqual(targets.load_targets(path, allow_empty=True), [])

    def test_removal_waits_for_active_monitor_run(self):
        from platform_support import acquire_file_lock
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.dict(os.environ, {"LOCAL_CONTENT_MONITOR_STATE_DIR": str(root / 'state')}):
                config_dir = root / 'custom-config'
                config_dir.mkdir()
                path = config_dir / 'targets.json'
                item = {"platform": "douyin", "account_id": "author_1"}
                targets.update_targets(path, 'add', item)
                lockpath = path.with_name(path.name + '.lock')
                command = [sys.executable, '-B', str(Path(targets.__file__)), '--file', str(path),
                           'remove', '--platform', 'douyin', '--account-id', 'author_1']
                with lockpath.open('a+') as lock:
                    acquire_file_lock(lock)
                    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                    try:
                        with self.assertRaises(subprocess.TimeoutExpired):
                            process.wait(timeout=0.3)
                    except Exception:
                        process.kill()
                        process.communicate()
                        raise
                try:
                    _, errors = process.communicate(timeout=10)
                except Exception:
                    process.kill()
                    process.communicate()
                    raise
                self.assertEqual(process.returncode, 0, errors)
                self.assertEqual(targets.load_targets(path, allow_empty=True), [])


if __name__ == "__main__":
    unittest.main()
