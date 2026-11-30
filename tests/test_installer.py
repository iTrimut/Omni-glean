"""Offline installer tests; no real scheduler, credentials, or platform APIs."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sqlite3
import socket
from datetime import datetime, timezone, timedelta
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    import private_acl
except ModuleNotFoundError:  # direct invocation from the repository root
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import private_acl
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('_multi_author_installer', ROOT / 'tools' / 'install.py')
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        for name in install.PYTHON_FILES + install.OTHER_FILES:
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('# synthetic file\n', encoding='utf-8')
        # Use the actual validator with synthetic targets and a temporary HOME.
        for module in ('targets.py','platform_support.py','setup_support.py','secure_cookie_storage.py'):
            original = ROOT / 'implementation' / 'monitor' / module
            (self.source / module).write_text(original.read_text(encoding='utf-8'), encoding='utf-8')
        (self.source / 'dtk').mkdir()
        (self.source / 'dtk' / '__init__.py').write_text('# synthetic\n', encoding='utf-8')
        (self.source / 'dtk' / 'LICENSE').write_text('synthetic\n', encoding='utf-8')
        (self.source / 'vendor').mkdir()
        (self.source / 'vendor' / 'secret-not-to-copy.txt').write_text('not included', encoding='utf-8')
        self.targets = self.root / 'targets-input.json'
        self.targets.write_text(json.dumps([{'platform':'douyin','account_id':'synthetic-id'}]), encoding='utf-8')
        self.target = self.root / 'new-runtime'
        self.archive = self.root / 'archive'
        self.source_patch = patch.object(install, 'SOURCE', self.source)
        self.source_patch.start()
        self.addCleanup(self.source_patch.stop)

    def fake_venv(self, target):
        path = Path(target) / '.venv' / 'bin' / 'python'
        path.parent.mkdir(parents=True)
        path.write_text('synthetic interpreter', encoding='utf-8')

    def args(self, *extra):
        accept = ['--accept-non-commercial'] if ('--prepare' in extra or '--activate' in extra) else []
        timeout = ['--verify-seconds','0'] if '--activate' in extra else []
        return ['--target-dir',str(self.target),'--archive-dir',str(self.archive),
                '--targets-file',str(self.targets),'--platform','macos',*accept,*timeout,*extra]

    def run_main(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = install.main(args)
        return result, stdout.getvalue(), stderr.getvalue()

    def test_default_is_read_only_plan_and_hides_ids(self):
        with patch.object(install, 'platform_name', return_value='macos'), \
             patch.object(install.subprocess, 'run', side_effect=AssertionError('unexpected execution')):
            result, output, _ = self.run_main(self.args())
        self.assertEqual(result, 0)
        self.assertFalse(self.target.exists())
        self.assertEqual(json.loads(output)['mode'], 'plan')
        self.assertNotIn('synthetic-id', output)

    def test_repeated_author_arguments_use_real_validator(self):
        args=['--target-dir',str(self.target),'--archive-dir',str(self.archive),
              '--platform','macos','--author','douyin=synthetic_id',
              '--author','tonghuashun=synthetic_user']
        with patch.object(install, 'platform_name', return_value='macos'), \
             patch.object(install.subprocess, 'run', side_effect=AssertionError('unexpected execution')):
            result, output, _ = self.run_main(args)
        self.assertEqual(result,0)
        self.assertEqual(json.loads(output)['target_count'],2)
        self.assertNotIn('synthetic_id',output)
        self.assertFalse(self.target.exists())

    def test_author_profile_url_is_normalized_before_saving(self):
        args=['--target-dir',str(self.target),'--archive-dir',str(self.archive),
              '--platform','macos','--author','douyin=https://www.douyin.com/user/synthetic_id','--accept-non-commercial','--prepare']
        with patch.object(install, 'platform_name', return_value='macos'), patch.object(install, 'create_venv', side_effect=self.fake_venv):
            result, _, _ = self.run_main(args)
        self.assertEqual(result,0)
        self.assertEqual(json.loads((self.target/'targets.json').read_text()),
                         [{'platform':'douyin','account_id':'synthetic_id'}])

    def test_author_rejects_invalid_platform_or_shape(self):
        for value in ('invalid', 'unknown=synthetic-id', 'douyin=https://evil.example/user/a'):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):install.normalize_authors([value])

    def test_prepare_is_isolated_and_never_enables_forwarding(self):
        with patch.object(install, 'platform_name', return_value='macos'), \
             patch.object(install, 'create_venv', side_effect=self.fake_venv) as venv, \
             patch.object(install, 'install_dependencies', side_effect=AssertionError('unexpected dependency install')), \
             patch.object(install, '_run', side_effect=AssertionError('unexpected scheduler')):
            result, output, _ = self.run_main(self.args('--prepare'))
        self.assertEqual(result, 0)
        venv.assert_called_once_with(self.target)
        self.assertEqual(json.loads(output)['channel'], 'none')
        self.assertEqual((self.target/'LICENSE').read_bytes(), (ROOT/'LICENSE').read_bytes())
        self.assertFalse((self.target / 'vendor').exists())
        self.assertTrue((self.target / 'dtk' / '__init__.py').is_file())
        runner = (self.target / 'run_collector.py').read_text(encoding='utf-8')
        self.assertIn('multi_monitor.py', runner)
        self.assertIn('LOCAL_MONITOR_TARGETS_FILE', runner)
        self.assertIn("'--installed-settings'", runner)
        self.assertNotIn('--grok-webhook', runner)
        self.assertEqual(json.loads((self.target / 'collector-settings.json').read_text())['channel'],'none')
        doc=plistlib.loads((self.target / 'task.plist').read_bytes())
        self.assertEqual(doc['StartInterval'], 300)
        self.assertFalse(doc['RunAtLoad'])
        self.assertTrue(doc['Label'].startswith('local.multi-author-monitor.'))
        self.assertEqual(json.loads((self.target / 'targets.json').read_text()),
                         [{'platform':'douyin','account_id':'synthetic-id'}])

    def test_license_must_be_explicitly_accepted_before_writing(self):
        args=[x for x in self.args('--prepare') if x != '--accept-non-commercial']
        with patch.object(install,'platform_name',return_value='macos'):
            result, _, err = self.run_main(args)
        self.assertEqual(result,1)
        self.assertIn('--accept-non-commercial',err)
        self.assertFalse(self.target.exists())

    def test_new_private_directories_are_hardened_before_any_content(self):
        calls=[]
        def mock_windows_acl(path):
            self.assertTrue(path.is_dir())
            self.assertFalse(any(path.iterdir()))
            calls.append(path)
        files=install.source_files()
        with patch.object(install,'protect_new_directory',side_effect=mock_windows_acl):
            install.prepare_files(self.target,self.archive,[{'platform':'douyin','account_id':'synthetic-id'}],files)
        self.assertEqual(calls,[self.target,self.target/'state'])
        self.assertTrue((self.target/'targets.json').is_file())
        for name in ('maintain.py', 'setup_douyin_login.cjs', 'secure_cookie_storage.py',
                     'platform_support.py', 'setup_support.py'):
            self.assertTrue((self.target/name).is_file(), name)

    def test_simulated_windows_runtime_acl_failure_writes_no_contents(self):
        files=install.source_files()
        with patch.object(install,'protect_new_directory',side_effect=PermissionError('ACL failure')):
            with self.assertRaises(PermissionError):
                install.prepare_files(self.target,self.archive,[{'platform':'douyin','account_id':'synthetic-id'}],files,channel='xtuis')
        self.assertTrue(self.target.is_dir())
        self.assertFalse(any(self.target.iterdir()))

    def test_simulated_windows_state_acl_failure_writes_no_credentials(self):
        calls=[]
        def mock_acl(path):
            calls.append(path)
            if path.name == 'state':raise PermissionError('state ACL failure')
        files=install.source_files()
        with patch.object(install,'protect_new_directory',side_effect=mock_acl):
            with self.assertRaises(PermissionError):
                install.prepare_files(self.target,self.archive,[{'platform':'douyin','account_id':'synthetic-id'}],files,channel='xtuis')
        self.assertEqual(calls,[self.target,self.target/'state'])
        self.assertEqual([p.name for p in self.target.iterdir()],['state'])
        self.assertFalse(any((self.target/'state').iterdir()))
        self.assertFalse((self.target/'runtime'/'xtuis.json').exists())

    @unittest.skipIf(os.name == 'nt', 'POSIX mode bits do not describe Windows ACLs.')
    def test_posix_new_directories_are_private(self):
        with patch.object(install, 'platform_name', return_value='macos'), patch.object(install, 'create_venv', side_effect=self.fake_venv):
            result, _, errors=self.run_main(self.args('--prepare'))
        self.assertEqual(result,0,errors)
        self.assertEqual(self.target.stat().st_mode & 0o777,0o700)
        self.assertEqual((self.target/'state').stat().st_mode & 0o777,0o700)

    def test_existing_target_never_modified(self):
        self.target.mkdir()
        sentinel=self.target/'keep.txt';sentinel.write_text('do not change')
        with patch.object(install, 'platform_name', return_value='macos'):
            result, _, _ = self.run_main(self.args('--prepare'))
        self.assertEqual(result, 1)
        self.assertEqual(sentinel.read_text(), 'do not change')
        self.assertEqual(list(self.target.iterdir()),[sentinel])

    def test_race_creating_target_never_removes_other_process_files(self):
        def race(*args, **kwargs):
            self.target.mkdir()
            (self.target/'other-process.txt').write_text('preserve')
            raise FileExistsError('synthetic collision')
        with patch.object(install, 'platform_name', return_value='macos'), \
             patch.object(install, 'prepare_files', side_effect=race):
            result, _, _ = self.run_main(self.args('--prepare'))
        self.assertEqual(result, 1)
        self.assertEqual((self.target/'other-process.txt').read_text(), 'preserve')

    def test_activate_installs_deps_and_calls_only_new_task(self):
        def fake_which(name):return '/synthetic/' + name
        with patch.object(install, 'platform_name', return_value='macos'), \
             patch.object(install, 'create_venv', side_effect=self.fake_venv) as venv, \
             patch.object(install, 'install_dependencies') as deps, \
             patch.object(install, 'activate_macos') as activate, \
             patch.object(install, '_trigger_recovered_collector'), \
             patch.object(install, 'login_douyin') as login, \
             patch.object(install.shutil, 'which', side_effect=fake_which):
            result, output, _ = self.run_main(self.args('--activate'))
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output)['mode'],'activated')
        self.assertTrue(json.loads(output)['dependencies_installed'])
        venv.assert_called_once()
        deps.assert_called_once()
        port=int(json.loads(output)['dashboard_url'].split(':')[2].split('/')[0])
        activate.assert_called_once_with(self.target,self.archive,port,start_collector=False)
        self.assertTrue(json.loads(output)['dashboard_verified'])
        login.assert_called_once()
        self.assertEqual(json.loads(output)['douyin_login'],'completed_locally')

    def test_missing_node_fails_before_target_created(self):
        with patch.object(install, 'platform_name', return_value='macos'), \
             patch.object(install.shutil, 'which', return_value=None):
            result, _, err = self.run_main(self.args('--activate'))
        self.assertEqual(result, 1)
        self.assertFalse(self.target.exists())
        self.assertIn('Node.js',err)

    def test_xtuis_requires_interactive_streams_even_if_missing_or_broken(self):
        class TTY:
            def isatty(self): return True
        class Broken:
            def isatty(self): raise OSError('unavailable')
        for stdin, stderr in ((None, TTY()), (TTY(), None), (None, None), (Broken(), TTY())):
            with self.subTest(stdin=type(stdin).__name__, stderr=type(stderr).__name__):
                with patch.object(install.sys, 'stdin', stdin), patch.object(install.sys, 'stderr', stderr), \
                     patch.object(install.getpass, 'getpass') as secret_input:
                    with self.assertRaisesRegex(ValueError, 'secure interactive terminal'):
                        install.acquire_xtuis_token(None)
                    secret_input.assert_not_called()

    def test_foreign_platform_cannot_apply(self):
        with patch.object(install, 'platform_name', return_value='windows'):
            result, _, _ = self.run_main(self.args('--prepare'))
        self.assertEqual(result, 1)
        self.assertFalse(self.target.exists())

    def test_xtuis_requires_activate_before_prompt_or_write(self):
        with patch.object(install, 'platform_name', return_value='macos'), \
             patch.object(install, 'acquire_xtuis_token') as acquire:
            result, _, err = self.run_main(self.args('--prepare','--xtuis'))
        self.assertEqual(result, 1)
        acquire.assert_not_called()
        self.assertFalse(self.target.exists())
        self.assertIn('requires --activate',err)

    def test_xtuis_rejects_non_tty_before_write(self):
        with patch.object(install, 'platform_name', return_value='macos'), \
             patch.object(install.sys.stdin,'isatty',return_value=False), \
             patch.object(install.getpass,'getpass') as getpass_mock:
            result, _, err = self.run_main(self.args('--activate','--xtuis'))
        self.assertEqual(result, 1)
        self.assertIn('interactive terminal',err)
        getpass_mock.assert_not_called()
        self.assertFalse(self.target.exists())

    @unittest.skipIf(os.name == 'nt', 'This test changes POSIX file mode bits.')
    def test_xtuis_private_input_file_permissions_and_formats(self):
        tokenfile=self.root/'token.json'
        tokenfile.write_text(json.dumps({'token':'synthetic-token'}),encoding='utf-8')
        tokenfile.chmod(0o600)
        self.assertEqual(install.acquire_xtuis_token(tokenfile),'synthetic-token')
        tokenfile.write_text('synthetic-token',encoding='utf-8')
        self.assertEqual(install.acquire_xtuis_token(tokenfile),'synthetic-token')
        tokenfile.chmod(0o644)
        with self.assertRaises(ValueError):install.acquire_xtuis_token(tokenfile)
        tokenfile.chmod(0o600)
        tokenfile.write_text('invalid token with spaces',encoding='utf-8')
        with self.assertRaises(ValueError):install.acquire_xtuis_token(tokenfile)

    def test_xtuis_token_stored_privately(self):
        self.target.mkdir()
        for name in ('platform_support.py','setup_support.py'):
            (self.target/name).write_bytes((self.source/name).read_bytes())
        install.store_xtuis_token(self.target,'synthetic-token')
        path=self.target/'runtime'/'xtuis.json'
        self.assertEqual(json.loads(path.read_text())['token'],'synthetic-token')
        self.assertTrue(install._load_runtime_support(self.target).is_private_file(path))

    @unittest.skipUnless(private_acl.tempdir_is_private(),
                         'temporary directories are not private on this platform')
    def test_xtuis_explicit_activation_never_prints_token(self):
        def fake_which(name):return '/synthetic/' + name
        with patch.object(install,'platform_name',return_value='macos'), \
             patch.object(install,'create_venv',side_effect=self.fake_venv), patch.object(install,'install_dependencies'), \
             patch.object(install,'activate_macos'), patch.object(install,'_trigger_recovered_collector'), patch.object(install,'login_douyin'), \
             patch.object(install.shutil,'which',side_effect=fake_which), \
             patch.object(install,'acquire_xtuis_token',return_value='synthetic-token') as acquire, \
             patch.object(install,'store_xtuis_token',wraps=install.store_xtuis_token) as store:
            result, output, errors = self.run_main(self.args('--activate','--xtuis'))
        self.assertEqual(result, 0)
        acquire.assert_called_once_with(None)
        store.assert_called_once_with(self.target,'synthetic-token')
        self.assertEqual(json.loads(output)['channel'],'xtuis')
        self.assertNotIn('synthetic-token',output+errors)
        self.assertEqual(json.loads((self.target/'collector-settings.json').read_text())['channel'],'xtuis')

    @unittest.skipUnless(private_acl.tempdir_is_private(),
                         'temporary directories are not private on this platform')
    def test_xtuis_private_file_activation_uses_actual_private_writer(self):
        tokenfile=self.root/'token.json'
        support=install._load_runtime_support(self.source)
        with tokenfile.open('xb') as stream:
            support.prepare_private_output(tokenfile, fd=stream.fileno())
            stream.write(json.dumps({'token':'synthetic-token'}).encode('utf-8'))
        def fake_which(name):return '/synthetic/' + name
        with patch.object(install,'platform_name',return_value='macos'), \
             patch.object(install,'create_venv',side_effect=self.fake_venv), patch.object(install,'install_dependencies'), \
             patch.object(install,'activate_macos'), patch.object(install,'_trigger_recovered_collector'), patch.object(install,'login_douyin'), \
             patch.object(install.shutil,'which',side_effect=fake_which):
            result, output, errors = self.run_main(self.args('--activate','--xtuis','--xtuis-token-file',str(tokenfile)))
        self.assertEqual(result,0,errors)
        stored=self.target/'runtime'/'xtuis.json'
        self.assertEqual(json.loads(stored.read_text())['token'],'synthetic-token')
        self.assertTrue(install._load_runtime_support(self.target).is_private_file(stored))
        self.assertEqual(json.loads(output)['channel'],'xtuis')
        self.assertFalse(json.loads(output)['collector_verified'])
        self.assertNotIn('synthetic-token',output+errors)

    @unittest.skipIf(os.name == 'nt', 'This test changes POSIX modes and requires symlink creation.')
    def test_runner_logs_private_and_channel_is_opt_in(self):
        with patch.object(install,'platform_name',return_value='macos'),patch.object(install,'create_venv',side_effect=self.fake_venv):
            result, _, _ = self.run_main(self.args('--prepare'))
        self.assertEqual(result,0)
        capture=self.root/'captured.json'
        (self.target/'multi_monitor.py').write_text(
            'import json, os, sys\nfrom pathlib import Path\nPath(os.environ["TEST_CAPTURE"]).write_text(json.dumps({"args":sys.argv[1:],"ths":os.environ.get("LOCAL_MONITOR_THS_COOKIE_FILE"),"douyin":os.environ.get("LOCAL_MONITOR_DOUYIN_COOKIE_FILE"),"refresh":os.environ.get("LOCAL_MONITOR_THS_BROWSER_REFRESH")}))\n',encoding='utf-8')
        env={'HOME':str(self.root),'PATH':install.os.environ.get('PATH','/usr/bin:/bin'),
             'TEST_CAPTURE':str(capture),'PYTHONDONTWRITEBYTECODE':'1',
             'LOCAL_MONITOR_THS_COOKIE_FILE':str(self.root/'unrelated-ths-cookie'),
             'LOCAL_MONITOR_DOUYIN_COOKIE_FILE':str(self.root/'unrelated-douyin-cookie')}
        run=lambda:subprocess.run([sys.executable,'-B',str(self.target/'run_collector.py')],
                                   env=env,capture_output=True,text=True,timeout=10)
        first=run();self.assertEqual(first.returncode,0,first.stderr)
        first_result=json.loads(capture.read_text())
        expected=['--quiet','--installed-settings',str((self.target/'collector-settings.json').resolve())]
        self.assertEqual(first_result['args'],expected)
        self.assertEqual(first_result['ths'],str((self.target/'state'/'ths_cookie.txt').resolve()))
        self.assertEqual(first_result['douyin'],str((self.target/'state'/'douyin_cookie.txt').resolve()))
        self.assertEqual(first_result['refresh'],'1')
        log=self.target/'state'/'logs'/'collector.log'
        self.assertEqual(log.stat().st_mode & 0o777,0o600)
        config=self.target/'collector-settings.json'
        settings=json.loads(config.read_text());settings['channel']='xtuis';config.write_text(json.dumps(settings))
        second=run();self.assertEqual(second.returncode,0,second.stderr)
        self.assertEqual(json.loads(capture.read_text())['args'],expected)
        log.chmod(0o644);capture.unlink()
        unsafe=run();self.assertNotEqual(unsafe.returncode,0)
        self.assertFalse(capture.exists())
        self.assertEqual(log.stat().st_mode & 0o777,0o644)
        log.unlink()
        unrelated=self.root/'unrelated.txt';unrelated.write_text('preserve')
        log.symlink_to(unrelated)
        symlink_run=run();self.assertNotEqual(symlink_run.returncode,0)
        self.assertEqual(unrelated.read_text(),'preserve')
        self.assertFalse(capture.exists())

    def test_login_failure_does_not_register_and_preserves_target(self):
        def fake_which(name):return '/synthetic/' + name
        with patch.object(install,'platform_name',return_value='macos'), \
             patch.object(install,'create_venv',side_effect=self.fake_venv), patch.object(install,'install_dependencies'), \
             patch.object(install,'login_douyin',side_effect=RuntimeError('login failed')), \
             patch.object(install,'activate_macos') as activate, \
             patch.object(install.shutil,'which',side_effect=fake_which):
            result, _, _ = self.run_main(self.args('--activate'))
        self.assertEqual(result,1)
        activate.assert_not_called()
        self.assertTrue(self.target.is_dir())

    def test_skipping_login_is_explicitly_not_verified(self):
        def fake_which(name):return '/synthetic/' + name
        with patch.object(install,'platform_name',return_value='macos'), \
             patch.object(install,'create_venv',side_effect=self.fake_venv), patch.object(install,'install_dependencies'), \
             patch.object(install,'login_douyin') as login, patch.object(install,'activate_macos'), patch.object(install,'_trigger_recovered_collector'), \
             patch.object(install.shutil,'which',side_effect=fake_which):
            result, output, _ = self.run_main(self.args('--activate','--skip-douyin-login'))
        self.assertEqual(result,0)
        login.assert_not_called()
        self.assertEqual(json.loads(output)['douyin_login'],'not_verified')
        self.assertFalse(json.loads(output)['collector_verified'])

    def test_login_uses_isolated_session_and_does_not_echo_browser_output(self):
        self.target.mkdir();(self.target/'state').mkdir()
        (self.target/'platform_support.py').write_bytes((self.source/'platform_support.py').read_bytes())
        cookie=self.target/'state'/'douyin_cookie.txt'
        support = install._load_runtime_support(self.target)
        def browser(node, script, env):
            self.assertEqual(node, '/synthetic/node')
            self.assertEqual(script, self.target / 'setup_douyin_login.cjs')
            with cookie.open('xb') as stream:
                support.prepare_private_output(cookie, fd=stream.fileno())
                stream.write(b'synthetic-session')
            self.assertEqual(env['LOCAL_CONTENT_MONITOR_STATE_DIR'], str(self.target / 'state'))
            self.assertEqual(env['LOCAL_MONITOR_DOUYIN_COOKIE_FILE'], str(cookie))
            self.assertEqual(env['LOCAL_MONITOR_PYTHON_PATH'], install.venv_python(self.target, 'macos'))
            self.assertEqual(env['LOCAL_MONITOR_CHROME_PATH'], '/synthetic/browser')
            return subprocess.CompletedProcess([], 0, 'private-browser-output', 'private-browser-error')
        err = io.StringIO()
        with patch.object(install, '_load_runtime_support', return_value=support), \
             patch.object(support, 'run_douyin_login', side_effect=browser), contextlib.redirect_stderr(err):
            install.login_douyin(self.target, 'macos', '/synthetic/node', '/synthetic/browser')
        self.assertNotIn('private-browser', err.getvalue())

    def test_login_distinguishes_saved_session_and_cleanup_failure(self):
        support = install._load_runtime_support(self.source)
        result = subprocess.CompletedProcess([], 2, 'private-browser-output', 'private-browser-error')
        with patch.object(install, '_load_runtime_support', return_value=support), \
             patch.object(support, 'run_douyin_login', return_value=result), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(install.LoginCleanupPending, '会话已保存') as error:
                install.login_douyin(self.target, 'macos', '/synthetic/node')
        self.assertNotIn('private-browser', str(error.exception))

    def test_health_requires_all_fresh_success_and_hides_target_ids(self):
        self.target.mkdir();state=self.target/'state';state.mkdir()
        db=sqlite3.connect(state/'monitor.sqlite3')
        db.execute('CREATE TABLE monitor_target_health(source TEXT,target_id TEXT,last_attempt TEXT,last_success TEXT,count INTEGER,state TEXT,error_kind TEXT)')
        now=datetime.now(timezone.utc)
        fresh=(now+timedelta(seconds=1)).isoformat()
        stale=(now-timedelta(days=1)).isoformat()
        targets=[{'platform':'douyin','account_id':'synthetic-one'},
                 {'platform':'tonghuashun','account_id':'synthetic-two'}]
        db.execute('INSERT INTO monitor_target_health VALUES (?,?,?,?,?,?,?)',('douyin','synthetic-one',fresh,fresh,3,'ok',None))
        db.execute('INSERT INTO monitor_target_health VALUES (?,?,?,?,?,?,?)',('tonghuashun','synthetic-two',fresh,stale,2,'partial','synthetic-error'))
        db.commit()
        result=install.read_collection_health(self.target,targets,now.timestamp())
        self.assertEqual(result['state'],'needs_attention')
        self.assertFalse(result['collector_verified'])
        self.assertEqual(result['targets']['ok'],1)
        self.assertEqual(result['targets']['partial'],1)
        self.assertNotIn('synthetic-one',str(result))
        self.assertNotIn('synthetic-error',str(result))
        db.execute("UPDATE monitor_target_health SET state='ok',last_success=? WHERE target_id='synthetic-two'",(fresh,));db.commit()
        result=install.read_collection_health(self.target,targets,now.timestamp())
        self.assertTrue(result['collector_verified'])
        db.execute("UPDATE monitor_target_health SET last_attempt=? WHERE target_id='synthetic-two'",(stale,));db.commit()
        self.assertEqual(install.read_collection_health(self.target,targets,now.timestamp())['state'],'pending')
        db.close()

    def test_fresh_health_with_second_precision_is_not_marked_stale(self):
        self.target.mkdir();state=self.target/'state';state.mkdir()
        db=sqlite3.connect(state/'monitor.sqlite3')
        db.execute('CREATE TABLE monitor_target_health(source TEXT,target_id TEXT,last_attempt TEXT,last_success TEXT,count INTEGER,state TEXT,error_kind TEXT)')
        now=datetime.now(timezone.utc);whole=now.isoformat(timespec='seconds')
        db.execute('INSERT INTO monitor_target_health VALUES (?,?,?,?,?,?,?)',('douyin','synthetic-id',whole,whole,1,'ok',None));db.commit();db.close()
        targets=[{'platform':'douyin','account_id':'synthetic-id'}]
        result=install.read_collection_health(self.target,targets,now.timestamp())
        self.assertTrue(result['collector_verified'])

    def test_health_empty_and_unknown_are_not_success(self):
        self.target.mkdir();state=self.target/'state';state.mkdir()
        db=sqlite3.connect(state/'monitor.sqlite3')
        db.execute('CREATE TABLE monitor_target_health(source TEXT,target_id TEXT,last_attempt TEXT,last_success TEXT,count INTEGER,state TEXT,error_kind TEXT)')
        now=datetime.now(timezone.utc);fresh=(now+timedelta(seconds=1)).isoformat()
        db.execute('INSERT INTO monitor_target_health VALUES (?,?,?,?,?,?,?)',('douyin','synthetic-id',fresh,None,0,'empty_unverified',None));db.commit()
        targets=[{'platform':'douyin','account_id':'synthetic-id'}]
        result=install.verify_activation(self.target,targets,now.timestamp(),0)
        self.assertFalse(result['collector_verified'])
        self.assertEqual(result['targets']['empty_unverified'],1)
        db.execute("UPDATE monitor_target_health SET state='unverified'");db.commit()
        result=install.verify_activation(self.target,targets,now.timestamp(),0)
        self.assertFalse(result['collector_verified'])
        self.assertEqual(result['state'],'needs_attention')
        self.assertEqual(result['targets']['unverified'],1)
        db.execute("UPDATE monitor_target_health SET state='unexpected-value'");db.commit()
        self.assertEqual(install.read_collection_health(self.target,targets,now.timestamp())['targets']['unrecognized'],1)
        db.close()

    def test_macos_registration_collision_preserves_existing_file(self):
        home=self.root/'home';folder=home/'Library'/'LaunchAgents';folder.mkdir(parents=True)
        existing=folder/(install.job_label(self.target)+'.plist');existing.write_text('preserve')
        with patch.object(install, '_run') as run:
            with self.assertRaises(ValueError):install.activate_macos(self.target,self.archive,51515,home=home)
        self.assertEqual(existing.read_text(),'preserve')
        run.assert_not_called()

    @unittest.skipUnless(hasattr(os, 'getuid'), 'launchd registration requires a Unix user ID.')
    def test_macos_start_failure_unloads_only_new_task(self):
        home=self.root/'home'; calls=[]
        def fake_run(cmd, *, check=True):
            calls.append(cmd)
            if cmd[1]=='print':return subprocess.CompletedProcess(cmd,1,'','')
            if cmd[1]=='kickstart':raise subprocess.CalledProcessError(1,cmd)
            return subprocess.CompletedProcess(cmd,0,'','')
        with patch.object(install,'_run',side_effect=fake_run), \
             patch.object(install,'available_dashboard_port',return_value=51515), \
             patch.object(install,'wait_for_dashboard',return_value=True):
            with self.assertRaises(subprocess.CalledProcessError):install.activate_macos(self.target,self.archive,51515,home=home)
        self.assertEqual([cmd[1] for cmd in calls],['print','print','bootstrap','bootstrap','kickstart','bootout','bootout'])
        for role in ('collector','dashboard'):
            self.assertFalse((home/'Library'/'LaunchAgents'/(install.job_label(self.target,role)+'.plist')).exists())
        self.assertTrue(all(install.job_label(self.target) in ' '.join(cmd) for cmd in calls))

    @unittest.skipUnless(hasattr(os, 'getuid'), 'launchd registration requires a Unix user ID.')
    def test_macos_registration_race_does_not_delete_other_file(self):
        home=self.root/'home'; folder=home/'Library'/'LaunchAgents';folder.mkdir(parents=True)
        existing=folder/(install.job_label(self.target)+'.plist')
        def race(*_args,**_kwargs):
            existing.write_text('other-process')
            raise FileExistsError('synthetic race')
        with patch.object(install,'_run',return_value=subprocess.CompletedProcess([],1,'','')), \
             patch.object(install,'available_dashboard_port',return_value=51515), \
             patch.object(install,'_write_private',side_effect=race):
            with self.assertRaises(FileExistsError):install.activate_macos(self.target,self.archive,51515,home=home)
        self.assertEqual(existing.read_text(),'other-process')

    def test_port_in_use_refused_before_any_installation_write(self):
        with socket.socket(socket.AF_INET,socket.SOCK_STREAM) as occupied:
            occupied.bind(('127.0.0.1',0));occupied.listen(1)
            port=occupied.getsockname()[1]
            with patch.object(install,'platform_name',return_value='macos'), patch.object(install,'create_venv',side_effect=self.fake_venv) as create:
                result, _, err=self.run_main(self.args('--prepare','--dashboard-port',str(port)))
        self.assertEqual(result,1)
        self.assertIn('port is unavailable',err)
        create.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_auto_port_and_dashboard_templates_use_loopback_service_paths(self):
        with patch.object(install,'platform_name',return_value='macos'),patch.object(install,'create_venv',side_effect=self.fake_venv):
            result, output, errors=self.run_main(self.args('--prepare'))
        self.assertEqual(result,0,errors)
        report=json.loads(output);port=int(report['dashboard_url'].split(':')[2].split('/')[0])
        self.assertTrue(1 <= port <= 65535)
        doc=plistlib.loads((self.target/'dashboard.plist').read_bytes())
        self.assertEqual(doc['Label'],install.job_label(self.target,'dashboard'))
        self.assertEqual(doc['ProgramArguments'][doc['ProgramArguments'].index('--port')+1],str(port))
        self.assertEqual(doc['ProgramArguments'][doc['ProgramArguments'].index('--archive-root')+1],str(self.archive))
        self.assertEqual(doc['ProgramArguments'][doc['ProgramArguments'].index('--status-db')+1],str(self.target/'state'/'monitor.sqlite3'))
        self.assertNotIn('--xtuis',doc['ProgramArguments'])
        self.assertTrue(doc['RunAtLoad'])

    @unittest.skipUnless(hasattr(os, 'getuid'), 'launchd registration requires a Unix user ID.')
    def test_dashboard_unavailable_rolls_back_mac_without_starting_collector(self):
        home=self.root/'home';calls=[]
        def fake_run(cmd, *, check=True):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd,1 if cmd[1]=='print' else 0,'','')
        with patch.object(install,'_run',side_effect=fake_run), \
             patch.object(install,'available_dashboard_port',return_value=51515), \
             patch.object(install,'wait_for_dashboard',return_value=False):
            with self.assertRaises(RuntimeError):install.activate_macos(self.target,self.archive,51515,home=home)
        self.assertEqual([c[1] for c in calls],['print','print','bootstrap','bootout'])
        self.assertIn(install.job_label(self.target,'dashboard'),calls[-1][-1])
        for role in ('collector','dashboard'):
            self.assertFalse((home/'Library'/'LaunchAgents'/(install.job_label(self.target,role)+'.plist')).exists())

    def test_dashboard_windows_xml_includes_archive_and_status_db(self):
        target=r'C:\Users\Example User\Monitor & Data';archive=r'C:\Users\Example User\Archive & Data'
        xml=install.windows_xml(target,'S-1-5-21-111-222-333-1001',role='dashboard',archive=archive,port=51515)
        root=ET.fromstring(xml);ns={'t':install.XML_NS}
        args=root.findtext('.//t:Arguments',namespaces=ns)
        self.assertIn('dashboard_server.py',args)
        self.assertIn('--archive-root',args)
        self.assertIn(archive,args)
        self.assertIn('--status-db',args)
        self.assertIn('monitor.sqlite3',args)
        self.assertIn('51515',args)
        self.assertNotIn('grok',args.lower())

    def test_windows_second_task_create_failure_only_removes_first_new_task(self):
        self.target.mkdir();calls=[]
        def fake_run(cmd, *, check=True):
            calls.append(cmd)
            if '/Query' in cmd:return subprocess.CompletedProcess(cmd,1,'','')
            if '/Create' in cmd and install.job_label(self.target,'collector') in cmd:
                raise subprocess.CalledProcessError(1,cmd)
            return subprocess.CompletedProcess(cmd,0,'','')
        with patch.object(install,'_run',side_effect=fake_run),patch.object(install,'available_dashboard_port',return_value=51515):
            with self.assertRaises(subprocess.CalledProcessError):
                install.activate_windows(self.target,'S-1-5-21-111-222-333-1001',self.archive,51515)
        deletions=[c for c in calls if '/Delete' in c]
        self.assertEqual(len(deletions),1)
        self.assertIn(install.job_label(self.target,'dashboard'),deletions[0])
        self.assertNotIn(install.job_label(self.target,'collector'),deletions[0])

    def test_windows_xml_is_well_formed_and_collection_only(self):
        target=r'C:\Users\Example User\监控 & Data'
        xml=install.windows_xml(target,'S-1-5-21-111-222-333-1001',start_boundary='2026-11-27T12:00:00+08:00')
        self.assertTrue(xml.startswith((b'\xff\xfe', b'\xfe\xff')))
        text = xml.decode('utf-16')
        self.assertIn("encoding='utf-16'", text.splitlines()[0].lower())
        tree=ET.fromstring(xml)
        ns={'t':install.XML_NS}
        self.assertEqual(tree.findtext('.//t:Interval',namespaces=ns),'PT5M')
        self.assertEqual(tree.findtext('.//t:LogonType',namespaces=ns),'InteractiveToken')
        self.assertEqual(tree.findtext('.//t:RunLevel',namespaces=ns),'LeastPrivilege')
        self.assertIn('pythonw.exe',tree.findtext('.//t:Command',namespaces=ns))
        self.assertIn('run_collector.py',tree.findtext('.//t:Arguments',namespaces=ns))
        self.assertNotIn('grok',text.lower())
        self.assertIn('监控', tree.findtext('.//t:WorkingDirectory',namespaces=ns))
        with self.assertRaises(ValueError):install.windows_xml(target,'bad-sid')

    def test_windows_task_collision_never_replaces_task(self):
        self.target.mkdir()
        with patch.object(install,'_run',return_value=subprocess.CompletedProcess([],0,'','')) as run:
            with self.assertRaises(ValueError):install.activate_windows(self.target,'S-1-5-21-111-222-333-1001',self.archive,51515)
        self.assertEqual(run.call_count,1)
        self.assertIn('/Query',run.call_args.args[0])
        self.assertTrue(self.target.exists())

    def test_windows_run_failure_removes_only_new_task(self):
        self.target.mkdir();calls=[]
        def fake_run(cmd, *, check=True):
            calls.append(cmd)
            if '/Query' in cmd:return subprocess.CompletedProcess(cmd,1,'','')
            if '/Run' in cmd:raise subprocess.CalledProcessError(1,cmd)
            return subprocess.CompletedProcess(cmd,0,'','')
        with patch.object(install,'_run',side_effect=fake_run), \
             patch.object(install,'available_dashboard_port',return_value=51515):
            with self.assertRaises(subprocess.CalledProcessError):install.activate_windows(self.target,'S-1-5-21-111-222-333-1001',self.archive,51515)
        self.assertEqual([cmd[1] for cmd in calls],['/Query','/Query','/Create','/Create','/Run','/End','/Delete','/End','/Delete'])
        self.assertTrue(self.target.exists())
        self.assertTrue(all(any(install.job_label(self.target) in arg for arg in cmd) for cmd in calls))

    def test_dependency_installation_uses_private_cache_and_no_shell(self):
        self.target.mkdir();(self.target/'state').mkdir()
        with patch.object(install.subprocess,'run',return_value=subprocess.CompletedProcess([],0)) as run:
            install.install_dependencies(self.target,'macos','/synthetic/node','/synthetic/npm')
        self.assertEqual(run.call_count,2)
        pip_call,npm_call=run.call_args_list
        self.assertEqual(pip_call.kwargs['env']['PIP_CONFIG_FILE'],install.os.devnull)
        self.assertEqual(npm_call.kwargs['env']['NPM_CONFIG_CACHE'],str(self.target/'state'/'npm-cache'))
        self.assertNotEqual(npm_call.kwargs['env']['NPM_CONFIG_USERCONFIG'],npm_call.kwargs['env']['NPM_CONFIG_GLOBALCONFIG'])
        self.assertIn('--ignore-scripts',npm_call.args[0])
        self.assertNotIn('shell',npm_call.kwargs)

if __name__=='__main__':
    unittest.main()
