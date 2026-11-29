"""Maintenance uses only the selected installation; no browser or network."""
import io
import json
import os
from pathlib import Path
import subprocess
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
             patch.object(maintain.subprocess, 'run', return_value=fake) as run, \
             patch('platform_support.is_private_file', return_value=True), \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            maintain.login_douyin(self.root)
        args, kwargs = run.call_args
        self.assertEqual(args[0], [str(self.node), str(self.root / 'setup_douyin_login.cjs')])
        self.assertEqual(kwargs['env']['LOCAL_CONTENT_MONITOR_STATE_DIR'], str(self.root / 'state'))
        self.assertEqual(kwargs['env']['LOCAL_MONITOR_DOUYIN_COOKIE_FILE'], str(self.old))
        self.assertNotIn('LOCAL_MONITOR_CHROME_PATH', kwargs['env'])
        self.assertNotIn('synthetic-hidden', out.getvalue() + err.getvalue())

    def test_failed_login_preserves_previous_cookie_and_redacts_details(self):
        diagnostic = 'YEREN_LOGIN_STATUS '+json.dumps({'stage':'navigation','kind':'TimeoutError',
                                                      'detail':'synthetic-secret'})
        fake = subprocess.CompletedProcess([], 1, stdout='synthetic-secret', stderr=diagnostic)
        with patch.object(maintain.subprocess, 'run', return_value=fake), redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError) as error:
                maintain.login_douyin(self.root)
        self.assertIn('stage=navigation', str(error.exception))
        self.assertNotIn('synthetic-secret', str(error.exception))
        self.assertEqual(self.old.read_text(encoding='utf-8'), 'sessionid=synthetic-old')

    def test_focus_warning_is_forwarded_without_browser_output(self):
        notice='未能自动置前，请切换到独立浏览器窗口完成登录。'
        fake = subprocess.CompletedProcess([], 0, stdout='synthetic-hidden\n'+notice+'\n', stderr='synthetic-hidden')
        with patch.object(maintain.subprocess, 'run', return_value=fake), \
             patch('platform_support.is_private_file', return_value=True), \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            maintain.login_douyin(self.root)
        self.assertIn(notice,err.getvalue())
        self.assertNotIn('synthetic-hidden',out.getvalue()+err.getvalue())

    def test_missing_node_fails_before_browser_or_session_changes(self):
        self.node.unlink()
        with patch.object(maintain.subprocess, 'run') as run:
            with self.assertRaises(ValueError):
                maintain.login_douyin(self.root)
        run.assert_not_called()
        self.assertEqual(self.old.read_text(encoding='utf-8'), 'sessionid=synthetic-old')

    def test_cleanup_failure_does_not_claim_old_session_was_preserved(self):
        fake = subprocess.CompletedProcess([], 2, stdout='', stderr='synthetic-secret')
        with patch.object(maintain.subprocess, 'run', return_value=fake), redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError) as error:
                maintain.login_douyin(self.root)
        self.assertIn('会话已更新', str(error.exception))
        self.assertIn('清理失败', str(error.exception))
        self.assertNotIn('synthetic-secret', str(error.exception))

    def test_lost_commit_response_reports_uncertainty(self):
        def lost_response(*args, **kwargs):
            self.old.write_text('sessionid=synthetic-new', encoding='utf-8')
            return subprocess.CompletedProcess([], 1, stdout='', stderr='')
        with patch.object(maintain.subprocess, 'run', side_effect=lost_response), redirect_stderr(io.StringIO()):
            with self.assertRaises(RuntimeError) as error:
                maintain.login_douyin(self.root)
        self.assertIn('无法确定会话是否已更新', str(error.exception))
        self.assertNotIn('原有会话已保留', str(error.exception))
        self.assertEqual(self.old.read_text(encoding='utf-8'), 'sessionid=synthetic-new')


if __name__ == '__main__':
    unittest.main()
