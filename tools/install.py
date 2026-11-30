#!/usr/bin/env python3
"""Prepare a separate multi-author collector; optionally activate its own task.

By default the task only collects; no message sending is enabled. Explicit
--xtuis reads a token from non-echoing input or a user-selected private file,
stores it privately, and enables forwarding. It does not read unrelated
credentials. The default invocation is a read-only plan; --prepare writes a new
isolated installation; --activate also installs dependencies and registers
and starts a new user-session task. Existing paths and tasks are never overwritten.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import csv
import getpass
from datetime import datetime, timedelta
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import socket
import sqlite3
import subprocess
import stat
import sys
import time
import tempfile
import uuid
import venv
import warnings
import urllib.request
import xml.etree.ElementTree as ET

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / 'implementation' / 'monitor'
PYTHON_FILES = (
    'multi_monitor.py', 'targets.py', 'monitor.py', 'archive_md.py',
    'change_tracking.py', 'douyin_fetch.py', 'ths_fetch.py', 'media_cache.py',
    'platform_support.py', 'evidence_health.py', 'setup_support.py',
    'douyin_signer_apache.py', 'xtuis.py', 'setup_web.py', 'dashboard_server.py',
    'secure_cookie_storage.py', 'douyin_access.py', 'maintain.py', 'export_html.py',
)
OTHER_FILES = ('requirements.txt', 'package.json', 'package-lock.json',
               'refresh_ths_cookie.cjs', 'encrypt_image.cjs', 'setup_douyin_login.cjs',
               'dashboard/index.html', 'dashboard/app.js', 'dashboard/app.css')
XML_NS = 'http://schemas.microsoft.com/windows/2004/02/mit/task'

# Opt-in smoke diagnostics deliberately contain only fixed tokens, never an
# exception message, path, user identifier, or captured child-process output.
_SAFE_DIAG_STAGES = frozenset((
    'activation_recovery_save', 'windows_sid', 'windows_task_query', 'windows_port',
    'windows_xml_collector', 'windows_xml_dashboard', 'windows_xml_write_collector',
    'windows_xml_write_dashboard', 'windows_register_dashboard', 'windows_register_collector',
    'windows_start_dashboard', 'windows_verify_dashboard', 'windows_start_collector',
    'windows_activation',
))
_SAFE_DIAG_ERRORS = frozenset((
    'OSError', 'PermissionError', 'FileNotFoundError', 'FileExistsError',
    'TimeoutExpired', 'CalledProcessError', 'UnicodeDecodeError', 'UnicodeEncodeError',
    'ValueError', 'RuntimeError', 'KeyError', 'TypeError', 'AttributeError',
    'ImportError', 'OverflowError', 'Other',
))

@contextmanager
def _safe_diagnostic(stage: str):
    try:
        yield
    except Exception as exc:
        if os.environ.get('MULTI_AUTHOR_SMOKE_SAFE_DIAGNOSTIC') == '1' and stage in _SAFE_DIAG_STAGES:
            kind = type(exc).__name__
            if kind not in _SAFE_DIAG_ERRORS:
                kind = 'Other'
            try:
                print(f'MULTI_AUTHOR_SMOKE_DIAGNOSTIC {stage} {kind}', file=sys.stderr)
            except (OSError, ValueError):
                pass  # Diagnostics must never replace the original failure.
        raise

RUNNER = '''#!/usr/bin/env python3
"""User-session collector launcher. Forwarding requires explicit setup."""
import json, os, stat, subprocess, sys
from pathlib import Path
from platform_support import is_private_file, prepare_private_output

def private_log(path):
    # Create empty first, then establish private mode/DACL before writing. Existing
    # logs must already be private regular files; never repair an unsafe file.
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, 'O_NOFOLLOW', 0)
    created = False
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        if not is_private_file(path):
            raise PermissionError('An existing log file is not private.')
        fd = os.open(path, flags)
    try:
        if created:
            prepare_private_output(path, fd=fd)
        else:
            st = os.fstat(fd)
            current = path.lstat()
            if (not stat.S_ISREG(st.st_mode) or
                (st.st_dev, st.st_ino) != (current.st_dev, current.st_ino) or
                not is_private_file(path)):
                raise PermissionError('An existing log file is unsafe.')
        return os.fdopen(fd, 'a', encoding='utf-8')
    except BaseException:
        os.close(fd)
        raise

root = Path(__file__).resolve().parent
settings = json.loads((root / 'collector-settings.json').read_text(encoding='utf-8'))
env = os.environ.copy()
env['LOCAL_MONITOR_TARGETS_FILE'] = str(root / 'targets.json')
env['LOCAL_CONTENT_MONITOR_STATE_DIR'] = str(root / 'state')
env['LOCAL_CONTENT_MONITOR_ARCHIVE_DIR'] = settings['archive_dir']
# Scheduled Windows tasks use pythonw.exe to avoid a console, but the Node
# cookie helpers exchange private values with Python over stdin/stdout.
# Use the sibling console interpreter for helpers so standard streams exist.
helper_python = Path(sys.executable)
if sys.platform == 'win32' and helper_python.name.lower() == 'pythonw.exe':
    helper_python = helper_python.with_name('python.exe')
    if not helper_python.is_file():
        raise RuntimeError('The virtual environment console Python is unavailable.')
env['LOCAL_MONITOR_PYTHON_PATH'] = str(helper_python)
# Never reuse an unrelated installation's cookies through legacy HOME fallback.
env['LOCAL_MONITOR_THS_COOKIE_FILE'] = str(root / 'state' / 'ths_cookie.txt')
env['LOCAL_MONITOR_DOUYIN_COOKIE_FILE'] = str(root / 'state' / 'douyin_cookie.txt')
env['LOCAL_MONITOR_THS_BROWSER_REFRESH'] = '1' if settings.get('auto_refresh_ths') else '0'
if settings.get('node_path'):
    env['LOCAL_MONITOR_NODE_PATH'] = settings['node_path']
    env['PATH'] = os.pathsep.join([str(Path(settings['node_path']).parent), env.get('PATH', '')])
if settings.get('browser_path'):
    env['LOCAL_MONITOR_CHROME_PATH'] = settings['browser_path']
env['PYTHONUNBUFFERED'] = '1'
env['PYTHONUTF8'] = '1'
logs = root / 'state' / 'logs'
logs.mkdir(parents=True, exist_ok=True, mode=0o700)
with private_log(logs / 'collector.log') as output, private_log(logs / 'collector-error.log') as errors:
    # The channel is read by multi_monitor only after it owns run.lock;
    # maintenance can then stop sending without a stale runner decision.
    command = [sys.executable, str(root / 'multi_monitor.py'), '--quiet',
               '--installed-settings', str(root / 'collector-settings.json')]
    result = subprocess.run(command, cwd=root, env=env, stdout=output, stderr=errors)
raise SystemExit(result.returncode)
'''


def platform_name() -> str:
    if sys.platform == 'darwin':
        return 'macos'
    if sys.platform == 'win32':
        return 'windows'
    return 'unsupported'


def _target_validator():
    # Use the exact validator used by the collector, not a second divergent schema.
    spec = importlib.util.spec_from_file_location('_collector_targets', SOURCE / 'targets.py')
    if spec is None or spec.loader is None:
        raise ValueError('Target validator is unavailable.')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_targets(path: Path) -> list[dict]:
    return _target_validator().load_targets(path)


def normalize_authors(values: list[str]) -> list[dict]:
    items = []
    for value in values:
        platform, separator, account = value.partition('=')
        if not separator or not platform or not account:
            raise ValueError('Each --author must use platform=account_id_or_profile_url.')
        items.append({'platform': platform, 'account_id': account})
    return _target_validator().normalize_targets(items)


def job_label(target: Path | str, role: str = 'collector') -> str:
    if role not in ('collector', 'dashboard'):
        raise ValueError('Unknown task role.')
    digest = hashlib.sha256(str(target).encode('utf-8')).hexdigest()[:16]
    return 'local.multi-author-monitor.' + digest + ('.dashboard' if role == 'dashboard' else '')


def available_dashboard_port(port: int) -> int:
    """Check only loopback; port zero asks the OS for an available port."""
    if not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError('Dashboard port must be between 0 and 65535.')
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(('127.0.0.1', port))
            return int(server.getsockname()[1])
    except OSError:
        raise ValueError('The requested loopback dashboard port is unavailable.') from None


def wait_for_dashboard(port: int, *, seconds: float = 10) -> bool:
    """Check the locally served page without using external proxies."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + seconds
    while True:
        try:
            with opener.open(f'http://127.0.0.1:{port}/', timeout=1) as response:
                if response.status == 200 and b'<html' in response.read(2048).lower():
                    return True
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))


