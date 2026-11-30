"""Private browser sessions and atomic local cookie storage.

Values enter only over stdin and are never printed.  The containing runtime's
state directory must already exist and be private.  The Windows ACL path uses
the existing runtime hardening helper and independently verifies its result.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import time

from setup_support import private_write

ROOT = Path(__file__).resolve().parent
# The collector explicitly consumes these four names.  Do not persist the rest
# of a logged-in browser's unrelated cookies. Live platform requirements may
# change and must be verified rather than inferred from a synthetic login test.
COOKIE_NAMES = frozenset(("sessionid", "msToken", "UIFID", "UIFID_TEMP"))

_WINDOWS_DIR_HARDEN = r"""
$ErrorActionPreference = 'Stop'
try {
    $path = $env:LOCAL_MONITOR_ACL_CHECK_FILE
    # Construct a new DACL rather than writing back the full security
    # descriptor. Set-Acl can attempt to write owner/group information and
    # require privileges a normal user does not have.
    $acl = New-Object System.Security.AccessControl.DirectorySecurity
    $current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
    $system = New-Object System.Security.Principal.SecurityIdentifier('S-1-5-18')
    $acl.SetAccessRuleProtection($true, $false)
    $rights = [System.Security.AccessControl.FileSystemRights]::FullControl
    $inherit = [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
    $propagate = [System.Security.AccessControl.PropagationFlags]::None
    $allow = [System.Security.AccessControl.AccessControlType]::Allow
    $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($current, $rights, $inherit, $propagate, $allow))
    $acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($system, $rights, $inherit, $propagate, $allow))
    (Get-Item -LiteralPath $path).SetAccessControl($acl)
    @{ hardened = $true } | ConvertTo-Json -Compress
} catch { @{ hardened = $false } | ConvertTo-Json -Compress; exit 1 }
"""

_WINDOWS_DIR_VERIFY = r"""
$ErrorActionPreference = 'Stop'
try {
    $acl = Get-Acl -LiteralPath $env:LOCAL_MONITOR_ACL_CHECK_FILE
    $sidType = [System.Security.Principal.SecurityIdentifier]
    $current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $system = 'S-1-5-18'
    $allowed = @($current, $system)
    $owner = $acl.GetOwner($sidType).Value
    $ok = $acl.AreAccessRulesProtected -and ($allowed -contains $owner)
    $seen = @()
    foreach ($rule in @($acl.GetAccessRules($true, $true, $sidType))) {
        if ($rule.AccessControlType -eq [System.Security.AccessControl.AccessControlType]::Allow) {
            $sid = $rule.IdentityReference.Value
            if ($allowed -notcontains $sid) { $ok = $false }
            $required = [System.Security.AccessControl.InheritanceFlags]::ContainerInherit -bor [System.Security.AccessControl.InheritanceFlags]::ObjectInherit
            if (($rule.InheritanceFlags -band $required) -ne $required) { $ok = $false }
            $seen += $sid
        }
    }
    if (($seen -notcontains $current) -or ($seen -notcontains $system)) { $ok = $false }
    @{ private = [bool]$ok } | ConvertTo-Json -Compress
} catch { @{ private = $false } | ConvertTo-Json -Compress; exit 1 }
"""


def _private_dir(path: Path) -> Path:
    if path.is_symlink() or not path.is_dir():
        raise PermissionError("Private state directory is missing or unsafe.")
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        raise PermissionError("Private state directory must not be a reparse point.")
    if sys.platform == "win32":
        from platform_support import _windows_acl_is_private
        if not _windows_acl_is_private(path):
            raise PermissionError("Private state directory ACL is not verified.")
    elif info.st_mode & 0o077:
        raise PermissionError("Private state directory permissions are too broad.")
    return path.resolve()


def private_state_dir() -> Path:
    path = Path(os.environ.get("LOCAL_CONTENT_MONITOR_STATE_DIR", str(ROOT / "state"))).expanduser()
    return _private_dir(path)


def _destination(path: Path) -> Path:
    parent = _private_dir(path.parent)
    target = parent / path.name
    if target.is_symlink() or (target.exists() and not target.is_file()):
        raise PermissionError("Cookie destination is unsafe.")
    if target.exists():
        info = target.lstat()
        if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            raise PermissionError("Cookie destination is a reparse point.")
    return target


def _harden_session(path: Path) -> None:
    if (path.is_symlink() or not path.is_dir() or
        getattr(path.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
        raise PermissionError("Temporary session directory is unsafe.")
    if sys.platform == "win32":
        from platform_support import _run_windows_acl_script
        hardened = _run_windows_acl_script(path, _WINDOWS_DIR_HARDEN)
        verified = _run_windows_acl_script(path, _WINDOWS_DIR_VERIFY)
        if (not isinstance(hardened, dict) or hardened.get("hardened") is not True or
            not isinstance(verified, dict) or verified.get("private") is not True):
            raise PermissionError("Temporary session ACL is not verified.")
    else:
        path.chmod(0o700)
        if path.stat().st_mode & 0o077:
            raise PermissionError("Temporary session permissions are too broad.")


def prepare_private_directory(path: Path | str) -> Path:
    """Protect a newly created empty directory, then independently verify it.

    This is intended for installer-created runtime/state directories and does
    not modify arbitrary pre-existing user data or repair existing ACLs.
    """
    path = Path(path)
    if (path.is_symlink() or not path.is_dir() or
        getattr(path.lstat(), "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400) or
        any(path.iterdir())):
        raise PermissionError("Private directory must be new, empty, and non-symlinked.")
    _harden_session(path)
    return _private_dir(path)


def prepare() -> Path:
    from douyin_access import AccessState
    from platform_support import douyin_cookie_lock
    state = private_state_dir()
    cookie = state / 'douyin_cookie.txt'
    session = Path(tempfile.mkdtemp(prefix=".douyin-login-", dir=state))
    try:
        _harden_session(session)
        with douyin_cookie_lock(cookie):
            access = AccessState.load(cookie)
            AccessState(manual=session.name, retry_at=access.retry_at).save(cookie)
    except Exception:
        shutil.rmtree(session, ignore_errors=True)
        raise
    return session


def _session(path: str) -> Path:
    if not isinstance(path, str) or not path:
        raise ValueError("Temporary session is missing.")
    session = Path(path)
    state = private_state_dir()
    if (not session.is_absolute() or session.is_symlink() or not session.is_dir() or
        session.parent.resolve() != state or not re.fullmatch(r"\.douyin-login-[A-Za-z0-9_-]+", session.name)):
        raise ValueError("Temporary session is invalid.")
    return session


def _valid_cookie_value(value) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= 8192 and value.isascii()
            and all(33 <= ord(char) <= 126 and char != ';' for char in value))


def confirmed_cookie_available(path: Path) -> bool:
    """Check saved credentials and the manual gate without changing a rate deadline."""
    from douyin_access import AccessState
    from platform_support import douyin_cookie_lock, is_private_file
    try:
        with douyin_cookie_lock(path):
            if AccessState.load(path).manual or not is_private_file(path):
                return False
            with path.open('rb') as stream:
                raw = stream.read(32769)
            if len(raw) > 32768:
                return False
            names = set()
            for part in raw.decode('ascii').split(';'):
                name, _, value = part.lstrip(' ').partition('=')
                if name not in COOKIE_NAMES or name in names or not _valid_cookie_value(value):
                    return False
                names.add(name)
            return 'sessionid' in names
    except (OSError, ValueError):
        return False


def cookie_header(cookies, *, now=None) -> str:
    """Select only account/session cookies scoped to the official host."""
    if not isinstance(cookies, list) or len(cookies) > 500:
        raise ValueError("Browser cookie result is invalid.")
    now = time.time() if now is None else now
    selected = {}
    for item in cookies:
        if not isinstance(item, dict):
            continue
        name, value, domain = item.get("name"), item.get("value"), item.get("domain")
        if name not in COOKIE_NAMES or not isinstance(domain, str):
            continue
        if domain.lower().lstrip(".") not in ("douyin.com", "www.douyin.com"):
            continue
        cookie_path = item.get("path", "/")
        request_path = "/aweme/v1/web/aweme/post/"
        if (not isinstance(cookie_path, str) or not cookie_path.startswith("/") or
            not (cookie_path == "/" or request_path == cookie_path or
                 request_path.startswith(cookie_path.rstrip("/") + "/"))):
            continue
        if not _valid_cookie_value(value):
            raise ValueError("Browser cookie value is invalid.")
        expires = item.get("expires")
        if isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires > 0 and expires <= now:
            continue
        if name in selected and selected[name] != value:
            raise ValueError("Ambiguous duplicate browser cookie.")
        selected[name] = value
    if not selected.get("sessionid"):
        raise ValueError("No active Douyin session was found.")
    header = "; ".join(f"{name}={selected[name]}" for name in sorted(selected))
    if len(header) > 32768:
        raise ValueError("Browser cookie header is too large.")
    return header


def commit(session_path: str, cookies) -> None:
    from douyin_access import AccessState
    session = _session(session_path)
    header = cookie_header(cookies)
    target = _destination(private_state_dir() / "douyin_cookie.txt")
    from platform_support import douyin_cookie_lock
    with douyin_cookie_lock(target):
        access = AccessState.load(target)
        if access.manual != session.name:
            raise ValueError("A newer login attempt superseded this session.")
        private_write(_destination(target), header)
        AccessState(retry_at=access.retry_at).save(target)


def commit_ths(value) -> None:
    if (not isinstance(value, str) or not value or len(value) > 8192 or
        any(ord(c) < 33 or ord(c) == 127 or c == ";" for c in value)):
        raise ValueError("Tonghuashun cookie value is invalid.")
    explicit = os.environ.get("LOCAL_MONITOR_THS_COOKIE_FILE", "").strip()
    target = Path(explicit).expanduser() if explicit else private_state_dir() / "ths_cookie.txt"
    private_write(_destination(target), "v=" + value)


def cleanup(session_path: str) -> None:
    shutil.rmtree(_session(session_path))


def main() -> int:
    try:
        if len(sys.argv) != 2 or sys.argv[1] not in ("prepare", "commit", "cleanup", "commit_ths"):
            raise ValueError("Unsupported operation.")
        action = sys.argv[1]
        if action == "prepare":
            print(json.dumps({"session": str(prepare())}))
        else:
            raw = sys.stdin.buffer.read(131073)
            if len(raw) > 131072:
                raise ValueError("Input too large.")
            value = json.loads(raw)
            if not isinstance(value, dict):
                raise ValueError("Input must be an object.")
            if action == "commit":
                commit(value.get("session"), value.get("cookies"))
            elif action == "commit_ths":
                commit_ths(value.get("value"))
            else:
                cleanup(value.get("session"))
            print(json.dumps({"ok": True}))
    except (OSError, ValueError, TypeError, RuntimeError):
        # Never print exception details: they could contain credentials.
        print("Private login operation failed; no credentials were displayed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
