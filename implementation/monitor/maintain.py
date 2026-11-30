#!/usr/bin/env python3
"""Interactive maintenance for this installation, without altering its tasks."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import unicodedata
import warnings
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent


def _verify_real_directory(path: Path) -> None:
    try:
        info = path.lstat()
    except OSError:
        raise ValueError('安装目录不可用。') from None
    if (path.is_symlink() or not stat.S_ISDIR(info.st_mode) or
        getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
        raise ValueError('安装目录包含不安全的链接。')


def _safe_root(root: Path) -> Path:
    from secure_cookie_storage import _private_dir
    root = Path(root).absolute()
    _verify_real_directory(root)
    return _private_dir(root)


def _safe_runtime(root: Path) -> Path:
    from secure_cookie_storage import _private_dir, prepare_private_directory
    path = root / 'runtime'
    if not path.exists() and not path.is_symlink():
        path.mkdir(mode=0o700)
        prepare_private_directory(path)
    _verify_real_directory(path)
    if _private_dir(path).parent != root:
        raise ValueError('安装运行目录不安全。')
    return path


@contextmanager
def _run_lock(root: Path):
    from platform_support import acquire_file_lock
    from secure_cookie_storage import _private_dir
    state = root / 'state'
    _verify_real_directory(state)
    if _private_dir(state).parent != root:
        raise ValueError('安装状态目录不可用。')
    lock = state / 'run.lock'
    if lock.is_symlink():
        raise ValueError('安装锁文件不安全。')
    with lock.open('a+', encoding='utf-8') as handle:
        acquire_file_lock(handle)
        yield


def _private_text(path: Path) -> str:
    from platform_support import is_private_file
    if not is_private_file(path):
        raise ValueError('配置文件必须是私有普通文件。')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    try:
        actual, current = os.fstat(fd), path.lstat()
        if (not stat.S_ISREG(actual.st_mode) or actual.st_size > 8192 or
            (actual.st_dev, actual.st_ino) != (current.st_dev, current.st_ino) or
            not is_private_file(path)):
            raise ValueError('配置文件不安全。')
        with os.fdopen(fd, 'r', encoding='utf-8') as handle:
            fd = -1
            return handle.read(8193)
    finally:
        if fd != -1:
            os.close(fd)


def _acquire_xtuis_token(path: Path | None) -> str:
    if path:
        raw = _private_text(path).strip()
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        token = obj.get('token') if isinstance(obj, dict) else raw
    else:
        try:
            interactive = (sys.stdin is not None and sys.stderr is not None and
                           sys.stdin.isatty() and sys.stderr.isatty())
        except (AttributeError, OSError, ValueError):
            interactive = False
        if not interactive:
            raise ValueError('请使用安全终端隐藏输入，或提供受限权限的本机 Token 文件。')
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error', getpass.GetPassWarning)
                token = getpass.getpass('虾推啥 Token（输入不显示）：')
        except (EOFError, getpass.GetPassWarning):
            raise ValueError('无法安全隐藏输入。') from None
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{4,160}', token):
        raise ValueError('Token 格式无效。')
    return token


def _settings(root: Path):
    path = root / 'collector-settings.json'
    text = _private_text(path)
    value = json.loads(text)
    if not isinstance(value, dict) or value.get('channel') not in ('none', 'xtuis'):
        raise ValueError('安装配置无效。')
    return path, text, value


def _archive_root(root: Path = ROOT) -> Path:
    """Resolve the archive directory from this installation's settings."""
    try:
        _, _, settings = _settings(root)
        value = str(settings.get('archive_root') or '').strip()
        if value:
            return Path(value).expanduser()
    except (OSError, ValueError, json.JSONDecodeError):
        pass
    override = os.environ.get('LOCAL_CONTENT_MONITOR_ARCHIVE_DIR', '').strip()
    if override:
        return Path(override).expanduser()
    from platform_support import get_desktop_dir
    return get_desktop_dir() / '作者内容归档'


