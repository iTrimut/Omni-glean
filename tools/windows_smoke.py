#!/usr/bin/env python3
"""Opt-in Windows task smoke test with synthetic data and no platform login.

This test downloads public dependencies, creates two temporary user tasks, and
attempts to remove them. It never configures WeChat or an account session.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

REPO = Path(__file__).resolve().parents[1]
AUTHOR = 'synthetic_windows_smoke'
NS = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}


def _installer():
    spec = importlib.util.spec_from_file_location('_windows_smoke_installer', REPO / 'tools' / 'install.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _private_root(root: Path) -> None:
    source = REPO / 'implementation' / 'monitor'
    sys.path.insert(0, str(source))
    try:
        from secure_cookie_storage import prepare_private_directory
        prepare_private_directory(root)
    finally:
        sys.path.pop(0)


def _system_directory() -> Path:
    """Ask Windows for its system directory, not an executable from PATH."""
    import ctypes
    buffer = ctypes.create_unicode_buffer(32768)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not length or length >= len(buffer):
        raise RuntimeError('无法确认 Windows 系统工具目录。')
    directory = Path(buffer.value)
    for relative in ('whoami.exe', 'schtasks.exe', 'WindowsPowerShell/v1.0/powershell.exe'):
        if not (directory / relative).is_file():
            raise RuntimeError('所需的 Windows 系统工具不可用。')
    return directory


def _clean_env(root: Path) -> dict[str, str]:
    home, temp = root / 'home', root / 'tmp'
    home.mkdir(); temp.mkdir()
    npm_user = root / 'npm-user.ini'; npm_user.write_text('', encoding='utf-8')
    npm_global = root / 'npm-global.ini'; npm_global.write_text('', encoding='utf-8')
    env = {k: os.environ[k] for k in ('PATH', 'Path', 'SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT',
           'ProgramFiles', 'ProgramFiles(x86)', 'PROGRAMFILES', 'PROGRAMFILES(X86)') if k in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / 'AppData' / 'Roaming'),
               LOCALAPPDATA=str(home / 'AppData' / 'Local'), TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp),
               PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1', PIP_CONFIG_FILE=os.devnull,
               PIP_NO_INPUT='1', PIP_NO_CACHE_DIR='1', NPM_CONFIG_USERCONFIG=str(npm_user),
               NPM_CONFIG_GLOBALCONFIG=str(npm_global), NPM_CONFIG_CACHE=str(root / 'npm-cache'),
               MULTI_AUTHOR_SMOKE_SAFE_DIAGNOSTIC='1')
    system = _system_directory()
    env['MULTI_AUTHOR_TEST_SYSTEM32'] = str(system)
    env['PATH'] = os.pathsep.join((str(system), env.get('PATH', env.get('Path', ''))))
    env.pop('Path', None)
    return env


def _run(args, *, env, timeout=30):
    commands = {'whoami.exe':'whoami.exe', 'schtasks.exe':'schtasks.exe',
                'powershell.exe':'WindowsPowerShell/v1.0/powershell.exe'}
    args = list(args)
    if args[0] in commands:
        args[0] = str(Path(env['MULTI_AUTHOR_TEST_SYSTEM32']) / commands[args[0]])
    return subprocess.run(args, env=env, cwd=env['TEMP'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout, check=False)


def _safe_install_diagnostic(stderr: bytes, installer) -> tuple[str, str] | None:
    """Return only a fixed stage and exception category, never raw stderr."""
    if not isinstance(stderr, bytes):
        return None
    stages = getattr(installer, '_SAFE_DIAG_STAGES', frozenset())
    errors = getattr(installer, '_SAFE_DIAG_ERRORS', frozenset())
    for line in stderr.splitlines():
        match = re.fullmatch(rb'MULTI_AUTHOR_SMOKE_DIAGNOSTIC ([a-z_]{1,50}) ([A-Za-z]{1,50})', line)
        if match:
            stage, kind = (part.decode('ascii') for part in match.groups())
            if stage in stages and kind in errors:
                return stage, kind
    return None


def _decode_task_output(data: bytes, fallback=('oem', 'mbcs', 'utf-8')) -> str:
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        return data.decode('utf-16', errors='strict')
    if data.startswith(b'\xef\xbb\xbf'):
        return data.decode('utf-8-sig', errors='strict')
    if b'\0' in data:
        odd, even = data[1::2].count(0), data[::2].count(0)
        if odd > len(data) // 6 and odd > even:
            return data.decode('utf-16le', errors='strict')
        if even > len(data) // 6 and even > odd:
            return data.decode('utf-16be', errors='strict')
        raise UnicodeError('unexpected task list encoding')
    for encoding in fallback:
        try:
            return data.decode(encoding, errors='strict')
        except (UnicodeError, LookupError):
            continue
    raise UnicodeError('unrecognized task list encoding')


def _current_sid(env) -> str:
    import csv, io
    result = _run(['whoami.exe', '/user', '/fo', 'csv', '/nh'], env=env)
    try:
        text = _decode_task_output(result.stdout)
        rows = list(csv.reader(io.StringIO(text), strict=True))
        sid = rows[0][-1].strip() if result.returncode == 0 and len(rows) == 1 and rows[0] else ''
        if not re.fullmatch(r'S-1-(?:\d+-)+\d+', sid):
            raise ValueError('invalid SID')
        return sid
    except (UnicodeError, csv.Error, LookupError, ValueError):
        raise RuntimeError('无法确认当前 Windows 用户。') from None


def _task_exists(label: str, env) -> bool:
    """Only the exact Scheduler COM file-not-found HRESULT means absent."""
    local_env = dict(env, MULTI_AUTHOR_TEST_TASK=label)
    script = ("$ErrorActionPreference='Stop'; try { $s=New-Object -ComObject Schedule.Service; "
              "$s.Connect(); $folder=$s.GetFolder('\\'); "
              "$null=$folder.GetTask($env:MULTI_AUTHOR_TEST_TASK); exit 0 } catch { "
              "$e=$_.Exception; if ($e.HResult -eq -2147024894 -or "
              "($e.InnerException -and $e.InnerException.HResult -eq -2147024894)) { exit 3 }; exit 4 }")
    result = _run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], env=local_env)
    if result.returncode == 0:
        return True
    if result.returncode == 3:
        return False
    raise RuntimeError('无法可靠确认计划任务是否存在。')


def _task_xml(label: str, env) -> bytes:
    # schtasks can emit local-code-page bytes despite an XML declaration of
    # UTF-16. Ask the scheduler for its Unicode string and explicitly encode
    # the output as UTF-8, independently of the console's active code page.
    local_env = dict(env, MULTI_AUTHOR_TEST_TASK=label)
    script = ("$ErrorActionPreference='Stop'; try { "
              "$s=New-Object -ComObject Schedule.Service; $s.Connect(); "
              "$task=$s.GetFolder('\\').GetTask($env:MULTI_AUTHOR_TEST_TASK); "
              "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
              "[Console]::Out.Write([string]$task.Xml); exit 0 "
              "} catch { exit 1 }")
    result = _run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], env=local_env)
    if result.returncode != 0 or not result.stdout or len(result.stdout) > 256_000:
        raise RuntimeError('无法可靠读取测试任务。')
    try:
        result.stdout.decode('utf-8-sig', errors='strict')
    except UnicodeError:
        raise RuntimeError('无法可靠读取测试任务。') from None
    return result.stdout


def _parse_task_xml(data: bytes):
    """Decode known output bytes before parsing an XML encoding declaration."""
    if not isinstance(data, bytes):
        raise TypeError('task XML must be bytes')
    if data.startswith((b'\xff\xfe', b'\xfe\xff')):
        xml_text = data.decode('utf-16', errors='strict')
    else:
        xml_text = data.decode('utf-8-sig', errors='strict')
    return ET.fromstring(xml_text)


def _owned(actual: bytes, expected: bytes, sid: str) -> bool:
    """Only a single exact action and current-user principal are ours."""
    try:
        a, e = _parse_task_xml(actual), _parse_task_xml(expected)
        principal_sets = a.findall('./t:Principals', NS)
        expected_principal_sets = e.findall('./t:Principals', NS)
        action_sets = a.findall('./t:Actions', NS)
        expected_action_sets = e.findall('./t:Actions', NS)
        if any(len(items) != 1 for items in (principal_sets, expected_principal_sets, action_sets, expected_action_sets)):
            return False
        principals = principal_sets[0].findall('./t:Principal', NS)
        expected_principals = expected_principal_sets[0].findall('./t:Principal', NS)
        if len(principals) != 1 or len(expected_principals) != 1:
            return False
        principal, expected_principal = principals[0], expected_principals[0]
        principal_id = principal.get('id')
        if (not principal_id or principal_id != expected_principal.get('id') or
            action_sets[0].get('Context') != principal_id or
            expected_action_sets[0].get('Context') != principal_id):
            return False
        for name in ('UserId', 'LogonType', 'RunLevel'):
            values = principal.findall('./t:' + name, NS)
            expected_values = expected_principal.findall('./t:' + name, NS)
            if len(expected_values) != 1 or len(values) > 1 or (name != 'RunLevel' and len(values) != 1):
                return False
            # MS-TSCH SchRpcRegisterTask requires LeastPrivilege when RunLevel
            # is absent; Task Scheduler can omit that default on XML readback.
            # An explicit empty, duplicated, or elevated value still fails.
            av = (values[0].text or '') if values else 'LeastPrivilege'
            ev = expected_values[0].text or ''
            if name == 'UserId':
                if av.casefold() != sid.casefold() or ev.casefold() != sid.casefold():
                    return False
            elif av != ev:
                return False
        actions = list(action_sets[0])
        expected_actions = list(expected_action_sets[0])
        if len(actions) != 1 or len(expected_actions) != 1 or actions[0].tag != '{%s}Exec' % NS['t']:
            return False
        for name in ('Command', 'Arguments', 'WorkingDirectory'):
            av = actions[0].findall('./t:' + name, NS)
            ev = expected_actions[0].findall('./t:' + name, NS)
            if len(av) != 1 or len(ev) != 1 or (av[0].text or '') != (ev[0].text or ''):
                return False
        return True
    except (ET.ParseError, UnicodeError, ValueError, TypeError):
        return False


def _remove_tasks(labels: dict[str, str], expected: dict[str, bytes], sid: str, env) -> bool:
    """Never delete a task unless a fresh XML check proves ownership."""
    try:
        for role in ('collector', 'dashboard'):
            label = labels[role]
            if not _task_exists(label, env):
                continue
            if not _owned(_task_xml(label, env), expected[role], sid):
                return False
            # /End may fail when already stopped; /Delete and a fresh global
            # listing are authoritative for task deletion, not that exit code.
            _run(['schtasks.exe', '/End', '/TN', label], env=env)
            if not _owned(_task_xml(label, env), expected[role], sid):
                return False
            deleted = _run(['schtasks.exe', '/Delete', '/TN', label, '/F'], env=env)
            if deleted.returncode != 0 or _task_exists(label, env):
                return False
        return all(not _task_exists(label, env) for label in labels.values())
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False


def _processes_stopped(runtime: Path, env) -> bool:
    """Refuse to remove files if a process still references the test runtime."""
    env = dict(env, MULTI_AUTHOR_TEST_RUNTIME=str(runtime))
    script = ("[Console]::OutputEncoding=[Text.Encoding]::ASCII; $ErrorActionPreference='Stop'; "
              "$p=$env:MULTI_AUTHOR_TEST_RUNTIME; "
              "@(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and "
              "$_.CommandLine.IndexOf($p,[StringComparison]::OrdinalIgnoreCase) -ge 0 }).Count")
    for _ in range(20):
        try:
            result = _run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script], env=env)
            if result.returncode != 0 or not re.fullmatch(rb'\s*\d+\s*', result.stdout):
                return False
            if int(result.stdout.strip()) == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            return False
        time.sleep(0.5)
    return False


def _no_links(root: Path) -> bool:
    """Avoid deleting through links/junctions on Windows."""
    try:
        for parent, dirs, files in os.walk(root, followlinks=False):
            for name in dirs + files:
                info = (Path(parent) / name).lstat()
                if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
                    return False
        info = root.lstat()
        return (not stat.S_ISLNK(info.st_mode) and
                not getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400))
    except OSError:
        return False


def _dashboard(url: object) -> bool:
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != 'http' or parsed.hostname != '127.0.0.1' or not parsed.port or parsed.path != '/' or parsed.query or parsed.fragment:
            return False
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        with opener.open(url, timeout=3) as response:
            return response.status == 200 and b'<html' in response.read(2048).lower()
    except (OSError, TypeError, ValueError):
        return False


def _result_ok(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    health = data.get('collection_health')
    return (data.get('mode') == 'activated' and data.get('target_count') == 1 and data.get('channel') == 'none' and
            data.get('dashboard_verified') is True and data.get('collector_verified') is False and
            data.get('wechat_verified') is False and data.get('douyin_login') == 'not_verified' and
            isinstance(health, dict) and health.get('state') == 'needs_attention' and
            isinstance(health.get('targets'), dict) and health['targets'].get('error') == 1 and
            all(health['targets'].get(key) == 0 for key in ('ok','partial','unverified',
                'empty_unverified','unrecognized','pending')))


def _synthetic_health(runtime: Path) -> bool:
    """Confirm the first synthetic run reached the no-cookie failure path."""
    state = runtime / 'state'
    for name in ('douyin_cookie.txt', 'ths_cookie.txt'):
        path = state / name
        if path.exists() or path.is_symlink():
            return False
    try:
        db_path = state / 'monitor.sqlite3'
        if db_path.is_symlink() or not db_path.is_file():
            return False
        db = sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
        try:
            row = db.execute('SELECT state,error_kind,last_success FROM monitor_target_health '
                             'WHERE source=? AND target_id=?', ('douyin', AUTHOR)).fetchone()
            return row == ('error', 'DouyinFetchError', None)
        finally:
            db.close()
    except (OSError, sqlite3.Error):
        return False


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if callable(getattr(stream, 'reconfigure', None)):
            try: stream.reconfigure(errors='backslashreplace')
            except (OSError, ValueError): pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--accept-license', action='store_true', help='Accept the project MIT LICENSE for this test.')
    parser.add_argument('--accept-non-commercial', action='store_true', help=argparse.SUPPRESS)  # legacy alias
    args = parser.parse_args(argv)
    if not (args.accept_license or args.accept_non_commercial) or sys.platform != 'win32':
        print('仅可在 Windows 上运行，且必须先接受项目许可（--accept-license）。', file=sys.stderr)
        return 2
    root = Path(tempfile.mkdtemp(prefix='multi-author-windows-check-')).resolve()
    runtime, archive = root / 'runtime', root / 'archive'
    labels = {}; expected = {}; env = None; sid = None; preflight = False; succeeded = False; cleaned = False
    try:
        _private_root(root)
        env = _clean_env(root)
        installer = _installer()
        sid = _current_sid(env)
        labels = {r: installer.job_label(runtime, r) for r in ('collector', 'dashboard')}
        if any(_task_exists(label, env) for label in labels.values()):
            raise RuntimeError('测试任务名已存在，未修改现有任务。')
        preflight = True
        cmd = [sys.executable, str(REPO / 'tools' / 'install.py'), '--target-dir', str(runtime),
               '--archive-dir', str(archive), '--author', 'douyin=' + AUTHOR,
               '--accept-license', '--activate', '--skip-douyin-login', '--verify-seconds', '60']
        print('正在安装公开依赖并启动临时测试任务；不会登录抖音或发送微信。', flush=True)
        try:
            result = _run(cmd, env=env, timeout=1500)
        except subprocess.TimeoutExpired:
            # The exception can include command arguments and child output.
            # Report only a fixed category and preserve existing cleanup rules.
            print('安装诊断：安装器超时。', file=sys.stderr)
            raise
        if result.returncode != 0:
            diagnostic = _safe_install_diagnostic(result.stderr, installer)
            if diagnostic:
                print('安装诊断：阶段 ' + diagnostic[0] + '，异常 ' + diagnostic[1], file=sys.stderr)
            raise RuntimeError('临时安装未完成；将检查测试任务是否需要清理。')
        try:
            data = json.loads(result.stdout.decode('utf-8').strip().splitlines()[-1])
            url = data.get('dashboard_url')
            port = urllib.parse.urlsplit(url).port
        except (UnicodeError, ValueError, IndexError, TypeError, AttributeError):
            raise RuntimeError('安装结果无法确认。') from None
        if not _result_ok(data) or not _dashboard(url) or not _synthetic_health(runtime):
            raise RuntimeError('本地页面或首轮模拟采集状态未通过。')
        succeeded = True
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print('测试未通过或结果不明；请根据保留状态排查。', file=sys.stderr)
    finally:
        if preflight and env is not None and sid is not None:
            try:
                # Read the newly created private settings only to establish
                # expected task arguments; never print its contents or path.
                installer._private_recovery_directories(runtime)
                settings_path = runtime / 'collector-settings.json'
                if not installer._load_runtime_support(installer.SOURCE).is_private_file(settings_path):
                    raise ValueError('unsafe settings')
                settings = json.loads(settings_path.read_text(encoding='utf-8'))
                port = settings['dashboard_port']
                if settings.get('channel') != 'none' or settings.get('archive_dir') != str(archive) or type(port) is not int or not 1 <= port <= 65535:
                    raise ValueError('invalid settings')
                expected = {role: installer.windows_xml(str(runtime), sid, role=role, archive=str(archive), port=port)
                            for role in ('collector', 'dashboard')}
                cleaned = (_remove_tasks(labels, expected, sid, env) and _processes_stopped(runtime, env))
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                cleaned = False
        # An installer failure/timeout can leave dependency subprocesses whose
        # command lines do not include runtime. Preserve all evidence even if
        # both owned tasks were removed; only a fully successful run may clean.
        if succeeded and cleaned and _no_links(root):
            try: shutil.rmtree(root)
            except OSError: cleaned = False
        else:
            cleaned = False
        if not cleaned:
            # Only the random leaf is displayed; it identifies the evidence in
            # the system temp directory without printing a user path.
            print('临时证据已保留，标识：' + root.name + '；请勿手动删除不明任务。', file=sys.stderr)
    if succeeded and cleaned:
        print('Windows 临时任务、本地页面和首轮模拟采集验证通过；测试任务和临时文件已清理。')
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
