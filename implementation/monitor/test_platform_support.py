import base64
import errno
import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import platform_support as support


class PlatformSupportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_windows_redirected_desktop_takes_precedence_over_userprofile(self):
        redirected = self.root / "OneDrive" / "Desktop"
        with patch.object(support.sys, "platform", "win32"), \
             patch.object(support, "_windows_known_desktop", return_value=str(redirected)), \
             patch.dict(os.environ, {"USERPROFILE": str(self.root / "profile")}):
            self.assertEqual(support.get_desktop_dir(), redirected)

    def test_windows_desktop_api_failure_uses_userprofile_fallback(self):
        with patch.object(support.sys, "platform", "win32"), \
             patch.object(support, "_windows_known_desktop", return_value=None), \
             patch.dict(os.environ, {"USERPROFILE": str(self.root / "profile")}):
            self.assertEqual(support.get_desktop_dir(), self.root / "profile" / "Desktop")

    def test_nonwindows_desktop_uses_home(self):
        for system in ("darwin", "linux"):
            with self.subTest(system=system), patch.object(support.sys, "platform", system), \
                 patch.object(support.Path, "home", return_value=self.root), \
                 patch.object(support, "_windows_known_desktop") as query:
                self.assertEqual(support.get_desktop_dir(), self.root / "Desktop")
                query.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Real POSIX permission bits are tested only on Unix.")
    def test_private_file_requires_private_regular_nonlink_file_on_unix(self):
        private = self.root / "config.json"
        private.write_text("{}")
        private.chmod(0o600)
        self.assertTrue(support.is_private_file(private))
        private.chmod(0o644)
        self.assertFalse(support.is_private_file(private))
        private.chmod(0o600)
        link = self.root / "linked.json"
        link.symlink_to(private)
        self.assertFalse(support.is_private_file(link))
        self.assertFalse(support.is_private_file(self.root))

    def test_windows_acl_check_uses_literal_path_and_never_bypasses_execution_policy(self):
        path = self.root / "config with ' quote.json"
        path.write_text("{}")
        result = SimpleNamespace(returncode=0, stdout='{"private":true}', stderr="")
        with patch.object(support, "_powershell_executable", return_value=Path("trusted-powershell.exe")), \
             patch.object(support.subprocess, "run", return_value=result) as call:
            self.assertTrue(support._windows_acl_is_private(path))
        args = call.call_args.args[0]
        self.assertFalse(any("executionpolicy" in arg.lower() for arg in args))
        script = base64.b64decode(args[args.index("-EncodedCommand") + 1]).decode("utf-16le")
        self.assertIn("Get-Acl -LiteralPath $path", script)
        self.assertIn("GetAccessRules($true, $true, $sidType)", script)
        self.assertIn("S-1-5-18", script)
        self.assertIn("S-1-5-32-544", script)
        self.assertNotIn(str(path), script)
        self.assertEqual(call.call_args.kwargs["env"]["LOCAL_MONITOR_ACL_CHECK_FILE"], str(path.resolve()))

    def test_windows_acl_failure_is_not_treated_as_private(self):
        path = self.root / "config.json"
        for result in (
            SimpleNamespace(returncode=0, stdout='{"private":false}', stderr=""),
            SimpleNamespace(returncode=0, stdout='{"private":"true"}', stderr=""),
            SimpleNamespace(returncode=1, stdout='{"private":true}', stderr=""),
            SimpleNamespace(returncode=0, stdout="not JSON", stderr=""),
        ):
            with self.subTest(result=result.stdout), \
                 patch.object(support, "_powershell_executable", return_value=Path("trusted-powershell.exe")), \
                 patch.object(support.subprocess, "run", return_value=result):
                self.assertFalse(support._windows_acl_is_private(path))
        with patch.object(support, "_powershell_executable", return_value=None):
            self.assertFalse(support._windows_acl_is_private(path))
        with patch.object(support, "_powershell_executable", return_value=Path("trusted-powershell.exe")), \
             patch.object(support.subprocess, "run", side_effect=subprocess.TimeoutExpired("powershell", 10)):
            self.assertFalse(support._windows_acl_is_private(path))

    def test_windows_private_file_uses_acl_decision_instead_of_posix_mode(self):
        path = self.root / "config.json"
        path.write_text("{}")
        with patch.object(support.sys, "platform", "win32"), \
             patch.object(support, "_windows_acl_is_private", return_value=True) as query:
            self.assertTrue(support.is_private_file(path))
            query.assert_called_once_with(path)
        with patch.object(support.sys, "platform", "win32"), \
             patch.object(support, "_windows_acl_is_private", return_value=False):
            self.assertFalse(support.is_private_file(path))

    def test_windows_private_output_hardens_empty_file_and_verifies_acl(self):
        path=self.root/"new-private.json"
        path.touch()
        with patch.object(support.sys,"platform","win32"), \
             patch.object(support,"_run_windows_acl_script",return_value={"hardened":True}) as harden, \
             patch.object(support,"is_private_file",return_value=True) as verify, \
             patch.object(support.os,"fchmod",side_effect=AssertionError("Unix fchmod must not run on Windows"),create=True):
            support.prepare_private_output(path)
        harden.assert_called_once_with(path,support._ACL_HARDEN_SCRIPT)
        verify.assert_called_once_with(path)
        self.assertIn("SetAccessRuleProtection($true, $false)",support._ACL_HARDEN_SCRIPT)
        self.assertIn("FileSecurity",support._ACL_HARDEN_SCRIPT)
        self.assertIn("(Get-Item -LiteralPath $path).SetAccessControl($acl)",support._ACL_HARDEN_SCRIPT)

    @unittest.skipUnless(os.name == "nt", "Requires a real Windows ACL")
    def test_real_windows_private_output_and_rejects_everyone_acl(self):
        path = self.root / "synthetic-empty-file"
        path.touch()
        support.prepare_private_output(path)
        self.assertTrue(support.is_private_file(path))
        # This is an empty synthetic test file, not a user's credential.
        broaden = r"""
$ErrorActionPreference = 'Stop'
try {
    $path = $env:LOCAL_MONITOR_ACL_CHECK_FILE
    $acl = New-Object System.Security.AccessControl.FileSecurity
    $acl.SetAccessRuleProtection($true, $false)
    $current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $everyone = New-Object System.Security.Principal.SecurityIdentifier('S-1-1-0')
    $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
        $current, [System.Security.AccessControl.FileSystemRights]::FullControl,
        [System.Security.AccessControl.AccessControlType]::Allow))
    $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
        $everyone, [System.Security.AccessControl.FileSystemRights]::Read,
        [System.Security.AccessControl.AccessControlType]::Allow))
    (Get-Item -LiteralPath $path).SetAccessControl($acl)
    @{ changed = $true } | ConvertTo-Json -Compress
} catch { exit 1 }
"""
        self.assertEqual(support._run_windows_acl_script(path, broaden), {"changed": True})
        self.assertFalse(support.is_private_file(path))

    def test_windows_private_output_rejects_failed_hardening_or_failed_readback(self):
        path=self.root/"new-private.json"
        path.touch()
        for harden,verified in ((None,True),({"hardened":True},False)):
            with self.subTest(harden=harden,verified=verified), patch.object(support.sys,"platform","win32"), \
                 patch.object(support,"_run_windows_acl_script",return_value=harden), \
                 patch.object(support,"is_private_file",return_value=verified):
                with self.assertRaises(PermissionError):support.prepare_private_output(path)
        path.write_text("already contains data")
        with self.assertRaises(PermissionError):support.prepare_private_output(path)

    def test_windows_nonblocking_lock_conflict_maps_to_blockingioerror(self):
        path = self.root / "run.lock"
        api = SimpleNamespace(LK_NBLCK=2, locking=lambda *_: (_ for _ in ()).throw(OSError(errno.EACCES, "locked")))
        with path.open("a+") as handle, patch.object(support.sys, "platform", "win32"), \
             patch.dict(sys.modules, {"msvcrt": api}):
            with self.assertRaises(BlockingIOError):
                support.acquire_file_lock(handle, blocking=False)
            self.assertEqual(handle.tell(), 0)

    @unittest.skipIf(os.name == "nt", "This is an actual Unix-process/flock test, not a Windows validation.")
    def test_two_real_unix_processes_exclude_then_release_on_handle_close(self):
        lock = self.root / "run.lock"
        script = """
import sys
from platform_support import acquire_file_lock
with open(sys.argv[1], 'a+') as handle:
    if sys.argv[2] == 'owner':
        acquire_file_lock(handle, blocking=False)
        print('owner-ready', flush=True)
        sys.stdin.readline()
    else:
        try:
            acquire_file_lock(handle, blocking=False)
        except BlockingIOError:
            print('blocked', flush=True)
        else:
            print('incorrectly-acquired', flush=True)
            sys.exit(3)
        sys.stdin.readline()
        print('waiting', flush=True)
        acquire_file_lock(handle)
        print('acquired', flush=True)
"""
        cwd = Path(support.__file__).parent
        processes = []

        def launch(role):
            process = subprocess.Popen([sys.executable, "-c", script, str(lock), role], cwd=cwd,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            processes.append(process)
            return process

        def line(process):
            ready, _, _ = select.select([process.stdout], [], [], 5)
            self.assertTrue(ready, "Child process did not report lock state.")
            return process.stdout.readline().strip()

        try:
            owner = launch("owner")
            self.assertEqual(line(owner), "owner-ready")
            contender = launch("contender")
            self.assertEqual(line(contender), "blocked")
            contender.stdin.write("retry\n")
            contender.stdin.flush()
            self.assertEqual(line(contender), "waiting")
            ready, _, _ = select.select([contender.stdout], [], [], 0.1)
            self.assertFalse(ready, "Blocking acquisition succeeded while the owner held the file.")
            owner.communicate(input="release\n", timeout=5)
            output, error = contender.communicate(timeout=5)
            self.assertEqual(output.strip(), "acquired", error)
            self.assertEqual((owner.returncode, contender.returncode), (0, 0))
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream and not stream.closed:
                        stream.close()

if __name__ == "__main__":
    unittest.main()