def validate_target_paths(target: Path, archive: Path, *, resume: bool = False) -> tuple[Path, Path]:
    target = target.expanduser().absolute()
    archive = archive.expanduser().absolute()
    if resume and (target.is_symlink() or not target.is_dir()):
        raise ValueError('Resume requires the original regular installation directory.')
    if not resume and (target.exists() or target.is_symlink()):
        raise ValueError('Target directory already exists; refusing to overwrite it.')
    if not target.parent.is_dir():
        raise ValueError('Target parent directory must already exist.')
    if archive.is_symlink():
        raise ValueError('Archive directory cannot be a symbolic link.')
    if archive.exists():
        info = archive.lstat()
        if not archive.is_dir() or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            raise ValueError('Archive path must be a regular directory without reparse points.')
    canonical_target, canonical_archive = target.resolve(), archive.resolve()
    if (canonical_target == canonical_archive or canonical_target in canonical_archive.parents or
        canonical_archive in canonical_target.parents):
        raise ValueError('Runtime and archive directories must not contain one another.')
    return target, archive


def _files_in(directory: Path) -> list[Path]:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('Required code directory is unavailable.')
    files = []
    for path in sorted(directory.rglob('*')):
        if path.is_symlink():
            raise ValueError('Symbolic links are not allowed in shipped code.')
        if path.is_file() and '__pycache__' not in path.parts:
            if path.suffix in ('.py', '.js', '.cjs', '.html', '.css', '.txt', '.md') or path.name.upper().startswith(('LICENSE', 'NOTICE')):
                files.append(path)
    if not files:
        raise ValueError('Required code directory is empty.')
    return files


def source_files() -> list[Path]:
    files = []
    for name in PYTHON_FILES + OTHER_FILES:
        path = SOURCE / name
        if path.is_symlink() or not path.is_file():
            raise ValueError('Required collector code is unavailable: ' + name)
        files.append(path)
    # Apache-licensed signer dependencies only: never copy the historical vendor
    # signer, user state, test fixtures, logs, cookies, or installed node_modules.
    files.extend(_files_in(SOURCE / 'dtk'))
    return files


def _write_private(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open('xb') as stream:
        if os.name != 'nt':
            os.fchmod(stream.fileno(), 0o600)
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())



def protect_new_directory(path: Path) -> None:
    """Protect a newly created empty directory before any data is written.

    On Windows the helper installs and independently verifies a private,
    inheritable user/SYSTEM DACL. On POSIX it applies and checks mode 0700.
    """
    spec = importlib.util.spec_from_file_location('_installer_secure_storage', SOURCE / 'secure_cookie_storage.py')
    if spec is None or spec.loader is None:
        raise PermissionError('Private-directory protection is unavailable.')
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SOURCE))
    try:
        spec.loader.exec_module(module)
        module.prepare_private_directory(path)
    finally:
        sys.path.remove(str(SOURCE))

