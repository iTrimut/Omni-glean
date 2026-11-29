"""Isolated tests of private cookie writes; all cookie values are synthetic."""
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import platform_support
import secure_cookie_storage as storage


class PrivateCookieStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "state"
        self.state.mkdir(mode=0o700)
        # A Windows mode argument does not install the protected state DACL.
        # Harden the empty test directory exactly as the installer does.
        storage.prepare_private_directory(self.state)
        environment = {"LOCAL_CONTENT_MONITOR_STATE_DIR": str(self.state),
                       "PATH": os.environ.get("PATH", os.defpath)}
        for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT"):
            if key in os.environ:
                environment[key] = os.environ[key]
        self.env = patch.dict(os.environ, environment, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_douyin_valid_session_is_private_and_cleanup_removes_profile(self):
        session = storage.prepare()
        self.assertEqual(session.parent, self.state.resolve())
        profile = session / "profile"
        profile.mkdir()
        cookies = [
            {"name":"sessionid", "value":"synthetic-session", "domain":".douyin.com", "path":"/", "expires":-1},
            {"name":"msToken", "value":"synthetic-token", "domain":"www.douyin.com", "path":"/"},
            {"name":"sessionid", "value":"wrong-site", "domain":"evil.invalid", "path":"/"},
            {"name":"unrelated", "value":"ignored", "domain":".douyin.com", "path":"/"},
        ]
        storage.commit(str(session), cookies)
        target = self.state / "douyin_cookie.txt"
        self.assertEqual(target.read_text(encoding="utf-8"), "msToken=synthetic-token; sessionid=synthetic-session")
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(session.stat().st_mode), 0o700)
        storage.cleanup(str(session))
        self.assertFalse(session.exists())

    def test_invalid_login_never_overwrites_existing_cookie(self):
        target = self.state / "douyin_cookie.txt"
        target.write_text("original", encoding="utf-8")
        session = storage.prepare()
        self.addCleanup(lambda: storage.cleanup(str(session)) if session.exists() else None)
        invalid = [
            [],
            [{"name":"sessionid","value":"x","domain":"evil.invalid"}],
            [{"name":"sessionid","value":"x","domain":".douyin.com","path":"/other"}],
            [{"name":"sessionid","value":"bad;injection","domain":".douyin.com"}],
            [{"name":"sessionid","value":"expired","domain":".douyin.com","expires":1}],
            [{"name":"sessionid","value":"one","domain":".douyin.com"},
             {"name":"sessionid","value":"two","domain":"www.douyin.com"}],
        ]
        for cookies in invalid:
            with self.subTest(count=len(cookies)), self.assertRaises(ValueError):
                storage.commit(str(session), cookies)
            self.assertEqual(target.read_text(encoding="utf-8"), "original")

    def test_successful_relogin_waits_for_cookie_reader_then_replaces_privately(self):
        target = self.state / 'douyin_cookie.txt'
        target.write_text('sessionid=synthetic-old', encoding='utf-8')
        if sys.platform != 'win32':
            target.chmod(0o600)
        session = storage.prepare()
        self.addCleanup(lambda: storage.cleanup(str(session)) if session.exists() else None)
        marker = self.state / 'writer-ready'
        code = '''import pathlib, sys\nimport secure_cookie_storage as s\npathlib.Path(sys.argv[2]).touch()\ns.commit(sys.argv[1], [{'name':'sessionid','value':'synthetic-new','domain':'.douyin.com'}])\n'''
        with platform_support.douyin_cookie_lock(target):
            child = subprocess.Popen([sys.executable, '-B', '-c', code, str(session), str(marker)],
                                     cwd=Path(storage.__file__).parent,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.addCleanup(lambda: child.kill() if child.poll() is None else None)
            deadline = time.monotonic() + 10
            while not marker.exists() and time.monotonic() < deadline and child.poll() is None:
                time.sleep(.02)
            self.assertTrue(marker.exists(), 'child did not start')
            with self.assertRaises(subprocess.TimeoutExpired):
                child.wait(timeout=.2)
            self.assertEqual(target.read_text(encoding='utf-8'), 'sessionid=synthetic-old')
        _, stderr = child.communicate(timeout=90 if sys.platform == 'win32' else 15)
        self.assertEqual(child.returncode, 0, stderr.decode(errors='replace'))
        self.assertEqual(target.read_text(encoding='utf-8'), 'sessionid=synthetic-new')
        if sys.platform != 'win32':
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_ths_private_write_and_failure_preserves_previous_cookie(self):
        storage.commit_ths("synthetic-v")
        target = self.state / "ths_cookie.txt"
        self.assertEqual(target.read_text(encoding="utf-8"), "v=synthetic-v")
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        for invalid in ("", "bad;value", "bad\nvalue"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                storage.commit_ths(invalid)
            self.assertEqual(target.read_text(encoding="utf-8"), "v=synthetic-v")
        with patch.object(storage, "private_write", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                storage.commit_ths("new-value")
        self.assertEqual(target.read_text(encoding="utf-8"), "v=synthetic-v")

    def test_rejects_nonprivate_state_and_arbitrary_cleanup_paths(self):
        if sys.platform != "win32":
            self.state.chmod(0o755)
            with self.assertRaises(PermissionError):
                storage.prepare()
            self.state.chmod(0o700)
        with self.assertRaises(ValueError):
            storage.cleanup(str(self.state))
        self.assertTrue(self.state.exists())

    def test_windows_session_hardening_requires_both_acl_operations(self):
        session = self.state / ".douyin-login-synthetic"
        session.mkdir()
        def acl(path, script):
            self.assertEqual(path, session)
            if script == storage._WINDOWS_DIR_HARDEN:
                return {"hardened": True}
            self.assertEqual(script, storage._WINDOWS_DIR_VERIFY)
            return {"private": True}
        with patch.object(storage.sys, "platform", "win32"), \
             patch.object(platform_support, "_run_windows_acl_script", side_effect=acl) as calls:
            storage._harden_session(session)
            self.assertEqual(calls.call_count, 2)
        with patch.object(storage.sys, "platform", "win32"), \
             patch.object(platform_support, "_run_windows_acl_script", side_effect=[{"hardened":True},{"private":False}]):
            with self.assertRaises(PermissionError):
                storage._harden_session(session)

    def test_new_empty_directory_is_hardened_and_existing_data_is_never_modified(self):
        directory = self.state / "new"
        directory.mkdir()
        self.assertEqual(storage.prepare_private_directory(directory), directory.resolve())
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        (directory / "existing.txt").write_text("do not modify", encoding="utf-8")
        with self.assertRaises(PermissionError):
            storage.prepare_private_directory(directory)
        self.assertEqual((directory / "existing.txt").read_text(encoding="utf-8"), "do not modify")

    def test_windows_new_directory_requires_acl_readback(self):
        directory = self.state / "new"
        directory.mkdir()
        with patch.object(storage.sys, "platform", "win32"), \
             patch.object(platform_support, "_run_windows_acl_script", side_effect=[{"hardened":True},{"private":True}]) as calls, \
             patch.object(platform_support, "_windows_acl_is_private", return_value=True) as final_check:
            self.assertEqual(storage.prepare_private_directory(directory), directory.resolve())
        self.assertEqual(calls.call_count, 2)
        final_check.assert_called_once_with(directory)

    def test_reparse_directory_is_rejected_before_acl_hardening(self):
        directory = self.state / "synthetic-junction"
        directory.mkdir()
        original_lstat = Path.lstat
        def junction_lstat(path, *args, **kwargs):
            result = original_lstat(path, *args, **kwargs)
            if path == directory:
                return SimpleNamespace(st_mode=result.st_mode, st_file_attributes=0x400)
            return result
        with patch.object(Path, "lstat", junction_lstat), \
             patch.object(storage.sys, "platform", "win32"), \
             patch.object(platform_support, "_run_windows_acl_script") as acl:
            with self.assertRaises(PermissionError):
                storage.prepare_private_directory(directory)
            with self.assertRaises(PermissionError):
                storage._harden_session(directory)
            acl.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Requires a real Windows ACL")
    def test_real_windows_directory_rejects_untrusted_access(self):
        directory = self.state / "synthetic-empty-directory"
        directory.mkdir()
        storage.prepare_private_directory(directory)
        self.assertEqual(platform_support._run_windows_acl_script(
            directory, storage._WINDOWS_DIR_VERIFY), {"private": True})
        # Add Everyone only to the empty test directory, preserving the
        # current user and SYSTEM so cleanup remains possible.
        broaden = r"""
$ErrorActionPreference = 'Stop'
try {
    $path = $env:LOCAL_MONITOR_ACL_CHECK_FILE
    $acl = New-Object System.Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    $current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $system = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-18')
    $everyone = New-Object System.Security.Principal.SecurityIdentifier('S-1-1-0')
    $inherit = [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
    $propagate = [System.Security.AccessControl.PropagationFlags]::None
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    foreach ($sid in @($current, $system, $everyone)) {
        $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
            $sid, [System.Security.AccessControl.FileSystemRights]::FullControl, $inherit, $propagate, $allow))
    }
    (Get-Item -LiteralPath $path).SetAccessControl($acl)
    @{ changed = $true } | ConvertTo-Json -Compress
} catch { exit 1 }
"""
        self.assertEqual(platform_support._run_windows_acl_script(directory, broaden), {"changed": True})
        self.assertEqual(platform_support._run_windows_acl_script(
            directory, storage._WINDOWS_DIR_VERIFY), {"private": False})
        with self.assertRaises(PermissionError):
            storage._private_dir(directory)

    def test_cli_uses_stdin_and_never_prints_cookie_value(self):
        script = Path(storage.__file__)
        environment = {"HOME": self.temp.name, "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                       "LOCAL_CONTENT_MONITOR_STATE_DIR": str(self.state), "PYTHONDONTWRITEBYTECODE":"1"}
        for key in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT"):
            if key in os.environ:
                environment[key] = os.environ[key]
        prepared = subprocess.run([sys.executable,"-B",str(script),"prepare"], env=environment,
                                  capture_output=True,text=True,check=True)
        session = json.loads(prepared.stdout)["session"]
        value = {"session":session, "cookies":[{"name":"sessionid","value":"synthetic-secret", "domain":".douyin.com"}]}
        saved = subprocess.run([sys.executable,"-B",str(script),"commit"],env=environment,
                               input=json.dumps(value),capture_output=True,text=True,check=True)
        self.assertNotIn("synthetic-secret", saved.stdout + saved.stderr)
        subprocess.run([sys.executable,"-B",str(script),"cleanup"],env=environment,
                       input=json.dumps({"session":session}),capture_output=True,text=True,check=True)


if __name__ == "__main__":
    unittest.main()
