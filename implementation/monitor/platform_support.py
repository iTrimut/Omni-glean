"""Small OS adapters for file locks, private configuration, and Desktop paths.

Locks belong to the open handle and are released when the caller closes it.
Windows ACL checks read metadata only and fail closed without a working check.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import errno
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO


def configure_console() -> None:
    """Keep the console encoding; escape characters it cannot represent."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            try:
                reconfigure(errors='backslashreplace')
            except (OSError, ValueError):
                pass


def console_json(value, *, indent=None) -> str:
    """Keep JSON parseable when a legacy console cannot encode its text."""
    text = json.dumps(value, ensure_ascii=False, indent=indent)
    encoding = getattr(sys.stdout, 'encoding', None)
    try:
        if encoding:
            text.encode(encoding, errors='strict')
    except (UnicodeEncodeError, LookupError):
        return json.dumps(value, ensure_ascii=True, indent=indent)
    return text


@contextmanager
def douyin_cookie_lock(path: Path | str):
    """Serialize requests, access restrictions and session replacement for one cookie file."""
    path = Path(path)
    lock_path = path.with_name(path.name + '.lock')
    if not path.parent.is_dir() or path.is_symlink() or lock_path.is_symlink():
        raise PermissionError('Cookie storage is unavailable or unsafe.')
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        current, opened = lock_path.lstat(), os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or
            (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino) or
            getattr(current, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
            raise PermissionError('Cookie lock is unsafe.')
        with os.fdopen(fd, 'a+', encoding='utf-8') as handle:
            fd = -1
            acquire_file_lock(handle)
            yield
    finally:
        if fd != -1:
            os.close(fd)


def acquire_file_lock(handle: IO, blocking: bool = True) -> None:
    """Acquire an exclusive lock; closing the handle releases it on either OS."""
    if sys.platform != "win32":
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        return

    import msvcrt

    # CRT byte locks use the current offset. All our lock files are writable,
    # but an initially empty lock file needs a byte to lock consistently.
    handle.flush()
    position = handle.tell()
    if os.fstat(handle.fileno()).st_size == 0:
        os.write(handle.fileno(), b"\0")
    handle.seek(0)
    try:
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                conflict = exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, "winerror", None) in (32, 33, 36)
                if not conflict:
                    raise
                if not blocking:
                    raise BlockingIOError(errno.EAGAIN, "The file lock is already held.") from None
                time.sleep(0.05)
    finally:
        handle.seek(position)


def _windows_known_desktop() -> str | None:
    """Use FOLDERID_Desktop so redirected/OneDrive Desktops are respected."""
    try:
        import ctypes
        import uuid

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                        ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]

        folder = GUID.from_buffer_copy(uuid.UUID("B4BFCC3A-DB2C-424C-B029-7FE99A87C641").bytes_le)
        shell = ctypes.WinDLL("shell32", use_last_error=True)
        ole = ctypes.WinDLL("ole32", use_last_error=True)
        query = shell.SHGetKnownFolderPath
        query.argtypes = [ctypes.POINTER(GUID), ctypes.c_uint32, ctypes.c_void_p,
                          ctypes.POINTER(ctypes.c_wchar_p)]
        query.restype = ctypes.c_int32
        free = ole.CoTaskMemFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = None
        result = ctypes.c_wchar_p()
        try:
            code = query(ctypes.byref(folder), 0, None, ctypes.byref(result))
            return result.value if code == 0 and result.value else None
        finally:
            if result:
                free(ctypes.cast(result, ctypes.c_void_p))
    except (AttributeError, OSError, ValueError):
        return None


def get_desktop_dir() -> Path:
    if sys.platform == "win32":
        known = _windows_known_desktop()
        if known:
            return Path(known)
        profile = os.environ.get("USERPROFILE", "").strip()
        if profile:
            return Path(profile) / "Desktop"
    return Path.home() / "Desktop"


_ACL_CHECK_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
try {
    $path = $env:LOCAL_MONITOR_ACL_CHECK_FILE
    if ([string]::IsNullOrWhiteSpace($path)) { throw 'Missing path' }
    $acl = Get-Acl -LiteralPath $path
    $sidType = [System.Security.Principal.SecurityIdentifier]
    $current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $trusted = @($current, 'S-1-5-18', 'S-1-5-32-544')
    $owner = $acl.GetOwner($sidType).Value
    $private = $trusted -contains $owner
    $allowCount = 0
    foreach ($rule in $acl.GetAccessRules($true, $true, $sidType)) {
        if ($rule.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Allow) {
            $allowCount++
            if ($trusted -notcontains $rule.IdentityReference.Value) { $private = $false }
        }
    }
    if ($allowCount -eq 0) { $private = $false }
    @{ private = [bool]$private } | ConvertTo-Json -Compress
} catch {
    @{ private = $false } | ConvertTo-Json -Compress
    exit 1
}
"""

_ACL_HARDEN_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
try {
    $path = $env:LOCAL_MONITOR_ACL_CHECK_FILE
    if ([string]::IsNullOrWhiteSpace($path)) { throw 'Missing path' }
    # Persist only a freshly built DACL; writing the full security descriptor
    # can also request owner/group privileges unavailable to ordinary users.
    $acl = New-Object System.Security.AccessControl.FileSecurity
    $current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $system = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-18')
    $acl.SetAccessRuleProtection($true, $false)
    $rights = [System.Security.AccessControl.FileSystemRights]::FullControl
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($current, $rights, $allow))
    $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($system, $rights, $allow))
    (Get-Item -LiteralPath $path).SetAccessControl($acl)
    @{ hardened = $true } | ConvertTo-Json -Compress
} catch {
    @{ hardened = $false } | ConvertTo-Json -Compress
    exit 1
}
"""