def prepare_files(target: Path, archive: Path, targets: list[dict], files: list[Path], *, channel: str = 'none', node_path: str | None = None, browser_path: str | None = None, auto_refresh_ths: bool = True, dashboard_port: int = 0) -> None:
    if channel not in ('none', 'xtuis'):
        raise ValueError('Unsupported forwarding channel.')
    target.mkdir(mode=0o700)  # atomic failure if target already exists
    protect_new_directory(target)
    state = target / 'state'
    state.mkdir(mode=0o700)
    protect_new_directory(state)
    for source in files:
        relative = source.relative_to(SOURCE)
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        shutil.copyfile(source, destination)
        if os.name != 'nt':
            destination.chmod(0o600)
    _write_private(target / 'targets.json', (json.dumps(targets, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    settings = {'archive_dir': str(archive), 'channel': channel, 'interval_seconds': 300,
                'node_path': node_path or '', 'browser_path': browser_path or '',
                'auto_refresh_ths': auto_refresh_ths, 'dashboard_port': dashboard_port}
    _write_private(target / 'collector-settings.json', (json.dumps(settings, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
    _write_private(target / 'run_collector.py', RUNNER.encode('utf-8'))
    _write_private(target / 'LICENSE', (REPO / 'LICENSE').read_bytes())


def _regular_within(root: Path, relative: Path) -> Path:
    """Reject symbolic links/reparse points in immutable installed code paths."""
    current = root
    for component in relative.parts:
        if component in ('', '.', '..'):
            raise ValueError('Recovery encountered an unsafe installed path.')
        current = current / component
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            raise ValueError('Recovery encountered a linked installed path.')
    if not current.is_file():
        raise ValueError('Recovery requires intact installed files.')
    return current


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def _tree_digest(path: Path, *, venv_tree: bool = False) -> str | None:
    """Hash a dependency tree without following links into unrelated files."""
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_dir():
        raise ValueError('A recovery dependency directory is unsafe.')
    tree = path.resolve(strict=True)
    digest = hashlib.sha256()
    for base, dirs, names in os.walk(path, followlinks=False):
        dirs.sort(); names.sort()
        for name in list(dirs) + names:
            item = Path(base) / name
            info = item.lstat()
            relative = item.relative_to(path).as_posix()
            if '\n' in relative or '\r' in relative:
                raise ValueError('A recovery dependency path is unsafe.')
            link = stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))
            if link:
                if not item.is_symlink():
                    raise ValueError('A recovery dependency reparse point is unsafe.')
                resolved = item.resolve(strict=True)
                allowed_python = (venv_tree and item.parent.name in ('bin', 'Scripts') and
                                  re.fullmatch(r'python(?:w|\d+(?:\.\d+)*)?(?:\.exe)?', item.name, re.I) and
                                  resolved == Path(sys.executable).resolve(strict=True))
                if not allowed_python and not resolved.is_relative_to(tree):
                    raise ValueError('A recovery dependency link escapes its directory.')
                detail = 'L:' + os.readlink(item)
                if allowed_python:
                    detail += ':' + _hash_file(resolved)
                if name in dirs:
                    dirs.remove(name)
            elif stat.S_ISREG(info.st_mode):
                detail = 'F:' + _hash_file(item)
            elif stat.S_ISDIR(info.st_mode):
                detail = 'D'
            else:
                raise ValueError('A recovery dependency contains an unsupported file.')
            digest.update((relative + '\0' + detail + '\n').encode('utf-8'))
    return digest.hexdigest()


def _recovery_snapshot(target: Path, files: list[Path]) -> dict:
    installed = {}
    for source in files:
        relative = source.relative_to(SOURCE)
        actual = _regular_within(target, relative)
        if _hash_file(actual) != _hash_file(source):
            raise ValueError('Installed code differs from the supplied package.')
        installed[relative.as_posix()] = _hash_file(actual)
    for name in ('targets.json', 'collector-settings.json', 'run_collector.py', 'LICENSE'):
        installed[name] = _hash_file(_regular_within(target, Path(name)))
    settings = json.loads((target / 'collector-settings.json').read_text(encoding='utf-8'))
    token_hash = None
    if isinstance(settings, dict) and settings.get('channel') == 'xtuis':
        _private_recovery_directories(target, include_runtime=True)
        token_path = _regular_within(target, Path('runtime/xtuis.json'))
        if not _load_runtime_support(SOURCE).is_private_file(token_path):
            raise ValueError('The existing private WeChat configuration is unavailable.')
        token_hash = _hash_file(token_path)
    venv_hash = _tree_digest(target / '.venv', venv_tree=True)
    if venv_hash is None:
        raise ValueError('The virtual environment is incomplete; use a new directory.')
    return {'files': installed, 'venv': venv_hash, 'token': token_hash,
            'node_modules': _tree_digest(target / 'node_modules')}


def _private_recovery_directories(target: Path, *, include_runtime: bool = False) -> None:
    spec = importlib.util.spec_from_file_location('_recovery_secure_storage', SOURCE / 'secure_cookie_storage.py')
    if spec is None or spec.loader is None:
        raise ValueError('Recovery privacy verification is unavailable.')
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SOURCE))
    try:
        spec.loader.exec_module(module)
        root = module._private_dir(target)
        if module._private_dir(target / 'state').parent != root:
            raise ValueError('Recovery state directory escapes the installation.')
        if include_runtime and module._private_dir(target / 'runtime').parent != root:
            raise ValueError('Recovery token directory escapes the installation.')
    finally:
        sys.path.remove(str(SOURCE))


def _save_recovery(target: Path, files: list[Path], *, stage: str) -> None:
    if stage not in ('prepared', 'dependencies_ready', 'login_cleanup_pending', 'activated'):
        raise ValueError('Invalid recovery stage.')
    _private_recovery_directories(target)
    marker = target / 'state' / 'install-recovery.json'
    support = _load_runtime_support(SOURCE)
    if marker.is_symlink() or (marker.exists() and not support.is_private_file(marker)):
        raise ValueError('Recovery marker is not private.')
    data = {'version': 1, 'root': str(target.resolve()), 'stage': stage,
            'snapshot': _recovery_snapshot(target, files)}
    fd, tmp = tempfile.mkstemp(prefix='.install-recovery-', dir=marker.parent)
    try:
        support.prepare_private_output(Path(tmp), fd=fd)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            fd = -1
            json.dump(data, stream, ensure_ascii=False, sort_keys=True)
            stream.flush(); os.fsync(stream.fileno())
        os.replace(tmp, marker)
    finally:
        if fd != -1:
            os.close(fd)
        Path(tmp).unlink(missing_ok=True)


def _verify_recovery(target: Path, archive: Path, targets: list[dict], files: list[Path],
                     *, channel: str, node: str | None, browser: str | None,
                     auto_refresh_ths: bool, requested_port: int) -> tuple[dict, str]:
    _private_recovery_directories(target)
    marker = target / 'state' / 'install-recovery.json'
    support = _load_runtime_support(SOURCE)
    if not support.is_private_file(marker) or marker.stat().st_size > 512_000:
        raise ValueError('No private recovery marker; existing or interrupted installations cannot be adopted.')
    try:
        data = json.loads(marker.read_text(encoding='utf-8'))
        settings = json.loads(_regular_within(target, Path('collector-settings.json')).read_text(encoding='utf-8'))
        configured = json.loads(_regular_within(target, Path('targets.json')).read_text(encoding='utf-8'))
    except (OSError, ValueError, UnicodeError):
        raise ValueError('Recovery metadata is unreadable.') from None
    if not isinstance(data, dict) or data.get('version') != 1 or data.get('root') != str(target.resolve()):
        raise ValueError('Recovery marker does not belong to this directory.')
    stage = data.get('stage')
    if stage not in ('prepared', 'dependencies_ready', 'login_cleanup_pending'):
        raise ValueError('This installation is already active or its recovery stage is unknown.')
    if not isinstance(settings, dict) or configured != targets or settings.get('archive_dir') != str(archive) or \
       settings.get('channel') != channel or settings.get('node_path', '') != (node or '') or \
       settings.get('browser_path', '') != (browser or '') or settings.get('auto_refresh_ths') != auto_refresh_ths:
        raise ValueError('Recovery parameters differ from the original installation.')
    port = settings.get('dashboard_port')
    if type(port) is not int or not 1 <= port <= 65535 or requested_port not in (0, port):
        raise ValueError('Recovery dashboard port differs from the original installation.')
    if data.get('snapshot') != _recovery_snapshot(target, files):
        raise ValueError('Recovery files or dependencies changed; use a new directory.')
    if channel == 'xtuis':
        _private_recovery_directories(target, include_runtime=True)
        token_path = target / 'runtime' / 'xtuis.json'
        if not support.is_private_file(token_path):
            raise ValueError('The existing private WeChat configuration is unavailable.')
    return settings, stage


def _check_recovery_tasks(target: Path, system: str) -> None:
    for role in ('collector', 'dashboard'):
        label = job_label(target, role)
        if system == 'macos':
            plist = Path.home() / 'Library' / 'LaunchAgents' / (label + '.plist')
            if plist.exists() or plist.is_symlink():
                raise ValueError('A task file already exists; refusing recovery.')
            result = _run(['launchctl', 'print', f'gui/{os.getuid()}/{label}'], check=False)
        else:
            result = _run(['schtasks.exe', '/Query', '/TN', label], check=False)
        if result.returncode == 0:
            raise ValueError('A task already exists; refusing recovery.')


@contextmanager
def _recovery_lock(target: Path):
    support = _load_runtime_support(SOURCE)
    path = target / 'state' / 'run.lock'
    if path.is_symlink() or (path.exists() and not support.is_private_file(path)):
        raise ValueError('The installation run lock is unsafe.')
    flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0)
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        created = True
    except FileExistsError:
        fd = os.open(path, flags)
        created = False
    try:
        with os.fdopen(fd, 'a+') as lock:
            fd = -1
            if created:
                support.prepare_private_output(path, fd=lock.fileno())
            else:
                actual, current = os.fstat(lock.fileno()), path.lstat()
                if (not stat.S_ISREG(actual.st_mode) or
                    (actual.st_dev, actual.st_ino) != (current.st_dev, current.st_ino) or
                    not support.is_private_file(path)):
                    raise ValueError('The installation run lock is unsafe.')
            try:
                support.acquire_file_lock(lock, blocking=False)
            except BlockingIOError:
                raise ValueError('The installation is running; refusing recovery.') from None
            yield
    finally:
        if fd != -1:
            os.close(fd)


def _ensure_recovery_template(path: Path, content: bytes) -> None:
    if path.exists() or path.is_symlink():
        support = _load_runtime_support(SOURCE)
        if not support.is_private_file(path) or path.read_bytes() != content:
            raise ValueError('A pre-existing task template differs from this installation.')
    else:
        _write_private(path, content)



def _load_runtime_support(directory: Path):
    """Load the packaged privacy helpers without emitting credential contents."""
    spec = importlib.util.spec_from_file_location('_collector_platform_support', directory / 'platform_support.py')
    if spec is None or spec.loader is None:
        raise ValueError('Private-file support is unavailable.')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _valid_token(value: str) -> bool:
    return isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{4,160}', value) is not None


def acquire_xtuis_token(path: Path | None) -> str:
    """Read only an explicitly provided private file, or a non-echoing TTY."""
    if path is not None:
        support = _load_runtime_support(SOURCE)
        if not support.is_private_file(path):
            raise ValueError('The token file must be a private regular file with restricted permissions.')
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        try:
            actual, current = os.fstat(fd), path.lstat()
            if (not stat.S_ISREG(actual.st_mode) or actual.st_size > 8192 or
                (actual.st_dev, actual.st_ino) != (current.st_dev, current.st_ino) or
                not support.is_private_file(path)):
                raise ValueError('The token file must be a private regular file with restricted permissions.')
            with os.fdopen(fd, 'r', encoding='utf-8') as stream:
                fd = -1
                raw = stream.read(8193).strip()
            if len(raw) > 8192:
                raise ValueError('The token file is too large.')
        finally:
            if fd != -1:
                os.close(fd)
        try:
            obj = json.loads(raw)
        except (ValueError, TypeError):
            obj = None
        value = obj.get('token') if isinstance(obj, dict) else raw
    else:
        try:
            interactive = (sys.stdin is not None and sys.stderr is not None and
                           sys.stdin.isatty() and sys.stderr.isatty())
        except (AttributeError, OSError, ValueError):
            interactive = False
        if not interactive:
            raise ValueError('For --xtuis, use a secure interactive terminal or an explicitly supplied private token file.')
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                value = getpass.getpass('虾推啥 Token（输入不显示）：')
        except (EOFError, getpass.GetPassWarning):
            raise ValueError('A secure non-echoing token input is required.') from None
    if not _valid_token(value):
        raise ValueError('The supplied token is invalid.')
    return value


def store_xtuis_token(target: Path, token: str) -> None:
    """Use the platform's verified ACL/mode helper before writing token bytes."""
    spec = importlib.util.spec_from_file_location('_collector_setup_support', target / 'setup_support.py')
    if spec is None or spec.loader is None:
        raise ValueError('Private-file writer is unavailable.')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sys.path.insert(0, str(target))
    try:
        module.private_write(target / 'runtime' / 'xtuis.json', json.dumps({'token': token}, ensure_ascii=False))
        support = _load_runtime_support(target)
        if not support.is_private_file(target / 'runtime' / 'xtuis.json'):
            raise PermissionError('The stored token is not private.')
    finally:
        sys.path.remove(str(target))

def create_venv(target: Path) -> None:
    venv.EnvBuilder(with_pip=True).create(target / '.venv')


def venv_python(target: Path | str, system: str, *, windowless: bool = False) -> str:
    if system == 'windows':
        import ntpath
        return ntpath.join(str(target), '.venv', 'Scripts', 'pythonw.exe' if windowless else 'python.exe')
    return str(Path(target) / '.venv' / 'bin' / 'python')


def install_dependencies(target: Path, system: str, node: str, npm: str) -> None:
    env = os.environ.copy()
    env.update({'PIP_NO_INPUT': '1', 'PIP_NO_CACHE_DIR': '1',
                'PIP_DISABLE_PIP_VERSION_CHECK': '1', 'PIP_CONFIG_FILE': os.devnull,
                'PYTHONNOUSERSITE': '1', 'NPM_CONFIG_CACHE': str(target / 'state' / 'npm-cache'),
                'NPM_CONFIG_USERCONFIG': str(target / 'state' / 'empty-user-npmrc'),
                'NPM_CONFIG_GLOBALCONFIG': str(target / 'state' / 'empty-global-npmrc')})
    for name in ('empty-user-npmrc', 'empty-global-npmrc'):
        (target / 'state' / name).touch(mode=0o600, exist_ok=True)
    env['PATH'] = os.pathsep.join([str(Path(node).parent), str(Path(npm).parent), env.get('PATH', '')])
    subprocess.run([venv_python(target, system), '-m', 'pip', 'install', '--no-input', '-r', str(target / 'requirements.txt')],
                   cwd=target, env=env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)
    subprocess.run([npm, 'ci', '--ignore-scripts', '--no-audit', '--no-fund'], cwd=target, env=env,
                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600)



def _sanitized_login_diagnostic(stderr: str) -> str:
    """Extract fixed stage/type values only; never echo raw browser output."""
    stages = {'prepare','browser_launch','page_setup','navigation','wait_for_login','private_save','interactive_input','unknown'}
    kinds = {'Error','TypeError','TimeoutError','ProtocolError','TargetCloseError','AbortError'}
    prefix = 'YEREN_LOGIN_STATUS '
    for line in reversed((stderr or '').splitlines()):
        if not line.startswith(prefix) or len(line) > 1024:
            continue
        try:
            value = json.loads(line[len(prefix):])
        except (TypeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        stage_value, kind_value = value.get('stage'), value.get('kind')
        stage = stage_value if isinstance(stage_value, str) and stage_value in stages else 'unknown'
        kind = kind_value if isinstance(kind_value, str) and kind_value in kinds else 'Error'
        cleanup = value.get('cleanup_failed') is True
        return f' (stage={stage}, kind={kind}, cleanup_failed={str(cleanup).lower()})'
    return ''


class LoginCleanupPending(RuntimeError):
    """The new session was already saved; only profile cleanup is pending."""


def login_douyin(target: Path, system: str, node: str, browser: str | None = None) -> None:
    """Open an isolated login browser; a human must complete any verification."""
    env = os.environ.copy()
    env['LOCAL_CONTENT_MONITOR_STATE_DIR'] = str(target / 'state')
    env['LOCAL_MONITOR_DOUYIN_COOKIE_FILE'] = str(target / 'state' / 'douyin_cookie.txt')
    env['LOCAL_MONITOR_PYTHON_PATH'] = venv_python(target, system)
    if browser:
        env['LOCAL_MONITOR_CHROME_PATH'] = browser
    env['PATH'] = os.pathsep.join([str(Path(node).parent), env.get('PATH', '')])
    print('将打开隔离的抖音登录窗口，请由本人完成扫码或验证。若窗口没有显示，请切换到 Chrome 或 Edge，在窗口列表中查找抖音页面。', file=sys.stderr, flush=True)
    support = _load_runtime_support(target)
    result = support.run_douyin_login(node, target / 'setup_douyin_login.cjs', env)
    if result.returncode == 2:
        raise LoginCleanupPending('抖音会话已保存，但临时浏览器资料清理失败。请关闭此次登录窗口，检查 state 下的 .douyin-login-* 临时目录后使用 --resume。')
    if result.returncode != 0:
        raise RuntimeError('Douyin login did not complete; no task was registered.' +
                           _sanitized_login_diagnostic(result.stderr))
    if not support.is_private_file(target / 'state' / 'douyin_cookie.txt'):
        raise PermissionError('Douyin session is missing or not private; no task was registered.')


def _verify_saved_login(target: Path) -> None:
    if any((target / 'state').glob('.douyin-login-*')):
        raise LoginCleanupPending('抖音会话已保存。请关闭此次登录窗口并清理 state 下遗留的 .douyin-login-* 临时资料，再使用 --resume。')
    sys.path.insert(0, str(SOURCE))
    try:
        from secure_cookie_storage import confirmed_cookie_available
        if not confirmed_cookie_available(target / 'state' / 'douyin_cookie.txt'):
            raise ValueError('无法确认已保存的抖音会话。请检查本机私有会话和验证状态，处理后再恢复安装。')
    finally:
        sys.path.remove(str(SOURCE))


def _install_login(target: Path, files: list[Path], system: str, node: str, browser: str | None) -> None:
    try:
        login_douyin(target, system, node, browser)
    except LoginCleanupPending:
        _save_recovery(target, files, stage='login_cleanup_pending')
        raise


def macos_plist(target: Path | str, role: str = 'collector', *, archive: Path | str | None = None, port: int | None = None) -> bytes:
    target = Path(target)
    if role == 'collector':
        arguments = [venv_python(target, 'macos'), '-B', str(target / 'run_collector.py')]
        options = {'StartInterval': 300, 'RunAtLoad': False}
    elif role == 'dashboard' and archive is not None and isinstance(port, int) and 1 <= port <= 65535:
        arguments = [venv_python(target, 'macos'), '-B', str(target / 'dashboard_server.py'),
                     '--port', str(port), '--archive-root', str(archive), '--status-db', str(target / 'state' / 'monitor.sqlite3')]
        options = {'RunAtLoad': True, 'KeepAlive': True, 'ThrottleInterval': 10}
    else:
        raise ValueError('Invalid dashboard task configuration.')
    return plistlib.dumps({'Label': job_label(target, role), 'ProgramArguments': arguments,
        'WorkingDirectory': str(target), **options, 'ProcessType': 'Background',
        'EnvironmentVariables': {'PYTHONUNBUFFERED': '1', 'TZ': 'Asia/Shanghai'},
        'StandardOutPath': str(target / 'state' / (role + '-launchd.log')),
        'StandardErrorPath': str(target / 'state' / (role + '-launchd-error.log'))}, sort_keys=False)


def windows_xml(target: str, sid: str, *, start_boundary: str | None = None,
                role: str = 'collector', archive: str | None = None, port: int | None = None) -> bytes:
    import ntpath
    if not re.fullmatch(r'S-1-(?:\d+-)+\d+', sid):
        raise ValueError('A valid current-user Windows SID is required.')
    if role == 'collector':
        arguments = [ntpath.join(target, 'run_collector.py')]
    elif role == 'dashboard' and archive is not None and isinstance(port, int) and 1 <= port <= 65535:
        arguments = [ntpath.join(target, 'dashboard_server.py'), '--port', str(port),
                     '--archive-root', archive, '--status-db', ntpath.join(target, 'state', 'monitor.sqlite3')]
    else:
        raise ValueError('Invalid dashboard task configuration.')
    ET.register_namespace('', XML_NS)
    def elem(parent, name, value=None, **attrs):
        child = ET.SubElement(parent, f'{{{XML_NS}}}{name}', attrs)
        if value is not None:
            child.text = value
        return child
    task = ET.Element(f'{{{XML_NS}}}Task', {'version': '1.2'})
    info = elem(task, 'RegistrationInfo'); elem(info, 'Description', 'Multi-author ' + role + '; current user only')
    triggers = elem(task, 'Triggers')
    logon = elem(triggers, 'LogonTrigger'); elem(logon, 'Enabled', 'true'); elem(logon, 'UserId', sid)
    timer = elem(triggers, 'TimeTrigger'); repeat = elem(timer, 'Repetition')
    elem(repeat, 'Interval', 'PT5M'); elem(repeat, 'StopAtDurationEnd', 'false')
    elem(timer, 'StartBoundary', start_boundary or (datetime.now().astimezone() + timedelta(minutes=1)).isoformat(timespec='seconds'))
    elem(timer, 'Enabled', 'true')
    principals = elem(task, 'Principals'); principal = elem(principals, 'Principal', id='CurrentUser')
    elem(principal, 'UserId', sid); elem(principal, 'LogonType', 'InteractiveToken'); elem(principal, 'RunLevel', 'LeastPrivilege')
    settings = elem(task, 'Settings')
    for key, value in [('MultipleInstancesPolicy','IgnoreNew'), ('DisallowStartIfOnBatteries','false'),
                       ('StopIfGoingOnBatteries','false'), ('StartWhenAvailable','true'),
                       ('AllowStartOnDemand','true'), ('Enabled','true'), ('WakeToRun','false'),
                       ('ExecutionTimeLimit','PT0S')]:
        elem(settings, key, value)
    actions = elem(task, 'Actions', Context='CurrentUser'); execute = elem(actions, 'Exec')
    elem(execute, 'Command', venv_python(target, 'windows', windowless=True))
    elem(execute, 'Arguments', subprocess.list2cmdline(arguments))
    elem(execute, 'WorkingDirectory', target)
    # Task Scheduler's /XML reader expects UTF-16 with a BOM. Keep the XML
    # declaration and bytes consistent, including for non-ASCII paths.
    return ET.tostring(task, encoding='utf-16', xml_declaration=True)


def current_windows_sid() -> str:
    result = subprocess.run(['whoami.exe', '/user', '/fo', 'csv', '/nh'], check=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
    rows = list(csv.reader(io.StringIO(result.stdout)))
    sid = rows[0][-1].strip() if rows and rows[0] else ''
    if not re.fullmatch(r'S-1-(?:\d+-)+\d+', sid):
        raise ValueError('Unable to determine the current Windows user SID.')
    return sid


def _run(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=check, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30)


def activate_macos(target: Path, archive: Path | str, port: int, *, home: Path | None = None,
                   start_collector: bool = True) -> None:
    folder = (home or Path.home()) / 'Library' / 'LaunchAgents'
    folder.mkdir(parents=True, exist_ok=True)
    roles = ('collector', 'dashboard')
    labels = {role: job_label(target, role) for role in roles}
    paths = {role: folder / (labels[role] + '.plist') for role in roles}
    for path in paths.values():
        if path.exists() or path.is_symlink():
            raise ValueError('Task registration path already exists; refusing to overwrite it.')
    domain = f'gui/{os.getuid()}'
    for label in labels.values():
        if _run(['launchctl', 'print', f'{domain}/{label}'], check=False).returncode == 0:
            raise ValueError('Task label is already registered; refusing to replace it.')
    available_dashboard_port(port)
    created = []
    registered = []
    try:
        for role in roles:
            _write_private(paths[role], macos_plist(target, role, archive=archive, port=port))
            created.append(paths[role])
        # The dashboard uses RunAtLoad/KeepAlive. Confirm it before the collector
        # starts, so failure cannot silently leave collection-only installation.
        _run(['launchctl', 'bootstrap', domain, str(paths['dashboard'])])
        registered.append(labels['dashboard'])
        if not wait_for_dashboard(port):
            raise RuntimeError('The local dashboard did not become available.')
        _run(['launchctl', 'bootstrap', domain, str(paths['collector'])])
        registered.append(labels['collector'])
        if start_collector:
            _run(['launchctl', 'kickstart', f"{domain}/{labels['collector']}"])
    except Exception:
        for label in reversed(registered):
            _run(['launchctl', 'bootout', f'{domain}/{label}'], check=False)
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise


def _windows_recovery_template(path: Path, target: Path, sid: str, role: str,
                               archive: Path | str, port: int) -> None:
    """Reuse only an intact task XML produced by this installation."""
    if not path.exists() and not path.is_symlink():
        _write_private(path, windows_xml(str(target), sid, role=role, archive=str(archive), port=port))
        return
    support = _load_runtime_support(SOURCE)
    if not support.is_private_file(path) or path.stat().st_size > 256_000:
        raise ValueError('An existing task template is unsafe.')
    try:
        content = path.read_bytes()
        tree = ET.fromstring(content)
        boundaries = tree.findall(f'.//{{{XML_NS}}}TimeTrigger/{{{XML_NS}}}StartBoundary')
        if len(boundaries) != 1 or not boundaries[0].text:
            raise ValueError
        boundary = boundaries[0].text
        stamp = datetime.fromisoformat(boundary)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError
        expected = windows_xml(str(target), sid, role=role, archive=str(archive), port=port, start_boundary=boundary)
        if content != expected:
            raise ValueError
    except (ValueError, ET.ParseError):
        raise ValueError('An existing task template differs from this installation.') from None


def activate_windows(target: Path, sid: str, archive: Path | str, port: int, *,
                     start_collector: bool = True, allow_existing_templates: bool = False) -> None:
    roles = ('collector', 'dashboard')
    labels = {role: job_label(target, role) for role in roles}
    task_paths = {role: target / ('task-' + role + '.xml') for role in roles}
    for role in roles:
        with _safe_diagnostic('windows_task_query'):
            if _run(['schtasks.exe', '/Query', '/TN', labels[role]], check=False).returncode == 0:
                raise ValueError('Task name is already registered; refusing to replace it.')
    with _safe_diagnostic('windows_port'):
        available_dashboard_port(port)
    for role in roles:
        if allow_existing_templates:
            with _safe_diagnostic('windows_xml_write_' + role):
                _windows_recovery_template(task_paths[role], target, sid, role, archive, port)
        else:
            with _safe_diagnostic('windows_xml_' + role):
                xml = windows_xml(str(target), sid, role=role, archive=str(archive), port=port)
            with _safe_diagnostic('windows_xml_write_' + role):
                _write_private(task_paths[role], xml)
    registered = []
    try:
        for role in ('dashboard', 'collector'):
            with _safe_diagnostic('windows_register_' + role):
                _run(['schtasks.exe', '/Create', '/TN', labels[role], '/XML', str(task_paths[role])])
            registered.append(labels[role])
        with _safe_diagnostic('windows_start_dashboard'):
            _run(['schtasks.exe', '/Run', '/TN', labels['dashboard']])
        with _safe_diagnostic('windows_verify_dashboard'):
            if not wait_for_dashboard(port):
                raise RuntimeError('The local dashboard did not become available.')
        if start_collector:
            with _safe_diagnostic('windows_start_collector'):
                _run(['schtasks.exe', '/Run', '/TN', labels['collector']])
    except Exception:
        for label in reversed(registered):
            _run(['schtasks.exe', '/End', '/TN', label], check=False)
            _run(['schtasks.exe', '/Delete', '/TN', label, '/F'], check=False)
        raise


def _trigger_recovered_collector(target: Path, system: str) -> None:
    label = job_label(target, 'collector')
    if system == 'macos':
        _run(['launchctl', 'kickstart', f'gui/{os.getuid()}/{label}'])
    else:
        _run(['schtasks.exe', '/Run', '/TN', label])


def _health_timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp.timestamp() if stamp.tzinfo is not None and stamp.utcoffset() is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def read_collection_health(target: Path, configured: list[dict], since: float) -> dict:
    """Read only aggregate current-run outcomes; never expose author IDs."""
    database = target / 'state' / 'monitor.sqlite3'
    # Collector timestamps currently have second precision; do not reject a
    # successful run merely because activation had fractional seconds.
    since = float(int(since))
    counts = {'ok': 0, 'partial': 0, 'unverified': 0, 'empty_unverified': 0, 'error': 0,
              'unrecognized': 0, 'pending': 0}
    if database.is_symlink() or not database.is_file():
        counts['pending'] = len(configured)
        return {'collector_verified': False, 'state': 'pending', 'targets': counts}
    try:
        db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
        try:
            for item in configured:
                row = db.execute("SELECT last_attempt,last_success,state FROM monitor_target_health WHERE source=? AND target_id=?",
                                 (item['platform'], item['account_id'])).fetchone()
                attempted = _health_timestamp(row[0]) if row else None
                if row is None or attempted is None or attempted < since:
                    counts['pending'] += 1
                    continue
                state = row[2] if row[2] in ('ok','partial','unverified','empty_unverified','error') else 'unrecognized'
                success = _health_timestamp(row[1])
                if state == 'ok' and (success is None or success < since):
                    state = 'unrecognized'
                counts[state] += 1
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        counts = {key: 0 for key in counts}
        counts['pending'] = len(configured)
    verified = bool(configured) and counts['ok'] == len(configured)
    state = 'verified' if verified else 'pending' if counts['pending'] else 'needs_attention'
    return {'collector_verified': verified, 'state': state, 'targets': counts}


def verify_activation(target: Path, configured: list[dict], since: float, seconds: int = 30) -> dict:
    deadline = time.monotonic() + seconds
    while True:
        result = read_collection_health(target, configured, since)
        if result['state'] != 'pending' or time.monotonic() >= deadline:
            return result
        time.sleep(min(0.5, max(0, deadline - time.monotonic())))

def main(argv: list[str] | None = None) -> int:
    # Keep the terminal's selected encoding but prevent localized guidance from
    # crashing when a legacy console cannot represent a character.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            try:
                reconfigure(errors='backslashreplace')
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target-dir', required=True, type=Path, help='New isolated runtime directory; must not already exist.')
    parser.add_argument('--archive-dir', required=True, type=Path, help='Directory for collected local posts.')
    accounts = parser.add_mutually_exclusive_group(required=True)
    accounts.add_argument('--targets-file', type=Path, help='JSON list of explicitly selected accounts.')
    accounts.add_argument('--author', action='append', metavar='PLATFORM=ACCOUNT', help='Specify an author ID or full profile URL; repeat for multiple authors.')
    parser.add_argument('--platform', choices=('auto','macos','windows'), default='auto')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--prepare', action='store_true', help='Prepare code and a virtual environment without creating a task.')
    action.add_argument('--activate', action='store_true', help='Install dependencies, register and start a new collection-only task.')
    parser.add_argument('--resume', action='store_true', help='Resume a verified, inactive installation created by this installer; requires --activate.')
    parser.add_argument('--install-deps', action='store_true', help='Also install Python and Node dependencies for --prepare.')
    parser.add_argument('--accept-license', action='store_true', help='Accept the project MIT LICENSE terms for this installation.')
    parser.add_argument('--accept-non-commercial', action='store_true', help=argparse.SUPPRESS)  # legacy alias of --accept-license
    parser.add_argument('--node-path', type=Path, help='Optional explicit Node.js executable.')
    parser.add_argument('--browser-path', type=Path, help='Optional explicit Chrome/Chromium browser executable.')
    parser.add_argument('--no-auto-refresh-ths', action='store_true', help='Disable anonymous Tonghuashun browser session renewal.')
    parser.add_argument('--skip-douyin-login', action='store_true', help='Skip the interactive Douyin login; collection is not verified until a private session is configured.')
    parser.add_argument('--verify-seconds', type=int, default=30, help='After activation, wait up to this many seconds for read-only collection health (0–60).')
    parser.add_argument('--dashboard-port', type=int, default=0, help='Local reading-window port; 0 automatically chooses an available loopback port.')
    parser.add_argument('--xtuis', action='store_true', help='With --activate, explicitly enable the Xtuis channel after securely supplying its token.')
    parser.add_argument('--xtuis-token-file', type=Path, help='Optional private file containing the Xtuis token; never pass the token itself on the command line.')
    args = parser.parse_args(argv)
    try:
        system = platform_name() if args.platform == 'auto' else args.platform
        target, archive = validate_target_paths(args.target_dir, args.archive_dir, resume=args.resume)
        targets = load_targets(args.targets_file) if args.targets_file else normalize_authors(args.author)
        files = source_files()
        if system not in ('macos','windows'):
            raise ValueError('Only macOS and Windows are supported.')
        if (args.prepare or args.activate) and system != platform_name():
            raise ValueError('Apply operations must run on the selected operating system.')
        if args.resume and not args.activate:
            raise ValueError('--resume requires --activate.')
        if args.resume and args.xtuis_token_file:
            raise ValueError('Recovery reuses the existing private token; do not provide a replacement token.')
        if args.install_deps and not (args.prepare or args.activate):
            raise ValueError('--install-deps requires --prepare or --activate.')
        if args.xtuis and not args.activate:
            raise ValueError('--xtuis requires --activate.')
        if args.xtuis_token_file and not args.xtuis:
            raise ValueError('--xtuis-token-file requires --xtuis.')
        if not 0 <= args.verify_seconds <= 60:
            raise ValueError('--verify-seconds must be between 0 and 60.')
        dashboard_port = available_dashboard_port(args.dashboard_port)
        if (args.prepare or args.activate) and not (args.accept_license or args.accept_non_commercial):
            raise ValueError('Read LICENSE and explicitly pass --accept-license to prepare or activate. '
                             'The legacy --accept-non-commercial flag is still accepted.')
        if not (REPO / 'LICENSE').is_file():
            raise ValueError('The project license file is unavailable.')
        channel = 'xtuis' if args.xtuis else 'none'
        node = str(args.node_path.expanduser().absolute()) if args.node_path else shutil.which('node')
        if args.node_path and (not Path(node).is_file() or not os.access(node, os.X_OK)):
            raise ValueError('The specified Node.js executable is unavailable.')
        browser = str(args.browser_path.expanduser().absolute()) if args.browser_path else None
        if browser and (not Path(browser).is_file() or not os.access(browser, os.X_OK)):
            raise ValueError('The specified browser executable is unavailable.')
        npm_name = 'npm.cmd' if system == 'windows' else 'npm'
        sibling = Path(node).parent / npm_name if node else None
        npm = str(sibling) if sibling and sibling.is_file() else shutil.which(npm_name) or shutil.which('npm')
        wants_deps = args.install_deps or args.activate
        if wants_deps and (not node or not npm):
            raise ValueError('Node.js and npm must be installed before installing dependencies.')
        token = acquire_xtuis_token(args.xtuis_token_file) if args.xtuis and not args.resume else None
        if not (args.prepare or args.activate):
            print(json.dumps({'mode':'plan','platform':system,'target_count':len(targets),
                              'task_registration':False,'channel':'none','interval_seconds':300,
                              'license':'MIT',
                              'license_acceptance_required':True,'collector_verified':False,
                              'dashboard_port':dashboard_port}, ensure_ascii=False))
            return 0
        if args.resume:
            # Inspect private ownership before opening the lock; repeat every
            # verification while holding it, before touching dependencies.
            _private_recovery_directories(target)
            with _recovery_lock(target):
                settings, stage = _verify_recovery(
                    target, archive, targets, files, channel=channel, node=node, browser=browser,
                    auto_refresh_ths=not args.no_auto_refresh_ths, requested_port=args.dashboard_port)
                dashboard_port = available_dashboard_port(settings['dashboard_port'])
                _check_recovery_tasks(target, system)
                if stage == 'prepared':
                    install_dependencies(target, system, node, npm)
                    _save_recovery(target, files, stage='dependencies_ready')
                if stage == 'login_cleanup_pending':
                    _verify_saved_login(target)
                elif any(item['platform'] == 'douyin' for item in targets) and not args.skip_douyin_login:
                    _install_login(target, files, system, node, browser)
                if system == 'macos':
                    _ensure_recovery_template(target / 'task.plist', macos_plist(target))
                    _ensure_recovery_template(target / 'dashboard.plist', macos_plist(target, 'dashboard', archive=archive, port=dashboard_port))
                activated_at = time.time()
                # Commit activation intent before registering tasks. A crash
                # during registration fails closed on the next recovery.
                with _safe_diagnostic('activation_recovery_save'):
                    _save_recovery(target, files, stage='activated')
                try:
                    if system == 'macos':
                        activate_macos(target, archive, dashboard_port, start_collector=False)
                    else:
                        with _safe_diagnostic('windows_sid'):
                            sid = current_windows_sid()
                        with _safe_diagnostic('windows_activation'):
                            activate_windows(target, sid, archive, dashboard_port, start_collector=False,
                                             allow_existing_templates=True)
                except Exception:
                    _save_recovery(target, files, stage='login_cleanup_pending' if stage == 'login_cleanup_pending' else 'dependencies_ready')
                    raise
            # Registration occurs under the lock, but an immediate collector run
            # must start only after the lock has been released.
            try:
                _trigger_recovered_collector(target, system)
            except (OSError, subprocess.SubprocessError):
                print('Tasks were registered, but the immediate collector start failed; inspect this installation.', file=sys.stderr)
                return 1
            health = verify_activation(target, targets, activated_at, args.verify_seconds)
            print(json.dumps({'mode':'activated', 'platform':system, 'target_count':len(targets),
                              'channel':channel, 'interval_seconds':300, 'dependencies_installed':True,
                              'collector_verified':health['collector_verified'], 'collection_health':health,
                              'wechat_verified':False, 'dashboard_url':f'http://127.0.0.1:{dashboard_port}/',
                              'dashboard_verified':True,
                              'douyin_login': ('not_applicable' if not any(item['platform'] == 'douyin' for item in targets) else
                                                'not_verified' if args.skip_douyin_login and stage != 'login_cleanup_pending' else 'completed_locally'),
                              'note':'Account access, source availability and any requested WeChat delivery must be verified separately.'}, ensure_ascii=False))
            return 0
        # Refuse all existing targets before writing. Never remove the target
        # on failure: another process may have created or modified it.
        try:
            prepare_files(target, archive, targets, files, channel=channel, node_path=node,
                          browser_path=browser, auto_refresh_ths=not args.no_auto_refresh_ths, dashboard_port=dashboard_port)
            # Fresh installation and recovery share one lock. No resumed process
            # can alter the environment while dependencies are being installed.
            with _recovery_lock(target):
                if token is not None:
                    store_xtuis_token(target, token)
                create_venv(target)
                _save_recovery(target, files, stage='prepared')
                if wants_deps:
                    install_dependencies(target, system, node, npm)
                    _save_recovery(target, files, stage='dependencies_ready')
                if args.activate and any(item['platform'] == 'douyin' for item in targets) and not args.skip_douyin_login:
                    _install_login(target, files, system, node, browser)
                if system == 'macos':
                    _write_private(target / 'task.plist', macos_plist(target))
                    _write_private(target / 'dashboard.plist', macos_plist(target, 'dashboard', archive=archive, port=dashboard_port))
                elif not args.activate:
                    # A valid SID is obtained on the actual Windows device at activation.
                    _write_private(target / 'task.example.xml', windows_xml(str(target), 'S-1-0-0'))
                    _write_private(target / 'dashboard.example.xml', windows_xml(str(target), 'S-1-0-0', role='dashboard', archive=str(archive), port=dashboard_port))
                if args.activate:
                    activated_at = time.time()
                    with _safe_diagnostic('activation_recovery_save'):
                        _save_recovery(target, files, stage='activated')
                    try:
                        if system == 'macos':
                            activate_macos(target, archive, dashboard_port, start_collector=False)
                        else:
                            with _safe_diagnostic('windows_sid'):
                                sid = current_windows_sid()
                            with _safe_diagnostic('windows_activation'):
                                activate_windows(target, sid, archive, dashboard_port, start_collector=False)
                    except Exception:
                        _save_recovery(target, files, stage='dependencies_ready')
                        print('Activation failed; no existing task was changed. The prepared runtime was retained.', file=sys.stderr)
                        return 1
        except LoginCleanupPending:
            raise
        except Exception:
            print('Preparation failed; an incomplete target may remain for inspection.', file=sys.stderr)
            raise
        health = {'collector_verified': False, 'state': 'not_started', 'targets': {}}
        if args.activate:
            try:
                _trigger_recovered_collector(target, system)
                health = verify_activation(target, targets, activated_at, args.verify_seconds)
            except Exception:
                print('Tasks were registered, but the immediate collector start or verification failed; inspect this installation.', file=sys.stderr)
                return 1
        print(json.dumps({'mode':'activated' if args.activate else 'prepared', 'platform':system,
                          'target_count':len(targets), 'channel':channel, 'interval_seconds':300,
                          'dependencies_installed':bool(wants_deps),
                          'collector_verified':health['collector_verified'], 'collection_health':health,
                          'wechat_verified':False, 'dashboard_url':f'http://127.0.0.1:{dashboard_port}/',
                          'dashboard_verified':bool(args.activate),
                          'douyin_login': ('not_applicable' if not any(item['platform'] == 'douyin' for item in targets) else
                                            'completed_locally' if args.activate and not args.skip_douyin_login else 'not_verified'),
                          'note':'Account access, source availability and any requested WeChat delivery must be verified separately.'}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print('Installation did not complete: ' + str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
