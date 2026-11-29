"""Offline checks of the optional Windows smoke test; no tasks are registered."""
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('_smoke_test', ROOT / 'tools' / 'windows_smoke.py')
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)
installer = smoke._installer()


class WindowsSmokeTests(unittest.TestCase):
    def test_diagnostics_never_forward_raw_or_unrecognized_child_output(self):
        data = (b'private-value\nMULTI_AUTHOR_SMOKE_DIAGNOSTIC invented_stage PermissionError\n'
                b'MULTI_AUTHOR_SMOKE_DIAGNOSTIC windows_xml_collector PermissionError\n'
                b'MULTI_AUTHOR_SMOKE_DIAGNOSTIC windows_activation RuntimeError\n')
        self.assertEqual(smoke._safe_install_diagnostic(data, installer),
                         ('windows_xml_collector', 'PermissionError'))
        self.assertIsNone(smoke._safe_install_diagnostic(b'MULTI_AUTHOR_SMOKE_DIAGNOSTIC windows_xml_collector private-value\n', installer))
        self.assertIsNone(smoke._safe_install_diagnostic(b'private-value', installer))

    def test_opt_in_installer_diagnostic_does_not_print_exception_details(self):
        errors = io.StringIO()
        with patch.dict(os.environ, {'MULTI_AUTHOR_SMOKE_SAFE_DIAGNOSTIC':'1'}), redirect_stderr(errors):
            with self.assertRaises(PermissionError):
                with installer._safe_diagnostic('activation_recovery_save'):
                    raise PermissionError('sensitive-path-and-token')
        self.assertEqual(errors.getvalue().strip(),
                         'MULTI_AUTHOR_SMOKE_DIAGNOSTIC activation_recovery_save PermissionError')
        self.assertNotIn('sensitive-path-and-token', errors.getvalue())

    def test_diagnostic_write_failure_preserves_original_exception(self):
        for error in (OSError('closed stream'), ValueError('closed stream')):
            with self.subTest(error=type(error).__name__), \
                 patch.dict(os.environ, {'MULTI_AUTHOR_SMOKE_SAFE_DIAGNOSTIC':'1'}), \
                 patch.object(installer.sys.stderr, 'write', side_effect=error):
                with self.assertRaisesRegex(PermissionError, '^original failure$'):
                    with installer._safe_diagnostic('activation_recovery_save'):
                        raise PermissionError('original failure')

    def test_isolated_environment_does_not_inherit_session_or_credentials(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(smoke, '_system_directory', return_value=Path('/system32')), patch.dict(os.environ, {
                'PATH': 'synthetic-path', 'LOCAL_MONITOR_DOUYIN_COOKIE_FILE': 'synthetic-secret',
                'PIP_INDEX_URL': 'synthetic-secret', 'NODE_OPTIONS': 'synthetic-secret',
                'HOME': 'synthetic-other-home'}, clear=True):
            root = Path(tmp)
            env = smoke._clean_env(root)
            self.assertTrue(env['PATH'].startswith(str(Path('/system32'))))
            self.assertTrue(env['PATH'].endswith('synthetic-path'))
            self.assertEqual(env['HOME'], str(root / 'home'))
            self.assertNotIn('LOCAL_MONITOR_DOUYIN_COOKIE_FILE', env)
            self.assertNotIn('PIP_INDEX_URL', env)
            self.assertNotIn('NODE_OPTIONS', env)
            self.assertNotEqual(env['NPM_CONFIG_USERCONFIG'], env['NPM_CONFIG_GLOBALCONFIG'])
            self.assertEqual(Path(env['NPM_CONFIG_USERCONFIG']).read_text(), '')
            self.assertEqual(Path(env['NPM_CONFIG_GLOBALCONFIG']).read_text(), '')

    def test_exact_task_query_only_accepts_explicit_file_not_found(self):
        for code, expected in ((0,True),(3,False)):
            with patch.object(smoke, '_run', return_value=SimpleNamespace(returncode=code)):
                self.assertEqual(smoke._task_exists('synthetic', {}),expected)
        for code in (1,2,4,5):
            with patch.object(smoke, '_run', return_value=SimpleNamespace(returncode=code)), self.assertRaises(RuntimeError):
                smoke._task_exists('synthetic', {})

    def test_system_tools_use_absolute_path_and_private_working_directory(self):
        env={'MULTI_AUTHOR_TEST_SYSTEM32':'/trusted/system32','TEMP':'/private/tmp'}
        with patch.object(smoke.subprocess,'run',return_value=SimpleNamespace(returncode=0)) as run:
            smoke._run(['schtasks.exe','/Query'],env=env)
        args, kwargs=run.call_args
        self.assertEqual(args[0][0], str(Path('/trusted/system32') / 'schtasks.exe'))
        self.assertEqual(kwargs['cwd'],'/private/tmp')
        self.assertIs(kwargs['stdin'],smoke.subprocess.DEVNULL)

    def test_current_sid_requires_valid_csv(self):
        valid='"synthetic user","S-1-5-21-123"\r\n'.encode('utf-16')
        with patch.object(smoke,'_run',return_value=SimpleNamespace(returncode=0,stdout=valid)):
            self.assertEqual(smoke._current_sid({}),'S-1-5-21-123')
        with patch.object(smoke,'_run',return_value=SimpleNamespace(returncode=1,stdout=valid)), self.assertRaises(RuntimeError):
            smoke._current_sid({})

    def test_task_output_supports_unmarked_utf16_and_oem(self):
        text = '"\\existing-é","N/A","Ready"\r\n'
        self.assertEqual(smoke._decode_task_output(text.encode('utf-16le')), text)
        self.assertEqual(smoke._decode_task_output(text.encode('cp437'), fallback=('cp437',)), text)
        with self.assertRaises(UnicodeError):
            smoke._decode_task_output(b'a\0b')

    def test_task_ownership_checks_sid_and_exact_single_action(self):
        sid = 'S-1-5-21-123'; root = r'C:\Users\Example User\测试目录\runtime'
        expected = installer.windows_xml(root, sid, role='collector', archive=r'C:\tmp\archive', port=23456)
        text = expected.decode('utf-16')
        self.assertTrue(smoke._owned(expected, expected, sid))
        # Task Scheduler COM returns a Unicode XML string whose declaration
        # may still say UTF-16, even though our transport uses UTF-8 bytes.
        self.assertTrue(smoke._owned(text.encode('utf-8'), expected, sid))
        ascii_expected = installer.windows_xml(r'C:\tmp\runtime', sid, role='collector', archive=r'C:\tmp\archive', port=23456)
        self.assertTrue(smoke._owned(ascii_expected.decode('utf-16').encode('ascii'), ascii_expected, sid))
        self.assertTrue(smoke._owned(text.replace("encoding='utf-16'", "encoding='utf-8'").encode('utf-8'), expected, sid))
        self.assertFalse(smoke._owned(expected, expected, 'S-1-5-21-999'))
        self.assertFalse(smoke._owned(text.replace('run_collector.py', 'unrelated.py').encode('utf-16'), expected, sid))
        self.assertFalse(smoke._owned(text.replace('</Actions>', '<Exec><Command>evil</Command></Exec></Actions>').encode('utf-16'), expected, sid))
        self.assertFalse(smoke._owned(text.replace('Context="CurrentUser"', 'Context="OtherUser"').encode('utf-8'), expected, sid))
        self.assertFalse(smoke._owned(text.replace('LeastPrivilege', 'HighestAvailable').encode('utf-8'), expected, sid))
        without_level = text.replace('<RunLevel>LeastPrivilege</RunLevel>', '')
        self.assertNotEqual(without_level, text)
        self.assertTrue(smoke._owned(without_level.encode('utf-8'), expected, sid))
        self.assertFalse(smoke._owned(text.replace('<RunLevel>LeastPrivilege</RunLevel>', '<RunLevel/>').encode('utf-8'), expected, sid))
        self.assertFalse(smoke._owned(text.replace('<RunLevel>LeastPrivilege</RunLevel>', '<RunLevel>LeastPrivilege</RunLevel><RunLevel>LeastPrivilege</RunLevel>').encode('utf-8'), expected, sid))
        self.assertFalse(smoke._owned(text.replace('InteractiveToken', 'Password').encode('utf-8'), expected, sid))
        self.assertFalse(smoke._owned(text.replace('</Principals>', '<Principal id="Other" /></Principals>').encode('utf-8'), expected, sid))
        self.assertFalse(smoke._owned(b'\xffbad-encoding', expected, sid))

    def test_task_xml_uses_scheduler_com_utf8_transport_and_rejects_bad_output(self):
        label = 'synthetic.task'
        xml = '<?xml version="1.0" encoding="UTF-16"?><Task>中文</Task>'.encode('utf-8')
        with patch.object(smoke, '_run', return_value=SimpleNamespace(returncode=0, stdout=xml)) as run:
            self.assertEqual(smoke._task_xml(label, {}), xml)
        args = run.call_args.args[0]
        self.assertEqual(args[0], 'powershell.exe')
        self.assertIn('Schedule.Service', args[-1])
        self.assertIn('UTF8Encoding', args[-1])
        self.assertEqual(run.call_args.kwargs['env']['MULTI_AUTHOR_TEST_TASK'], label)
        for result in (SimpleNamespace(returncode=1, stdout=b'anything'),
                       SimpleNamespace(returncode=0, stdout=b''),
                       SimpleNamespace(returncode=0, stdout=b'\xffbad-encoding'),
                       SimpleNamespace(returncode=0, stdout=b'a' * 256001)):
            with self.subTest(returncode=result.returncode, size=len(result.stdout)), \
                 patch.object(smoke, '_run', return_value=result), self.assertRaises(RuntimeError):
                smoke._task_xml(label, {})

    def test_cleanup_refuses_unowned_or_unqueryable_task(self):
        sid = 'S-1-5-21-123'; root = r'C:\tmp\runtime'
        xml = installer.windows_xml(root, sid, role='collector', archive=r'C:\tmp\archive', port=23456)
        labels = {'collector': 'ours', 'dashboard': 'ours.dashboard'}
        altered = xml.decode('utf-16').replace('run_collector.py', 'unrelated.py').encode('utf-16')
        with patch.object(smoke, '_task_exists', return_value=True), \
             patch.object(smoke, '_task_xml', return_value=altered), \
             patch.object(smoke, '_run') as run:
            self.assertFalse(smoke._remove_tasks(labels, {'collector': xml, 'dashboard': xml}, sid, {}))
            run.assert_not_called()
        with patch.object(smoke, '_task_exists', side_effect=RuntimeError), patch.object(smoke, '_run') as run:
            self.assertFalse(smoke._remove_tasks(labels, {'collector': xml, 'dashboard': xml}, sid, {}))
            run.assert_not_called()

    def test_synthetic_first_run_requires_the_exact_no_session_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); state = root / 'state'; state.mkdir()
            db = sqlite3.connect(state / 'monitor.sqlite3')
            db.execute('CREATE TABLE monitor_target_health(source TEXT,target_id TEXT,state TEXT,error_kind TEXT,last_success TEXT)')
            db.execute('INSERT INTO monitor_target_health VALUES(?,?,?,?,?)',
                       ('douyin', smoke.AUTHOR, 'error', 'DouyinFetchError', None))
            db.commit(); db.close()
            self.assertTrue(smoke._synthetic_health(root))
            (state / 'douyin_cookie.txt').write_text('synthetic')
            self.assertFalse(smoke._synthetic_health(root))

    def test_missing_synthetic_cookie_stops_before_any_network_setup(self):
        source = str(ROOT / 'implementation' / 'monitor')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'LOCAL_MONITOR_DOUYIN_COOKIE_FILE': str(Path(tmp) / 'absent-cookie.txt')}, clear=False), \
             patch.object(sys, 'path', [source, *sys.path]):
            import douyin_fetch
            with patch.object(douyin_fetch, '_params', side_effect=AssertionError('network parameters requested')) as params, \
                 patch('socket.socket', side_effect=AssertionError('network attempted')) as network, \
                 self.assertRaisesRegex(douyin_fetch.DouyinFetchError, 'cookie file is missing or unreadable'):
                douyin_fetch.fetch_page(target={'platform':'douyin','account_id':smoke.AUTHOR})
            params.assert_not_called(); network.assert_not_called()

    def test_pending_is_not_a_successful_first_run(self):
        data = {'mode':'activated', 'target_count':1, 'channel':'none', 'dashboard_verified':True,
                'collector_verified':False, 'wechat_verified':False, 'douyin_login':'not_verified',
                'collection_health':{'state':'needs_attention','targets':{'error':1,'pending':0,'ok':0,
                 'partial':0,'unverified':0,'empty_unverified':0,'unrecognized':0}}}
        self.assertTrue(smoke._result_ok(data))
        data['collection_health']['targets']['pending'] = 1
        self.assertFalse(smoke._result_ok(data))

    def test_refuses_symlinked_cleanup_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); regular=root/'file'; regular.write_text('synthetic')
            self.assertTrue(smoke._no_links(root))
            try: (root/'link').symlink_to(regular)
            except OSError: self.skipTest('Symlink privilege unavailable.')
            self.assertFalse(smoke._no_links(root))

    def test_does_not_run_on_non_windows(self):
        with patch.object(smoke.sys, 'platform', 'darwin'), patch.object(smoke.tempfile, 'mkdtemp') as make:
            self.assertEqual(smoke.main(['--accept-non-commercial']), 2)
            make.assert_not_called()

    def test_success_path_uses_synthetic_only_and_owned_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve() / 'test-root'; root.mkdir()
            data={'mode':'activated','target_count':1,'channel':'none','dashboard_verified':True,
                  'collector_verified':False,'wechat_verified':False,'douyin_login':'not_verified',
                  'dashboard_url':'http://127.0.0.1:23456/',
                  'collection_health':{'state':'needs_attention','targets':{'error':1,'pending':0,'ok':0,
                   'partial':0,'unverified':0,'empty_unverified':0,'unrecognized':0}}}
            fake=SimpleNamespace(current_windows_sid=lambda:'S-1-5-21-123',
                job_label=lambda target,role:'synthetic.'+role,
                windows_xml=lambda *a,**kw:b'synthetic-xml',
                _private_recovery_directories=lambda *a:None,
                _load_runtime_support=lambda *a:SimpleNamespace(is_private_file=lambda p:True),SOURCE=ROOT)
            calls=[]
            def fake_run(cmd, *, env, timeout):
                calls.append((cmd,env,timeout))
                runtime=root/'runtime'; runtime.mkdir(); (runtime/'state').mkdir()
                (runtime/'collector-settings.json').write_text(json.dumps({'channel':'none',
                    'archive_dir':str(root/'archive'),'dashboard_port':23456}),encoding='utf8')
                return SimpleNamespace(returncode=0,stdout=json.dumps(data).encode(),stderr=b'')
            with patch.object(smoke.sys,'platform','win32'), patch.object(smoke.tempfile,'mkdtemp',return_value=str(root)), \
                 patch.object(smoke,'_private_root'), patch.object(smoke,'_installer',return_value=fake), \
                 patch.object(smoke,'_system_directory',return_value=Path('/system32')), patch.object(smoke,'_current_sid',return_value='S-1-5-21-123'), \
                 patch.object(smoke,'_task_exists',return_value=False), patch.object(smoke,'_run',side_effect=fake_run), \
                 patch.object(smoke,'_dashboard',return_value=True), patch.object(smoke,'_synthetic_health',return_value=True), \
                 patch.object(smoke,'_remove_tasks',return_value=True) as clean_tasks, \
                 patch.object(smoke,'_processes_stopped',return_value=True), patch.object(smoke,'_no_links',return_value=True), \
                 patch.object(smoke.shutil,'rmtree') as remove_files, redirect_stdout(io.StringIO()) as output, \
                 redirect_stderr(io.StringIO()) as errors:
                result=smoke.main(['--accept-non-commercial'])
                self.assertEqual(result,0,errors.getvalue())
            self.assertEqual(len(calls),1)
            cmd,env,_=calls[0]
            self.assertIn('douyin='+smoke.AUTHOR,cmd)
            self.assertIn('--skip-douyin-login',cmd)
            self.assertNotIn('--xtuis',cmd)
            self.assertNotIn('LOCAL_MONITOR_DOUYIN_COOKIE_FILE',env)
            clean_tasks.assert_called_once(); remove_files.assert_called_once_with(root)
            self.assertNotIn(str(root),output.getvalue())

    def test_failed_install_keeps_temporary_files_after_task_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp).resolve()/'test-root'; root.mkdir()
            fake=SimpleNamespace(current_windows_sid=lambda:'S-1-5-21-123',
                job_label=lambda target,role:'synthetic.'+role,
                windows_xml=lambda *a,**kw:b'synthetic-xml',
                _private_recovery_directories=lambda *a:None,
                _load_runtime_support=lambda *a:SimpleNamespace(is_private_file=lambda p:True),SOURCE=ROOT)
            def fake_run(cmd, *, env, timeout):
                runtime=root/'runtime';runtime.mkdir();(runtime/'state').mkdir()
                (runtime/'collector-settings.json').write_text(json.dumps({'channel':'none',
                    'archive_dir':str(root/'archive'),'dashboard_port':23456}),encoding='utf8')
                return SimpleNamespace(returncode=1,stdout=b'',stderr=b'synthetic diagnostic')
            with patch.object(smoke.sys,'platform','win32'), patch.object(smoke.tempfile,'mkdtemp',return_value=str(root)), \
                 patch.object(smoke,'_private_root'), patch.object(smoke,'_installer',return_value=fake), \
                 patch.object(smoke,'_system_directory',return_value=Path('/system32')), patch.object(smoke,'_current_sid',return_value='S-1-5-21-123'), \
                 patch.object(smoke,'_task_exists',return_value=False), patch.object(smoke,'_run',side_effect=fake_run), \
                 patch.object(smoke,'_remove_tasks',return_value=True) as clean_tasks, \
                 patch.object(smoke,'_processes_stopped',return_value=True), patch.object(smoke,'_no_links',return_value=True), \
                 patch.object(smoke.shutil,'rmtree') as remove_files, redirect_stdout(io.StringIO()), \
                 redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(smoke.main(['--accept-non-commercial']),1)
            clean_tasks.assert_called_once();remove_files.assert_not_called()
            self.assertIn(root.name,errors.getvalue())
            self.assertNotIn(str(root),errors.getvalue())

    def test_installer_timeout_is_reported_without_command_or_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / 'test-root'; root.mkdir()
            fake = SimpleNamespace(job_label=lambda target, role: 'synthetic.' + role,
                _private_recovery_directories=lambda *a: None,
                _load_runtime_support=lambda *a: SimpleNamespace(is_private_file=lambda p: False), SOURCE=ROOT)
            error = subprocess.TimeoutExpired('sensitive-command', 1500, output=b'sensitive-output')
            with patch.object(smoke.sys, 'platform', 'win32'), patch.object(smoke.tempfile, 'mkdtemp', return_value=str(root)), \
                 patch.object(smoke, '_private_root'), patch.object(smoke, '_installer', return_value=fake), \
                 patch.object(smoke, '_system_directory', return_value=Path('/system32')), \
                 patch.object(smoke, '_current_sid', return_value='S-1-5-21-123'), \
                 patch.object(smoke, '_task_exists', return_value=False), \
                 patch.object(smoke, '_run', side_effect=error), \
                 patch.object(smoke.shutil, 'rmtree') as remove_files, redirect_stdout(io.StringIO()), \
                 redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(smoke.main(['--accept-non-commercial']), 1)
            self.assertIn('安装诊断：安装器超时。', errors.getvalue())
            self.assertNotIn('sensitive-command', errors.getvalue())
            self.assertNotIn('sensitive-output', errors.getvalue())
            self.assertNotIn(str(root), errors.getvalue())
            remove_files.assert_not_called()


if __name__ == '__main__':
    unittest.main()