def _powershell_executable() -> Path | None:
    # Avoid accepting a shadowed powershell.exe from an arbitrary PATH folder.
    candidates = [Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"]
    if os.environ.get("ProgramFiles"):
        candidates.append(Path(os.environ["ProgramFiles"]) / "PowerShell/7/pwsh.exe")
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _run_windows_acl_script(path: Path, script: str) -> dict | None:
    executable = _powershell_executable()
    if executable is None:
        return None
    command = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    environment = os.environ.copy()
    try:
        environment["LOCAL_MONITOR_ACL_CHECK_FILE"] = str(path.resolve())
        result = subprocess.run(
            [str(executable), "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
            capture_output=True, text=True, timeout=10, check=False, env=environment,
        )
        if result.returncode != 0 or len(result.stdout) > 4096:
            return None
        value = json.loads(result.stdout.lstrip("\ufeff"))
        return value if isinstance(value, dict) else None
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError, RuntimeError):
        return None


def _windows_acl_is_private(path: Path) -> bool:
    result = _run_windows_acl_script(path, _ACL_CHECK_SCRIPT)
    return isinstance(result, dict) and result.get("private") is True


def prepare_private_output(path: Path | str, *, fd: int | None = None) -> None:
    """Restrict and verify a newly created empty file before writing its data.

    Windows receives an explicit protected DACL allowing only this user and
    SYSTEM, followed by an independent ACL read-back. No file contents are
    passed through PowerShell. This is not a blanket permission-repair tool.
    """
    path = Path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size != 0:
        raise PermissionError("Private output must be a new empty regular file.")
    if fd is not None and (os.fstat(fd).st_dev, os.fstat(fd).st_ino) != (info.st_dev, info.st_ino):
        raise PermissionError("Private output handle and path do not match.")
    if sys.platform == "win32":
        if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise PermissionError("Private output must not be a reparse point.")
        result = _run_windows_acl_script(path, _ACL_HARDEN_SCRIPT)
        if not isinstance(result, dict) or result.get("hardened") is not True:
            raise PermissionError("Could not restrict private output ACL.")
    elif fd is not None:
        os.fchmod(fd, 0o600)
    else:
        path.chmod(0o600)
    if not is_private_file(path):
        raise PermissionError("Private output permission verification failed.")


def is_private_file(path: Path | str) -> bool:
    """Require a regular nonlink file and OS-appropriate confidential access."""
    path = Path(path)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return False
        if sys.platform == "win32":
            if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
                return False
            return _windows_acl_is_private(path)
        return not bool(info.st_mode & 0o077)
    except OSError:
        return False


# The login helper also writes diagnostics. Only these fixed messages may be
# forwarded to the terminal while the browser is open.
_LOGIN_PROGRESS = frozenset((
    '页面加载较慢，请在已打开的抖音窗口继续完成登录。',
    '未能自动置前，请切换到独立浏览器窗口完成登录。',
    '请本人完成抖音官方验证。确认已登录且无风险提示后，在此终端输入 SAVE 并回车；如有风险提示，请输入取消或关闭登录窗口。',
    '请在本机交互终端运行抖音登录，才能由本人确认保存。',
))


def run_douyin_login(node: str, script: Path, env: dict):
    """Inherit the real terminal input and expose only allowlisted progress."""
    command = [node, str(script)]
    with subprocess.Popen(command, cwd=script.parent, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding='utf-8', errors='replace') as child:
        diagnostic = ''
        watchdog = threading.Timer(750, child.kill)
        watchdog.daemon = True
        watchdog.start()
        try:
            for line in child.stdout:
                message = line.rstrip('\r\n')
                if message in _LOGIN_PROGRESS:
                    print(message, file=sys.stderr, flush=True)
                elif message.startswith('YEREN_LOGIN_STATUS ') and len(message) <= 1024:
                    diagnostic = message
            return subprocess.CompletedProcess(command, child.wait(), stdout='', stderr=diagnostic)
        finally:
            watchdog.cancel()