def _ensure_push_gate(root: Path) -> Path:
    from setup_support import private_write
    from platform_support import is_private_file
    gate = root / 'state' / 'push-disabled'
    if gate.is_symlink():
        raise ValueError('推送暂停标记不安全。')
    if gate.exists():
        if not is_private_file(gate):
            raise ValueError('推送暂停标记不安全。')
    else:
        private_write(gate, 'disabled\n')
    return gate


def disable_xtuis(root: Path = ROOT) -> None:
    from setup_support import private_write
    root = _safe_root(root)
    with _run_lock(root):
        path, _, settings = _settings(root)
        _ensure_push_gate(root)
        settings['channel'] = 'none'
        private_write(path, json.dumps(settings, ensure_ascii=False, indent=2) + '\n')
    print('已停用微信推送；此前已经交给服务商的消息仍可能到达。')


def _status_time(value):
    """Return a validated timezone-aware timestamp, never arbitrary DB text."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return stamp if stamp.tzinfo is not None and stamp.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def author_status(root: Path = ROOT, *, local_details: bool = False, now=None) -> dict:
    """Read configured targets and their last recorded attempt without writing state."""
    import targets
    from platform_support import is_private_file
    from secure_cookie_storage import _private_dir

    root = _safe_root(root)
    state = root / 'state'
    _verify_real_directory(state)
    if _private_dir(state).parent != root:
        raise ValueError('安装状态目录不可用。')
    config = root / 'targets.json'
    if not is_private_file(config):
        raise ValueError('作者配置不可用或不是私有文件。')
    configured = targets.load_targets(config, allow_empty=True)
    clock = now if now is not None else datetime.now(timezone.utc)
    if clock.tzinfo is None or clock.utcoffset() is None:
        raise ValueError('状态时间无效。')
    clock = clock.astimezone(timezone.utc)
    states = frozenset(('ok', 'partial', 'unverified', 'empty_unverified', 'error'))
    histories = frozenset(('complete', 'partial', 'unverified'))
    reasons = frozenset(('invalid_has_more', 'invalid_cursor', 'empty_nonterminal_page',
                         'missing_end_evidence', 'repeated_cursor', 'empty_page_with_cursor',
                         'missing_has_more', 'missing_or_invalid_cursor', 'unverified_page',
                         'ownership_conflict', 'page_failed'))
    health = {}
    progress = {}
    database = state / 'monitor.sqlite3'
    if database.exists() or database.is_symlink():
        if not is_private_file(database):
            raise ValueError('采集状态数据库不可用或不是私有文件。')
        db = None
        try:
            db = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True, timeout=1)
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for item in configured:
                key = item['platform'], item['account_id']
                if 'monitor_target_health' in tables:
                    row = db.execute('SELECT last_attempt,last_success,state FROM monitor_target_health '
                                     'WHERE source=? AND target_id=?', key).fetchone()
                    if row:
                        health[key] = row
                if 'monitor_scan_progress' in tables:
                    row = db.execute('SELECT state,reason FROM monitor_scan_progress '
                                     'WHERE source=? AND target_id=?', key).fetchone()
                    if row:
                        progress[key] = row
        except sqlite3.Error:
            raise ValueError('采集状态数据库暂时无法读取。') from None
        finally:
            if db is not None:
                db.close()
    # Do not create a lock file for a read-only status request. If the author
    # configuration changed while reading, refuse the inconsistent snapshot.
    if not is_private_file(config) or targets.load_targets(config, allow_empty=True) != configured:
        raise ValueError('作者配置正在变化，请稍后重试。')
    summary = {}
    details = []
    for target in configured:
        platform, account = target['platform'], target['account_id']
        attempt_raw, success_raw, recorded = health.get((platform, account), (None, None, None))
        attempt, success = _status_time(attempt_raw), _status_time(success_raw)
        last_result = ('pending' if attempt_raw is None or attempt_raw == '' else
                       'unknown' if attempt is None else recorded if recorded in states else 'unknown')
        age = (clock - attempt.astimezone(timezone.utc)).total_seconds() if attempt else None
        freshness = ('unknown' if age is None or age < 0 else 'stale' if age > 900 else 'recent')
        group = summary.setdefault(platform, {'last_results': {}, 'freshness': {}})
        group['last_results'][last_result] = group['last_results'].get(last_result, 0) + 1
        group['freshness'][freshness] = group['freshness'].get(freshness, 0) + 1
        if local_details:
            history, reason = progress.get((platform, account), (None, None))
            name = ''.join(ch for ch in target.get('name', '') if not unicodedata.category(ch).startswith('C'))
            details.append({'platform': platform, 'account_id': account, 'name': name,
                            'last_result': last_result, 'freshness': freshness,
                            'last_attempt': attempt.isoformat() if attempt else None,
                            'last_success': success.isoformat() if success else None,
                            'history_last_state': history if history in histories else 'pending',
                            'history_last_reason': reason if reason in reasons else None})
    result = {'ok': True, 'at': clock.isoformat(), 'summary': summary,
              'note': '结果是上次记录，不保证当前任务或平台访问正常。'}
    if 'douyin' in summary:
        from douyin_access import AccessState
        try:
            access = AccessState.load(state / 'douyin_cookie.txt')
        except (ValueError, OSError):
            result['douyin_access'] = {'state': 'local_state_unavailable'}
        else:
            if access.manual == 'request_pending':
                result['douyin_access'] = {'state': 'request_pending'}
            elif access.manual:
                result['douyin_access'] = {'state': 'verification_required'}
            elif access.retry_at > clock.timestamp():
                result['douyin_access'] = {'state': 'rate_limited', 'retry_at_unix': access.retry_at}
    if local_details:
        result['targets'] = details
    return result


def _conflict_db(root: Path) -> sqlite3.Connection:
    from platform_support import is_private_file
    path = root / 'state' / 'monitor.sqlite3'
    if not is_private_file(path):
        raise ValueError('本安装的私有推送账本不可用。')
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _conflict_key(db: sqlite3.Connection) -> bytes:
    db.execute('CREATE TABLE IF NOT EXISTS monitor_maintenance (key TEXT PRIMARY KEY, value BLOB NOT NULL)')
    row = db.execute("SELECT value FROM monitor_maintenance WHERE key='conflict_id_key'").fetchone()
    if row is None:
        value = secrets.token_bytes(32)
        db.execute("INSERT INTO monitor_maintenance(key,value) VALUES ('conflict_id_key',?)", (value,))
        return value
    if not isinstance(row[0], bytes) or len(row[0]) != 32:
        raise ValueError('冲突标识配置无效。')
    return row[0]


def _conflict_identifier(key: bytes, source: str, post_id: str) -> str:
    data = json.dumps([source, post_id], ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hmac.new(key, data, hashlib.sha256).hexdigest()


def _local_conflict_labels(root: Path) -> dict:
    """Read only local archive metadata; never include the provider token."""
    import archive_md
    from secure_cookie_storage import _private_dir
    try:
        _, _, settings = _settings(root)
        archive = Path(settings['archive_dir'])
        if not archive.is_absolute() or archive.is_symlink():
            return {}
        runtime = root / 'runtime'
        _verify_real_directory(runtime)
        if _private_dir(runtime).parent != root:
            return {}
        token_config = json.loads(_private_text(runtime / 'xtuis.json'))
        token = token_config.get('token') if isinstance(token_config, dict) else None
        if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{4,160}', token):
            return {}
        def clean(value, limit):
            value = ''.join(' ' if unicodedata.category(c).startswith('C') else c for c in str(value or ''))
            value = ' '.join(value.split()).replace(token, '[已隐藏]')
            value = re.sub(r'(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])', '[已隐藏]', value)
            return value[:limit] or None
        labels = {}
        for entry in archive_md.read_entries(archive):
            if isinstance(entry,dict) and entry.get('source') and entry.get('id'):
                labels[(str(entry['source']),str(entry['id']))] = {
                    'local_title':clean(entry.get('title'),120),
                    'local_filename':clean(Path(str(entry.get('md_path') or '')).name,160)}
        return labels
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _conflicts(db: sqlite3.Connection, key: bytes, root: Path, details: bool) -> list[dict]:
    rows = db.execute("SELECT source,post_id,published_us FROM xtuis_post_policy WHERE state='revision_conflict' ORDER BY source,post_id").fetchall()
    labels = _local_conflict_labels(root) if details else {}
    result = []
    for row in rows:
        item={'conflict_id':_conflict_identifier(key, row['source'], row['post_id']),
              'platform':row['source'] if row['source'] in ('douyin','tonghuashun') else 'unknown'}
        if details:
            try:
                instant = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=int(row['published_us']))
                published = instant.astimezone(ZoneInfo('Asia/Shanghai')).isoformat(timespec='microseconds')
            except (TypeError, ValueError, OverflowError, OSError):
                published = None
            pending = db.execute("SELECT COUNT(*) FROM deliveries d WHERE d.source=? AND d.post_id=? AND d.status IN ('pending','baseline') AND NOT EXISTS (SELECT 1 FROM xtuis_items i WHERE i.client_id=d.client_id)",
                                 (row['source'],row['post_id'])).fetchone()[0]
            item.update(published_at_beijing=published, pending_parts=pending,
                        **labels.get((row['source'], row['post_id']), {'local_title':None,'local_filename':None}))
        result.append(item)
    if details:
        def label(item):
            return (item['platform'], item['published_at_beijing'], item['local_title'], item['local_filename'])
        counts = {label(item):sum(label(other)==label(item) for other in result) for item in result}
        for item in result:
            item['ambiguous'] = counts[label(item)] > 1
    return result


def list_revision_conflicts(root: Path = ROOT, *, local_details: bool = False) -> list[dict]:
    """List opaque local identifiers; never expose the title, body or post ID."""
    root = _safe_root(root)
    with _run_lock(root):
        db = _conflict_db(root)
        try:
            db.execute('BEGIN IMMEDIATE')
            key = _conflict_key(db)
            result = _conflicts(db, key, root, local_details)
            db.commit()
            return result
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()


def skip_revision_conflict(conflict_id: str, confirmed: bool, root: Path = ROOT) -> None:
    """Skip one explicitly selected post; retain all send and provider evidence."""
    if not confirmed or not isinstance(conflict_id, str) or not re.fullmatch(r'[0-9a-f]{64}', conflict_id):
        raise ValueError('请指定完整冲突标识并明确确认跳过该帖剩余分片。')
    root = _safe_root(root)
    with _run_lock(root):
        db = _conflict_db(root)
        try:
            db.execute('BEGIN IMMEDIATE')
            key = _conflict_key(db)
            rows = db.execute("SELECT source,post_id FROM xtuis_post_policy WHERE state='revision_conflict'").fetchall()
            matches = [row for row in rows if hmac.compare_digest(
                _conflict_identifier(key, row['source'], row['post_id']), conflict_id)]
            if len(matches) != 1:
                raise ValueError('冲突标识不存在或已经处理；请重新列出。')
            details = _conflicts(db, key, root, True)
            selected = next(item for item in details if hmac.compare_digest(item['conflict_id'], conflict_id))
            if selected['ambiguous']:
                raise ValueError('本机可显示的信息无法区分此冲突；请先恢复可辨认的归档。')
            # Do not change any pending/unknown provider event, even one for
            # another post: its eventual result could affect send ordering.
            if (db.execute("SELECT 1 FROM xtuis_events WHERE state IN ('sending','unknown','failed','dispatched','rate_limited') LIMIT 1").fetchone() or
                db.execute("SELECT 1 FROM xtuis_runtime WHERE name='status_query_inflight' LIMIT 1").fetchone()):
                raise ValueError('仍有未确认的推送事件，请先核对处理；没有跳过任何内容。')
            source, post_id = matches[0]['source'], matches[0]['post_id']
            db.execute('''CREATE TABLE IF NOT EXISTS xtuis_skipped_posts (
                source TEXT NOT NULL,post_id TEXT NOT NULL,reason TEXT NOT NULL,skipped_at REAL NOT NULL,
                PRIMARY KEY(source,post_id))''')
            db.execute("INSERT OR REPLACE INTO xtuis_skipped_posts VALUES (?,?,?,?)",
                       (source, post_id, 'revision_conflict_explicit_skip', time.time()))
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            exclusions = ' '.join(f'AND NOT EXISTS (SELECT 1 FROM {name} x WHERE x.client_id=deliveries.client_id)'
                                  for name in ('xtuis_items','pushplus_items','grok_webhook_items') if name in tables)
            db.execute("UPDATE deliveries SET status='revision_conflict_skipped',last_result=? WHERE source=? AND post_id=? AND status IN ('pending','baseline') " + exclusions,
                       (json.dumps({'reason':'revision_conflict_explicit_skip'}), source, post_id))
            changed = db.execute("UPDATE xtuis_post_policy SET state='revision_conflict_skipped' WHERE source=? AND post_id=? AND state='revision_conflict'",
                                 (source, post_id)).rowcount
            if changed != 1:
                raise ValueError('冲突状态已变化；没有跳过任何内容。')
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()
    print('已跳过该帖尚未发送的分片，已发送记录与服务商事件均已保留。')


def enable_xtuis(token: str, root: Path = ROOT) -> dict:
    """Enable only after an isolated local baseline and a durable fail-closed gate."""
    from setup_support import private_write
    import archive_md
    import change_tracking
    import monitor
    import multi_monitor
    import targets
    import xtuis
    root = _safe_root(root)
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{4,160}', token):
        raise ValueError('Token 格式无效。')
    with _run_lock(root):
        path, old_settings, settings = _settings(root)
        if settings['channel'] != 'none':
            raise ValueError('当前配置并非停用状态；请先停用后再启用。')
        gate = _ensure_push_gate(root)
        token_path = _safe_runtime(root) / 'xtuis.json'
        old_token = _private_text(token_path) if token_path.exists() else None
        if token_path.is_symlink():
            raise ValueError('Token 文件不安全。')
        previous_state = monitor.STATE
        try:
            monitor.STATE = root / 'state'
            db = monitor.connect()
        finally:
            monitor.STATE = previous_state
        committed = False
        try:
            with targets.configuration_lock(root / 'targets.json'):
                configured = targets.load_targets(root / 'targets.json', allow_empty=True)
                multi_monitor.ensure_target_schema(db)
                multi_monitor.set_active_targets(db, configured)
                xtuis._schema(db)
                unresolved = db.execute("SELECT 1 FROM xtuis_events WHERE state IN ('sending','unknown','failed','dispatched','rate_limited') LIMIT 1").fetchone()
                interrupted_query = db.execute("SELECT 1 FROM xtuis_runtime WHERE name='status_query_inflight' LIMIT 1").fetchone()
                revision_conflict = db.execute("SELECT 1 FROM xtuis_post_policy WHERE state='revision_conflict' LIMIT 1").fetchone()
                if unresolved or interrupted_query or revision_conflict:
                    raise ValueError('存在未确认或未处理的推送事件；请先核对并处理，不能自动重发。')
                archive_setting = settings.get('archive_dir')
                if not isinstance(archive_setting, str) or not Path(archive_setting).is_absolute():
                    raise ValueError('本地归档目录配置无效。')
                archive = Path(archive_setting)
                # Build the baseline from one current local snapshot, not stale
                # database revisions or files already deleted from disk.
                entries = archive_md.read_entries(archive)
                allowed = {(entry['source'], str(entry['id'])) for entry in entries
                           if isinstance(entry, dict) and entry.get('source') and entry.get('id')}
                previous_archive = monitor.ARCHIVE
                try:
                    monitor.ARCHIVE = archive
                    with db:
                        change_tracking.sync_entries(db, entries, monitor.message_parts)
                finally:
                    monitor.ARCHIVE = previous_archive
                db.execute('BEGIN IMMEDIATE')
                result = xtuis.initialize_policy(db, reset=True, schema_ready=True, allowed_posts=allowed)
                private_write(token_path, json.dumps({'token': token}, ensure_ascii=False))
                settings['channel'] = 'xtuis'
                private_write(path, json.dumps(settings, ensure_ascii=False, indent=2) + '\n')
                db.commit()
                committed = True
                # Last: the collector always checks this gate under run.lock.
                gate.unlink()
        except BaseException:
            if not committed:
                db.rollback()
                try:
                    private_write(path, old_settings)
                    if old_token is None:
                        token_path.unlink(missing_ok=True)
                    else:
                        private_write(token_path, old_token)
                except Exception:
                    # The durable gate stays in place if rollback is incomplete.
                    pass
            raise
        finally:
            db.close()
    print('已启用微信推送并建立本地基线；下一轮采集将检查今日符合条件的内容。')
    return result


def _diagnostic(text: str) -> str:
    stages = {'prepare', 'browser_launch', 'page_setup', 'navigation', 'wait_for_login', 'private_save', 'interactive_input'}
    kinds = {'Error', 'TypeError', 'TimeoutError', 'ProtocolError', 'TargetCloseError', 'AbortError'}
    prefix = 'YEREN_LOGIN_STATUS '
    for line in reversed((text or '').splitlines()):
        if not line.startswith(prefix) or len(line) > 1024:
            continue
        try:
            value = json.loads(line[len(prefix):])
        except ValueError:
            continue
        if isinstance(value, dict):
            stage = value.get('stage')
            kind = value.get('kind')
            stage = stage if isinstance(stage, str) and stage in stages else 'unknown'
            kind = kind if isinstance(kind, str) and kind in kinds else 'Error'
            return f' (stage={stage}, kind={kind}, cleanup_failed={str(value.get("cleanup_failed") is True).lower()})'
    return ''


def login_douyin(root: Path = ROOT) -> None:
    """Replace the session only after an interactive login succeeds.

    The helper validates private state and swaps the cookie atomically. Its
    sidecar lock is held only during replacement, not while the user scans.
    """
    root = _safe_root(root)
    settings_path = root / 'collector-settings.json'
    if settings_path.is_symlink() or not settings_path.is_file():
        raise ValueError('Installation settings are unavailable.')
    settings = json.loads(settings_path.read_text(encoding='utf-8'))
    if not isinstance(settings, dict):
        raise ValueError('Installation settings are invalid.')
    configured_node = settings.get('node_path') or ''
    if not isinstance(configured_node, str):
        raise ValueError('Configured Node.js is invalid.')
    node = configured_node or shutil.which('node') or shutil.which('node.exe')
    if not node or not Path(node).is_absolute() or not Path(node).is_file():
        raise ValueError('The configured Node.js executable is unavailable.')
    browser = settings.get('browser_path') or ''
    if not isinstance(browser, str):
        raise ValueError('Configured browser is invalid.')
    if browser and (not Path(browser).is_absolute() or not Path(browser).is_file()):
        raise ValueError('The configured browser executable is unavailable.')
    script = root / 'setup_douyin_login.cjs'
    if script.is_symlink() or not script.is_file() or not (root / 'state').is_dir():
        raise ValueError('The installation is incomplete.')
    env = os.environ.copy()
    env['LOCAL_CONTENT_MONITOR_STATE_DIR'] = str(root / 'state')
    env['LOCAL_MONITOR_DOUYIN_COOKIE_FILE'] = str(root / 'state' / 'douyin_cookie.txt')
    env['LOCAL_MONITOR_PYTHON_PATH'] = sys.executable
    env['PATH'] = os.pathsep.join([str(Path(node).parent), env.get('PATH', '')])
    if browser:
        env['LOCAL_MONITOR_CHROME_PATH'] = browser
    else:
        env.pop('LOCAL_MONITOR_CHROME_PATH', None)
    print('将打开本安装独立的抖音登录窗口，请本人扫码或完成验证。若窗口没有显示，请切换到 Chrome 或 Edge，在窗口列表中查找抖音页面。', file=sys.stderr, flush=True)
    from platform_support import run_douyin_login, is_private_file
    result = run_douyin_login(node, script, env)
    if result.returncode == 2:
        raise RuntimeError('抖音会话已更新，但临时浏览器资料清理失败；请检查本机 state 目录。')
    if result.returncode != 0:
        diagnostic = _diagnostic(result.stderr)
        if any('stage='+stage+',' in diagnostic for stage in ('browser_launch', 'page_setup', 'navigation', 'wait_for_login')):
            raise RuntimeError('抖音登录未完成；原有会话已保留，抖音采集保持暂停。' + diagnostic)
        if 'stage=interactive_input,' in diagnostic:
            raise RuntimeError('抖音登录未开始。请在本机交互终端运行，原有会话和采集状态均已保留。' + diagnostic)
        if 'stage=prepare,' in diagnostic:
            raise RuntimeError('抖音登录准备未完成；原有会话已保留，请检查本机采集状态。' + diagnostic)
        raise RuntimeError('抖音登录结果未确认，无法确定会话是否已更新；请检查临时浏览器资料和采集状态。' + diagnostic)
    if not is_private_file(root / 'state' / 'douyin_cookie.txt'):
        raise PermissionError('抖音会话权限未通过检查，请暂停使用并检查本机权限。')
    print('抖音会话已更新；后台任务未改动。是否采集成功须等待下一轮并检查采集状态。')


def main(argv=None) -> int:
    from platform_support import configure_console, console_json
    configure_console()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('login-douyin', 'enable-xtuis', 'disable-xtuis',
                                           'author-status', 'list-revision-conflicts', 'skip-revision-conflict',
                                           'export-html'))
    parser.add_argument('--xtuis-token-file', type=Path, help='受限权限的本机 Token 文件；不要在命令行写入 Token。')
    parser.add_argument('--conflict-id', help='list-revision-conflicts 给出的完整脱敏标识。')
    parser.add_argument('--confirm-skip-remaining', action='store_true', help='明确确认跳过所选帖子的剩余分片。')
    parser.add_argument('--local-details', action='store_true', help='在本机显示作者或冲突的可辨认信息。')
    parser.add_argument('--output', type=Path, help='export-html 的输出文件，默认 <归档>/index.html。')
    parser.add_argument('--embed-images', action='store_true', help='export-html 把配图内嵌，生成真正单文件。')
    args = parser.parse_args(argv)
    try:
        if args.xtuis_token_file and args.action != 'enable-xtuis':
            raise ValueError('Token 文件选项仅可用于启用微信推送。')
        if (args.conflict_id or args.confirm_skip_remaining) and args.action != 'skip-revision-conflict':
            raise ValueError('冲突处理参数仅可用于跳过指定冲突。')
        if args.local_details and args.action not in ('list-revision-conflicts', 'author-status'):
            raise ValueError('详情选项仅可用于列出作者状态或冲突。')
        if (args.output or args.embed_images) and args.action != 'export-html':
            raise ValueError('导出选项仅可用于 export-html。')
        if args.action == 'login-douyin':
            login_douyin()
        elif args.action == 'disable-xtuis':
            disable_xtuis()
        elif args.action == 'enable-xtuis':
            enable_xtuis(_acquire_xtuis_token(args.xtuis_token_file))
        elif args.action == 'author-status':
            print(console_json(author_status(local_details=args.local_details)))
        elif args.action == 'list-revision-conflicts':
            print(console_json({'conflicts':list_revision_conflicts(local_details=args.local_details)}))
        elif args.action == 'skip-revision-conflict':
            skip_revision_conflict(args.conflict_id, args.confirm_skip_remaining)
        elif args.action == 'export-html':
            from export_html import build as build_html
            print(console_json(build_html(_archive_root(), args.output, embed_images=args.embed_images)))
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        # Only fixed error messages and allowlisted diagnostic fields are emitted.
        if isinstance(exc, subprocess.TimeoutExpired):
            message = '登录超时，无法确定会话是否已更新；请检查临时浏览器和采集状态。'
        elif isinstance(exc, (ValueError, RuntimeError, PermissionError)):
            message = str(exc)
        else:
            message = '维护操作未完成；请检查本机安装、依赖和权限，推送状态需要核对。'
        print(message, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
