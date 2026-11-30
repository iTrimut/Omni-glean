"""Maintenance uses only the selected installation; no browser or network."""
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import maintain


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / 'state').mkdir(mode=0o700)
        (self.root / 'setup_douyin_login.cjs').write_text('// synthetic', encoding='utf-8')
        self.node = self.root / ('node.exe' if os.name == 'nt' else 'node')
        self.node.touch()
        self.old = self.root / 'state' / 'douyin_cookie.txt'
        self.old.write_text('sessionid=synthetic-old', encoding='utf-8')
        (self.root / 'collector-settings.json').write_text(json.dumps({'node_path':str(self.node)}), encoding='utf-8')

    def test_success_uses_only_installed_state_and_no_inherited_browser(self):
        fake = subprocess.CompletedProcess([], 0, stdout='synthetic-hidden', stderr='synthetic-hidden')
        with patch.dict(os.environ, {'LOCAL_MONITOR_CHROME_PATH':'unrelated-browser',
                                    'LOCAL_CONTENT_MONITOR_STATE_DIR':'unrelated-state'}), \
             patch('platform_support.run_douyin_login', return_value=fake) as run, \
             patch('platform_support.is_private_file', return_value=True), \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            maintain.login_douyin(self.root)
        node, script, env = run.call_args.args
        self.assertEqual((node, script), (str(self.node), self.root / 'setup_douyin_login.cjs'))
        self.assertEqual(env['LOCAL_CONTENT_MONITOR_STATE_DIR'], str(self.root / 'state'))
        self.assertEqual(env['LOCAL_MONITOR_DOUYIN_COOKIE_FILE'], str(self.old))
        self.assertNotIn('LOCAL_MONITOR_CHROME_PATH', env)
        self.assertNotIn('synthetic-hidden', out.getvalue() + err.getvalue())

    def test_failed_login_preserves_previous_cookie_and_redacts_details(self):
        diagnostic = 'YEREN_LOGIN_STATUS '+json.dumps({'stage':'navigation','kind':'TimeoutError',
                                                      'detail':'synthetic-secret'})
        fake = subprocess.CompletedProcess([], 1, stdout='synthetic-secret', stderr=diagnostic)
        with patch('platform_support.run_douyin_login', return_value=fake), redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError) as error:
                maintain.login_douyin(self.root)
        self.assertIn('stage=navigation', str(error.exception))
        self.assertIn('抖音采集保持暂停', str(error.exception))
        self.assertNotIn('synthetic-secret', str(error.exception))
        self.assertEqual(self.old.read_text(encoding='utf-8'), 'sessionid=synthetic-old')

    def test_noninteractive_failure_reports_collection_state_as_unchanged(self):
        diagnostic = 'YEREN_LOGIN_STATUS {"stage":"interactive_input","kind":"Error"}'
        fake = subprocess.CompletedProcess([], 1, stdout='', stderr=diagnostic)
        with patch('platform_support.run_douyin_login', return_value=fake), redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, '原有会话和采集状态均已保留'):
                maintain.login_douyin(self.root)

    def test_focus_warning_is_forwarded_without_browser_output(self):
        notice='未能自动置前，请切换到独立浏览器窗口完成登录。'
        from platform_support import run_douyin_login
        script = self.root / 'synthetic.py'
        script.write_text(f"print('synthetic-hidden')\nprint({notice!r})\n", encoding='utf-8')
        with redirect_stderr(io.StringIO()) as err:
            result = run_douyin_login(sys.executable, script, {**os.environ, 'PYTHONIOENCODING':'utf-8'})
        self.assertEqual(result.returncode, 0)
        self.assertIn(notice, err.getvalue())
        self.assertNotIn('synthetic-hidden', err.getvalue())

    def test_missing_node_fails_before_browser_or_session_changes(self):
        self.node.unlink()
        with patch('platform_support.run_douyin_login') as run:
            with self.assertRaises(ValueError):
                maintain.login_douyin(self.root)
        run.assert_not_called()
        self.assertEqual(self.old.read_text(encoding='utf-8'), 'sessionid=synthetic-old')

    def test_cleanup_failure_does_not_claim_old_session_was_preserved(self):
        fake = subprocess.CompletedProcess([], 2, stdout='', stderr='synthetic-secret')
        with patch('platform_support.run_douyin_login', return_value=fake), redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError) as error:
                maintain.login_douyin(self.root)
        self.assertIn('会话已更新', str(error.exception))
        self.assertIn('清理失败', str(error.exception))
        self.assertNotIn('synthetic-secret', str(error.exception))

    def test_lost_commit_response_reports_uncertainty(self):
        def lost_response(*args, **kwargs):
            self.old.write_text('sessionid=synthetic-new', encoding='utf-8')
            return subprocess.CompletedProcess([], 1, stdout='', stderr='')
        with patch('platform_support.run_douyin_login', side_effect=lost_response), redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError) as error:
                maintain.login_douyin(self.root)
        self.assertIn('无法确定会话是否已更新', str(error.exception))
        self.assertNotIn('原有会话已保留', str(error.exception))
        self.assertEqual(self.old.read_text(encoding='utf-8'), 'sessionid=synthetic-new')


if __name__ == '__main__':
    unittest.main()
