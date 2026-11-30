"""Recovery tests use only temporary runtimes and synthetic dependencies."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

try:
    import private_acl
except ModuleNotFoundError:  # direct invocation from the repository root
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import private_acl

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('_resume_installer', ROOT / 'tools' / 'install.py')
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)


class ResumeInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='resume-tests-')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.target = self.base / 'runtime'
        self.archive = self.base / 'archive'
        self.home = self.base / 'home'
        self.home.mkdir()

    def args(self, *flags, author='tonghuashun=synthetic_id'):
        return ['--target-dir', str(self.target), '--archive-dir', str(self.archive),
                '--author', author, '--platform', 'macos', '--accept-non-commercial',
                '--verify-seconds', '0', *flags]

    def fake_venv(self, target):
        python = Path(target) / '.venv' / 'bin' / 'python'
        python.parent.mkdir(parents=True)
        python.write_text('synthetic interpreter', encoding='utf-8')

    def invoke(self, args, *, login=None, dependencies=None, scheduler_return=1):
        stdout, stderr = io.StringIO(), io.StringIO()
        failed_query = subprocess.CompletedProcess(['synthetic'], scheduler_return, '', '')
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr), \
             patch.object(install, 'platform_name', return_value='macos'), \
             patch.object(install, 'create_venv', side_effect=self.fake_venv), \
             patch.object(install, 'install_dependencies', side_effect=dependencies) as deps, \
             patch.object(install, 'login_douyin', side_effect=login) as qr, \
             patch.object(install, 'activate_macos') as activate, \
             patch.object(install, '_run', return_value=failed_query), \
             patch.object(install.os, 'getuid', return_value=1000, create=True), \
             patch.object(install.Path, 'home', return_value=self.home), \
             patch.object(install.shutil, 'which', side_effect=lambda name: '/synthetic/' + name):
            result = install.main(args)
        return result, stdout.getvalue(), stderr.getvalue(), deps, qr, activate

    def prepare(self):
        result, _, err, *_ = self.invoke(self.args('--prepare'))
        self.assertEqual(result, 0, err)

    def test_prepared_installation_resumes_without_replacing_archive_or_token(self):
        self.prepare()
        self.archive.mkdir()
        sentinel = self.archive / 'keep.md'
        sentinel.write_text('preserve', encoding='utf-8')
        first = (self.target / 'targets.json').read_bytes()
        code, output, err, deps, _, activate = self.invoke(self.args('--activate', '--resume'))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(output)['mode'], 'activated')
        self.assertEqual(sentinel.read_text(), 'preserve')
        self.assertEqual((self.target / 'targets.json').read_bytes(), first)
        deps.assert_called_once(); activate.assert_called_once()
        code, _, err, deps, _, activate = self.invoke(self.args('--activate', '--resume'))
        self.assertEqual(code, 1); self.assertIn('already active', err)
        deps.assert_not_called(); activate.assert_not_called()

    def test_macos_mock_does_not_depend_on_host_getuid(self):
        class MissingGetuid:
            def __getattr__(self, name):
                if name == 'getuid':
                    raise AttributeError(name)
                return getattr(os, name)
        # Windows has no os.getuid. The simulated macOS scheduler supplies its
        # own value rather than depending on that host-specific API.
        with patch.object(install, 'os', MissingGetuid()):
            self.prepare()
            code, _, err, _, _, activate=self.invoke(self.args('--activate', '--resume'))
        self.assertEqual(code, 0, err)
        activate.assert_called_once()

    @unittest.skipUnless(private_acl.tempdir_is_private(),
                         'temporary directories are not private on this platform')
    def test_login_failure_can_resume_and_keeps_existing_private_token(self):
        kwargs = {'author': 'douyin=synthetic_id'}
        with patch.object(install, 'acquire_xtuis_token', return_value='synthetic-token'):
            code, _, _, _, _, activate = self.invoke(
                self.args('--activate', '--xtuis', **kwargs), login=RuntimeError('synthetic failure'))
        self.assertEqual(code, 1); activate.assert_not_called()
        token = self.target / 'runtime' / 'xtuis.json'
        original = token.read_bytes()
        with patch.object(install, 'acquire_xtuis_token', side_effect=AssertionError('must not prompt')):
            code, output, err, deps, qr, activate = self.invoke(self.args('--activate', '--resume', '--xtuis', **kwargs))
        self.assertEqual(code, 0, err)
        self.assertEqual(token.read_bytes(), original)
        self.assertNotIn('synthetic-token', output + err)
        deps.assert_not_called(); qr.assert_called_once(); activate.assert_called_once()

    @unittest.skipUnless(private_acl.tempdir_is_private(),
                         'temporary directories are not private on this platform')
    def test_changed_existing_token_is_not_overwritten_or_reused(self):
        kwargs = {'author': 'douyin=synthetic_id'}
        with patch.object(install,'acquire_xtuis_token',return_value='synthetic-token'):
            code, _, _, _, _, _ = self.invoke(self.args('--activate','--xtuis',**kwargs),
                                             login=RuntimeError('synthetic failure'))
        self.assertEqual(code,1)
        token=self.target/'runtime'/'xtuis.json'
        token.write_text('{"token":"changed-synthetic-token"}',encoding='utf-8')
        original=token.read_bytes()
        code, _, err, deps, qr, activate=self.invoke(self.args('--activate','--resume','--xtuis',**kwargs))
        self.assertEqual(code,1);self.assertIn('changed',err)
        self.assertEqual(token.read_bytes(),original)
        deps.assert_not_called();qr.assert_not_called();activate.assert_not_called()

    def test_cleanup_pending_reuses_saved_session_after_profile_cleanup(self):
        kwargs = {'author':'douyin=synthetic_id'}
        profile = self.target / 'state' / '.douyin-login-synthetic'
        cookie = self.target / 'state' / 'douyin_cookie.txt'

        def save_and_report_cleanup(*_):
            install._write_private(cookie, b'sessionid=synthetic')
            profile.mkdir()
            raise install.LoginCleanupPending('synthetic cleanup pending')

        code, _, _, _, qr, activate = self.invoke(self.args('--activate', **kwargs), login=save_and_report_cleanup)
        self.assertEqual(code, 1)
        qr.assert_called_once()
        activate.assert_not_called()
        code, _, error, _, qr, activate = self.invoke(self.args('--activate', '--resume', **kwargs))
        self.assertEqual(code, 1)
        self.assertIn('会话已保存', error)
        qr.assert_not_called()
        activate.assert_not_called()
        profile.rmdir()
        for invalid in (b'', b'msToken=synthetic', b'sessionid=', b'sessionid=a\nb',
                        b'sessionid=a; sessionid=b', b'sessionid=' + b'a' * 32769):
            with self.subTest(invalid_length=len(invalid)):
                cookie.write_bytes(invalid)
                code, _, error, _, qr, activate = self.invoke(self.args('--activate', '--resume', **kwargs))
                self.assertEqual(code, 1)
                self.assertIn('无法确认已保存', error)
                qr.assert_not_called()
                activate.assert_not_called()
        cookie.write_bytes(b'sessionid=synthetic')
        access = cookie.with_name(cookie.name + '.access.json')
        install._write_private(access, b'{"manual":"verification_required","retry_at":0}')
        code, _, error, _, qr, activate = self.invoke(self.args('--activate', '--resume', **kwargs))
        self.assertEqual(code, 1)
        self.assertIn('无法确认已保存', error)
        qr.assert_not_called()
        activate.assert_not_called()
        deadline = b'{"manual":"","retry_at":253402300000}'
        access.write_bytes(deadline)
        code, output, error, _, qr, activate = self.invoke(self.args('--activate', '--resume', **kwargs))
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)['douyin_login'], 'completed_locally')
        qr.assert_not_called()
        activate.assert_called_once()
        self.assertEqual(access.read_bytes(), deadline)

    def test_recovery_starts_collector_only_after_releasing_run_lock(self):
        self.prepare()
        observed = []
        support = install._load_runtime_support(install.SOURCE)
        def start(target, system):
            with (target/'state'/'run.lock').open('a+') as lock:
                support.acquire_file_lock(lock, blocking=False)
                observed.append((target, system))
        with patch.object(install, '_trigger_recovered_collector', side_effect=start):
            code, _, err, _, _, activate = self.invoke(self.args('--activate', '--resume'))
        self.assertEqual(code, 0, err)
        self.assertEqual(observed, [(self.target, 'macos')])
        self.assertEqual(activate.call_args.kwargs, {'start_collector': False})

    def test_fresh_installation_holds_the_same_lock_as_recovery(self):
        # Spawn a separate process while dependencies are being installed;
        # it must see the run lock busy and not modify the live environment.
        script = '''import importlib.util, pathlib, sys
spec=importlib.util.spec_from_file_location("installer",sys.argv[1]); mod=importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
try:
    with mod._recovery_lock(pathlib.Path(sys.argv[2])): print("UNLOCKED")
except ValueError: print("BUSY")
'''
        observed=[]
        def during_install(target, *unused):
            result = subprocess.run([sys.executable, '-c', script, str(ROOT/'tools'/'install.py'), str(target)],
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            observed.append(result.stdout.strip())
        support = install._load_runtime_support(install.SOURCE)
        def start_after_unlock(target, system):
            with (target/'state'/'run.lock').open('a+') as lock:
                support.acquire_file_lock(lock, blocking=False)
        with patch.object(install, '_trigger_recovered_collector', side_effect=start_after_unlock):
            code, _, err, _, _, activate=self.invoke(self.args('--activate'), dependencies=during_install)
        self.assertEqual(code, 0, err)
        self.assertEqual(observed, ['BUSY'])
        self.assertEqual(activate.call_args.kwargs, {'start_collector': False})

    def test_windows_task_xml_reused_only_when_exactly_generated(self):
        self.target.mkdir()
        install.protect_new_directory(self.target)
        path=self.target/'task-collector.xml'
        sid='S-1-5-21-123'
        content=install.windows_xml(str(self.target),sid,role='collector',archive=str(self.archive),
                                    port=43210,start_boundary='2026-11-27T10:00:00+08:00')
        install._write_private(path,content)
        install._windows_recovery_template(path,self.target,sid,'collector',self.archive,43210)
        self.assertEqual(path.read_bytes(),content)
        path.write_bytes(content.decode('utf-16').replace('PT5M', 'PT1M').encode('utf-16'))
        changed=path.read_bytes()
        self.assertNotEqual(changed, content)
        with self.assertRaises(ValueError):
            install._windows_recovery_template(path,self.target,sid,'collector',self.archive,43210)
        self.assertEqual(path.read_bytes(),changed)
        old_utf8 = content.decode('utf-16').replace("encoding='utf-16'", "encoding='utf-8'").encode('utf-8')
        path.write_bytes(old_utf8)
        with self.assertRaises(ValueError):
            install._windows_recovery_template(path,self.target,sid,'collector',self.archive,43210)
        self.assertEqual(path.read_bytes(),old_utf8)

    def test_windows_failed_registration_can_reuse_own_untouched_xml(self):
        self.target.mkdir(); install.protect_new_directory(self.target)
        sid='S-1-5-21-123'; calls=[]; creates=0
        def first(command, *, check=True):
            nonlocal creates
            calls.append(command)
            if '/Query' in command:return subprocess.CompletedProcess(command,1,'','')
            if '/Create' in command:
                creates+=1
                if creates==2:raise subprocess.CalledProcessError(1,command)
            return subprocess.CompletedProcess(command,0,'','')
        with patch.object(install,'_run',side_effect=first), \
             patch.object(install,'available_dashboard_port',return_value=43210):
            with self.assertRaises(subprocess.CalledProcessError):
                install.activate_windows(self.target,sid,self.archive,43210,start_collector=False)
        paths=[self.target/('task-'+role+'.xml') for role in ('collector','dashboard')]
        original=[path.read_bytes() for path in paths]
        self.assertTrue(any('/Delete' in call for call in calls))
        def retry(command, *, check=True):
            return subprocess.CompletedProcess(command,1 if '/Query' in command else 0,'','')
        with patch.object(install,'_run',side_effect=retry), \
             patch.object(install,'wait_for_dashboard',return_value=True), \
             patch.object(install,'available_dashboard_port',return_value=43210):
            install.activate_windows(self.target,sid,self.archive,43210,
                                     start_collector=False,allow_existing_templates=True)
        self.assertEqual([path.read_bytes() for path in paths],original)

    def test_runtime_and_archive_must_not_overlap_even_through_ancestors(self):
        for target, archive in ((self.target,self.target/'archive'),
                                (self.target,self.base),
                                (self.target,self.target)):
            with self.subTest(target=target,archive=archive):
                with self.assertRaises(ValueError):install.validate_target_paths(target,archive)

    def test_modified_code_settings_or_dependency_refuse_before_actions(self):
        for name in ('code', 'settings', 'venv'):
            with self.subTest(name=name), tempfile.TemporaryDirectory(prefix='resume-tamper-') as t:
                self.base = Path(t); self.target = self.base/'runtime'; self.archive = self.base/'archive'; self.home=self.base/'home'; self.home.mkdir()
                self.prepare()
                p = {'code':self.target/'multi_monitor.py', 'settings':self.target/'targets.json',
                     'venv':self.target/'.venv'/'bin'/'python'}[name]
                with p.open('a', encoding='utf-8') as stream:stream.write('\nmodified')
                code, _, _, deps, qr, activate = self.invoke(self.args('--activate','--resume'))
                self.assertEqual(code,1); deps.assert_not_called(); qr.assert_not_called(); activate.assert_not_called()
                self.assertTrue(p.read_text(encoding='utf-8').endswith('modified'))

    def test_task_collision_and_unmarked_directory_fail_closed(self):
        self.prepare()
        code, _, _, deps, _, activate = self.invoke(self.args('--activate','--resume'), scheduler_return=0)
        self.assertEqual(code, 1); deps.assert_not_called(); activate.assert_not_called()
        (self.target/'state'/'install-recovery.json').unlink()
        code, _, err, deps, _, activate = self.invoke(self.args('--activate','--resume'))
        self.assertEqual(code,1); self.assertIn('recovery marker',err)
        deps.assert_not_called(); activate.assert_not_called()

    def test_changed_arguments_and_interrupted_dependencies_fail_closed(self):
        def interrupted(target, *unused):
            (Path(target)/'.venv'/'bin'/'python').write_text('partial change', encoding='utf-8')
            raise RuntimeError('synthetic install interruption')
        code, _, _, _, _, _ = self.invoke(self.args('--activate'), dependencies=interrupted)
        self.assertEqual(code,1)
        code, _, err, deps, _, activate = self.invoke(self.args('--activate','--resume'))
        self.assertEqual(code,1);self.assertIn('changed',err)
        deps.assert_not_called();activate.assert_not_called()
        self.assertEqual((self.target/'.venv'/'bin'/'python').read_text(),'partial change')

    @unittest.skipIf(os.name == 'nt', 'Symlink creation needs extra Windows privileges.')
    def test_linked_state_directory_is_not_followed(self):
        self.prepare()
        state=self.target/'state';original=self.target/'saved-state';state.rename(original)
        outside=self.base/'outside';outside.mkdir();(outside/'sentinel').write_text('untouched')
        state.symlink_to(outside, target_is_directory=True)
        code, _, _, deps, _, activate=self.invoke(self.args('--activate','--resume'))
        self.assertEqual(code,1);deps.assert_not_called();activate.assert_not_called()
        self.assertEqual((outside/'sentinel').read_text(),'untouched')
        self.assertEqual(sorted(p.name for p in outside.iterdir()),['sentinel'])


if __name__ == '__main__':
    unittest.main()
