"""Read-only per-author status with synthetic, private local state."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import maintain
import multi_monitor
import setup_support


class AuthorStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        if os.name == 'nt':
            from secure_cookie_storage import prepare_private_directory
            prepare_private_directory(self.root)
        self.state = self.root / 'state'
        self.state.mkdir(mode=0o700)
        if os.name == 'nt':
            prepare_private_directory(self.state)
        self.config = self.root / 'targets.json'
        self.items = [{'platform':'douyin','account_id':'synthetic_a','name':'示例甲'},
                      {'platform':'douyin','account_id':'synthetic_b','name':'示例乙'},
                      {'platform':'tonghuashun','account_id':'synthetic_c'}]
        self.write_config(self.items)
        self.now = datetime(2026, 11, 27, 1, 3, tzinfo=timezone.utc)

    def write_config(self, value):
        setup_support.private_write(self.config, json.dumps(value, ensure_ascii=False))

    def make_db(self):
        path = self.state / 'monitor.sqlite3'
        db = sqlite3.connect(path)
        multi_monitor.ensure_target_schema(db)
        db.executemany('INSERT INTO monitor_target_health VALUES (?,?,?,?,?,?,?)', [
            ('douyin','synthetic_a','2026-11-27T01:00:00+00:00','2026-11-27T01:00:00+00:00',1,'ok',None),
            ('douyin','synthetic_b','2026-11-27T01:01:00+00:00','2026-11-26T01:00:00+00:00',0,'error','sensitive-exception-text'),
            ('douyin','removed','2026-11-27T01:02:00+00:00','2026-11-27T01:02:00+00:00',1,'ok',None),
        ])
        db.executemany('INSERT INTO monitor_scan_progress VALUES (?,?,?,?,?)', [
            ('douyin','synthetic_a',None,'complete',None),
            ('douyin','synthetic_b','123','unverified','page_failed'),
        ])
        db.commit(); db.close()
        if os.name != 'nt':
            path.chmod(0o600)

    def test_missing_database_is_pending_and_creates_nothing(self):
        before = set(self.state.iterdir())
        result = maintain.author_status(self.root, now=self.now)
        self.assertEqual(result['summary'], {'douyin':{'last_results':{'pending':2},'freshness':{'unknown':2}},
                                              'tonghuashun':{'last_results':{'pending':1},'freshness':{'unknown':1}}})
        self.assertNotIn('targets', result)
        self.assertEqual(set(self.state.iterdir()), before)

    def test_default_is_aggregate_and_details_report_last_result_not_old_success(self):
        self.make_db()
        result = maintain.author_status(self.root, now=self.now)
        self.assertEqual(result['summary'], {'douyin':{'last_results':{'ok':1,'error':1},'freshness':{'recent':2}},
                                              'tonghuashun':{'last_results':{'pending':1},'freshness':{'unknown':1}}})
        text = json.dumps(result, ensure_ascii=False)
        for secret in ('synthetic_a', 'synthetic_b', '示例甲', 'sensitive-exception-text', 'removed'):
            self.assertNotIn(secret, text)
        detailed = maintain.author_status(self.root, local_details=True, now=self.now)
        targets = {item['account_id']:item for item in detailed['targets']}
        self.assertEqual(set(targets), {'synthetic_a','synthetic_b','synthetic_c'})
        self.assertEqual(targets['synthetic_b']['last_result'], 'error')
        self.assertEqual(targets['synthetic_b']['last_success'], '2026-11-26T01:00:00+00:00')
        self.assertEqual(targets['synthetic_b']['history_last_state'], 'unverified')
        self.assertEqual(targets['synthetic_b']['history_last_reason'], 'page_failed')
        self.assertNotIn('sensitive-exception-text', json.dumps(detailed, ensure_ascii=False))

    def test_access_pause_is_visible_without_exposing_login_directory(self):
        from douyin_access import AccessState
        cookie = self.state / 'douyin_cookie.txt'
        AccessState('.douyin-login-sensitive').save(cookie)
        result = maintain.author_status(self.root, now=self.now)
        self.assertEqual(result['douyin_access'], {'state':'verification_required'})
        self.assertNotIn('sensitive', json.dumps(result))
        deadline = int(self.now.timestamp()) + 3600
        AccessState(retry_at=deadline).save(cookie)
        result = maintain.author_status(self.root, now=self.now)
        self.assertEqual(result['douyin_access'], {'state':'rate_limited', 'retry_at_unix':deadline})

    def test_old_attempt_is_explicitly_stale(self):
        self.make_db()
        later = datetime(2026, 11, 27, 2, tzinfo=timezone.utc)
        result = maintain.author_status(self.root, local_details=True, now=later)
        self.assertEqual(result['targets'][0]['freshness'], 'stale')
        self.assertEqual(result['summary']['douyin']['freshness'], {'stale':2})
        self.assertIn('上次记录', result['note'])

    def test_future_attempt_has_unknown_freshness(self):
        self.make_db()
        earlier = datetime(2026, 11, 27, 0, 59, tzinfo=timezone.utc)
        result = maintain.author_status(self.root, local_details=True, now=earlier)
        self.assertEqual(result['targets'][0]['freshness'], 'unknown')
        self.assertEqual(result['summary']['douyin']['freshness'], {'unknown':2})

    def test_removed_target_is_not_reported(self):
        self.make_db(); self.write_config([self.items[0]])
        result = maintain.author_status(self.root, local_details=True, now=self.now)
        self.assertEqual([item['account_id'] for item in result['targets']], ['synthetic_a'])
        self.assertEqual(result['summary'], {'douyin':{'last_results':{'ok':1},'freshness':{'recent':1}}})

    def test_invalid_timestamp_and_untrusted_reason_are_not_echoed(self):
        self.make_db()
        db=sqlite3.connect(self.state/'monitor.sqlite3')
        db.execute("UPDATE monitor_target_health SET last_attempt='unsafe-private-text' WHERE target_id='synthetic_a'")
        db.execute("UPDATE monitor_scan_progress SET reason='unsafe-private-text' WHERE target_id='synthetic_a'")
        db.commit(); db.close()
        result = maintain.author_status(self.root, local_details=True, now=self.now)
        self.assertEqual(result['targets'][0]['last_result'], 'unknown')
        self.assertIsNone(result['targets'][0]['history_last_reason'])
        self.assertNotIn('unsafe-private-text', json.dumps(result))

    def test_config_changes_during_snapshot_are_rejected(self):
        import targets
        with patch.object(targets, 'load_targets', side_effect=[self.items, self.items[:1]]):
            with self.assertRaisesRegex(ValueError, '变化'):
                maintain.author_status(self.root, now=self.now)

    def test_installed_cli_exposes_details_only_when_requested(self):
        self.make_db()
        source = Path(maintain.__file__).parent
        for name in ('maintain.py','targets.py','platform_support.py','secure_cookie_storage.py','setup_support.py','douyin_access.py'):
            shutil.copy2(source/name, self.root/name)
        for extra, expected in (([], False), (['--local-details'], True)):
            proc = subprocess.run([sys.executable, '-B', str(self.root/'maintain.py'),
                                   'author-status', *extra], capture_output=True, text=True,
                                  encoding='utf-8', timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            obj=json.loads(proc.stdout)
            self.assertEqual('targets' in obj, expected)
            self.assertEqual('synthetic_a' in proc.stdout, expected)
            self.assertNotIn('sensitive-exception-text', proc.stdout)


if __name__ == '__main__':
    unittest.main()
