"""Push maintenance uses synthetic data; no provider or browser is contacted."""
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from types import SimpleNamespace

import archive_md
import maintain
import monitor
import multi_monitor
import platform_support
import setup_support
import xtuis


class PushMaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        if os.name == 'nt':
            # A Windows mkdir mode does not protect the inherited DACL. The
            # maintenance code deliberately verifies its installation root.
            from secure_cookie_storage import prepare_private_directory
            prepare_private_directory(self.root)
        self.state = self.root / 'state'; self.state.mkdir(mode=0o700)
        if os.name == 'nt':
            prepare_private_directory(self.state)
        self.settings = self.root / 'collector-settings.json'
        self.settings.write_text(json.dumps({'channel':'none','archive_dir':str(self.root/'archive')}), encoding='utf-8')
        self.targets = self.root / 'targets.json'
        self.targets.write_text(json.dumps([{'platform':'douyin','account_id':'synthetic'}]), encoding='utf-8')
        if os.name != 'nt':
            self.settings.chmod(0o600); self.targets.chmod(0o600)
        self.token_path = self.root / 'runtime' / 'xtuis.json'
        self.gate = self.state / 'push-disabled'

    def test_token_input_rejects_missing_or_broken_terminal_streams(self):
        class TTY:
            def isatty(self): return True
        class Broken:
            def isatty(self): raise ValueError('closed')
        for stdin, stderr in ((None, TTY()), (TTY(), None), (None, None), (Broken(), TTY())):
            with self.subTest(stdin=type(stdin).__name__, stderr=type(stderr).__name__):
                with patch.object(maintain.sys, 'stdin', stdin), patch.object(maintain.sys, 'stderr', stderr), \
                     patch.object(maintain.getpass, 'getpass') as secret_input:
                    with self.assertRaisesRegex(ValueError, '安全终端'):
                        maintain._acquire_xtuis_token(None)
                    secret_input.assert_not_called()

    def seed(self, *, recent_state='pending'):
        with patch.object(monitor, 'STATE', self.state):
            db = monitor.connect()
        multi_monitor.ensure_target_schema(db)
        multi_monitor.set_active_targets(db, [{'platform':'douyin','account_id':'synthetic'}])
        xtuis._schema(db)
        now = datetime.now(timezone.utc)
        local = now.astimezone(__import__('zoneinfo').ZoneInfo('Asia/Shanghai'))
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        elapsed = local - midnight
        records = []
        for post, fraction in (('older', .25), ('newest', .5)):
            stamp = (midnight + elapsed * fraction).isoformat()
            records.append({'source':'douyin', 'target_id':'synthetic', 'id':post,
                            'author':'synthetic', 'title':post, 'text':'synthetic-'+post,
                            'url':'https://example.invalid/'+post, 'published_at':stamp,
                            'images':[], 'identity_basis':'response_sec_uid'})
        with patch.object(monitor, 'ARCHIVE', self.root/'archive'), patch.object(monitor, 'STATE', self.state):
            multi_monitor._persist_page(db, {'platform':'douyin','account_id':'synthetic'},
                                        {'records':records, 'continuity':'complete', 'complete':True}, requested_cursor=None)
            monitor.sync_markdown(db)
        if recent_state != 'pending':
            db.execute("UPDATE deliveries SET status=? WHERE post_id='newest'", (recent_state,))
        db.commit()
        return db

    def test_first_enable_uses_local_latest_only_and_never_sends(self):
        db=self.seed(); db.close()
        with patch.object(xtuis, '_post', side_effect=AssertionError('network')), redirect_stdout(io.StringIO()):
            result=maintain.enable_xtuis('synthetic-token', self.root)
        self.assertEqual(result['selected'],1)
        self.assertEqual(json.loads(self.settings.read_text())['channel'],'xtuis')
        self.assertFalse(self.gate.exists())
        self.assertTrue(platform_support.is_private_file(self.token_path))
        db=sqlite3.connect(self.state/'monitor.sqlite3')
        self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT post_id FROM xtuis_post_policy WHERE state='queued'").fetchall(), [('newest',)])
        self.assertEqual(db.execute('SELECT count(*) FROM xtuis_events').fetchone()[0],0)

    def test_disable_waits_for_inflight_run_before_returning(self):
        settings=json.loads(self.settings.read_text()); settings['channel']='xtuis'
        self.settings.write_text(json.dumps(settings))
        done=threading.Event(); attempting=threading.Event(); failures=[]
        acquire=platform_support.acquire_file_lock
        def observed_acquire(handle, *args, **kwargs):
            # Signal only after all prior ACL checks have completed, so the
            # assertion actually observes an attempt to acquire the lock.
            attempting.set()
            return acquire(handle, *args, **kwargs)
        def disable():
            try:
                with redirect_stdout(io.StringIO()): maintain.disable_xtuis(self.root)
            except BaseException as exc: failures.append(exc)
            finally: done.set()
        worker=threading.Thread(target=disable, daemon=True)
        with patch.object(platform_support, 'acquire_file_lock', side_effect=observed_acquire):
            try:
                with (self.state/'run.lock').open('a+') as handle:
                    acquire(handle)
                    worker.start()
                    # Windows performs real PowerShell ACL verification before
                    # reaching the lock; allow slower CI without masking a hang.
                    self.assertTrue(attempting.wait(30 if os.name == 'nt' else 5),
                                    f'Worker did not reach the lock: {failures}')
                    self.assertFalse(done.wait(.25))
                    self.assertFalse(self.gate.exists())
            finally:
                if worker.ident is not None:
                    worker.join(timeout=45 if os.name == 'nt' else 10)
        self.assertTrue(done.is_set()); self.assertEqual(failures,[])
        self.assertTrue(self.gate.exists())
        self.assertEqual(json.loads(self.settings.read_text())['channel'],'none')

    def test_reenable_rebases_latest_but_keeps_sent_dedup(self):
        db=self.seed(recent_state='accepted')
        xtuis.initialize_policy(db)
        db.close()
        with redirect_stdout(io.StringIO()): result=maintain.enable_xtuis('synthetic-token',self.root)
        self.assertEqual(result['selected'],0)
        db=sqlite3.connect(self.state/'monitor.sqlite3'); self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT count(*) FROM xtuis_post_policy WHERE state='queued'").fetchone()[0],0)
        self.assertEqual(db.execute("SELECT status FROM deliveries WHERE post_id='newest'").fetchone()[0],'accepted')

    def test_unresolved_event_prevents_reenable_and_retains_gate(self):
        db=self.seed()
        db.execute("INSERT INTO xtuis_events(event_id,kind,account_id,state,created_at,changed_at) VALUES('synthetic','post','x','unknown',1,1)")
        db.commit(); db.close()
        with self.assertRaisesRegex(ValueError,'未确认'):
            maintain.enable_xtuis('synthetic-token',self.root)
        self.assertTrue(self.gate.exists())
        self.assertEqual(json.loads(self.settings.read_text())['channel'],'none')
        self.assertFalse(self.token_path.exists())

    def test_failed_settings_write_rolls_back_config_token_and_baseline(self):
        db=self.seed(); xtuis.initialize_policy(db)
        before=db.execute('SELECT source,post_id,state,published_us,revision FROM xtuis_post_policy ORDER BY post_id').fetchall()
        before=[tuple(row) for row in before]; db.close()
        self.token_path.parent.mkdir()
        setup_support.private_write(self.token_path, json.dumps({'token':'synthetic-old'}))
        original=setup_support.private_write
        def fail_activation(path,text):
            if path == self.settings and '"channel": "xtuis"' in text:
                raise OSError('synthetic failure')
            return original(path,text)
        with patch.object(setup_support,'private_write',side_effect=fail_activation):
            with self.assertRaises(OSError): maintain.enable_xtuis('synthetic-new',self.root)
        self.assertTrue(self.gate.exists())
        self.assertEqual(json.loads(self.settings.read_text())['channel'],'none')
        self.assertEqual(json.loads(self.token_path.read_text())['token'],'synthetic-old')
        db=sqlite3.connect(self.state/'monitor.sqlite3'); self.addCleanup(db.close)
        self.assertEqual(db.execute('SELECT source,post_id,state,published_us,revision FROM xtuis_post_policy ORDER BY post_id').fetchall(), before)

    def test_durable_gate_disables_installed_and_manual_push(self):
        settings=json.loads(self.settings.read_text()); settings['channel']='xtuis'
        self.settings.write_text(json.dumps(settings))
        setup_support.private_write(self.gate,'disabled\n')
        db=sqlite3.connect(':memory:')
        observed=[]
        def capture(db, args): observed.append(args.xtuis); return 0
        for arguments in (['--installed-settings',str(self.settings)], ['--xtuis']):
            with patch.object(monitor,'STATE',self.state), patch.object(multi_monitor,'ROOT',self.root), \
                 patch.object(multi_monitor,'TARGETS_FILE',self.targets), \
                 patch.object(monitor,'connect',side_effect=lambda:sqlite3.connect(':memory:')), \
                 patch.object(multi_monitor,'_run_configured',side_effect=capture), \
                 patch('sys.argv',['multi_monitor.py',*arguments]):
                self.assertEqual(multi_monitor.main(),0)
        db.close()
        self.assertEqual(observed,[False,False])

    def test_disabled_gate_blocks_manual_test_message(self):
        setup_support.private_write(self.gate, 'disabled\n')
        with patch.object(monitor, 'STATE', self.state), \
             patch.object(monitor, 'connect', side_effect=lambda: sqlite3.connect(':memory:')), \
             patch.object(xtuis, 'send_test', side_effect=AssertionError('network')), \
             patch('sys.argv', ['xtuis.py', 'test']), redirect_stdout(io.StringIO()):
            self.assertEqual(xtuis.main(), 1)

    def test_runtime_symlink_cannot_overwrite_external_token(self):
        outside = self.root / 'outside'; outside.mkdir(mode=0o700)
        external_token = outside / 'xtuis.json'; external_token.write_text('synthetic-original')
        if os.name != 'nt': external_token.chmod(0o600)
        try:
            (self.root / 'runtime').symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('directory symlinks unavailable')
        with self.assertRaises(ValueError):
            maintain.enable_xtuis('synthetic-token', self.root)
        self.assertEqual(external_token.read_text(), 'synthetic-original')
        self.assertEqual(json.loads(self.settings.read_text())['channel'], 'none')

    def test_reparse_directory_is_rejected_without_following(self):
        fake = SimpleNamespace(lstat=lambda:SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_file_attributes=0x400),
                               is_symlink=lambda:False)
        with self.assertRaises(ValueError): maintain._verify_real_directory(fake)

    def test_edit_before_enable_uses_current_archive_revision(self):
        db=self.seed(); db.close()
        entries=archive_md.read_entries(self.root/'archive')
        latest=next(Path(item['md_path']) for item in entries if item['id']=='newest')
        text=latest.read_text(encoding='utf-8')
        self.assertIn('synthetic-newest',text)
        latest.write_text(text.replace('synthetic-newest','synthetic-edited'),encoding='utf-8')
        with redirect_stdout(io.StringIO()): result=maintain.enable_xtuis('synthetic-token',self.root)
        self.assertEqual(result['selected'],1)
        db=sqlite3.connect(self.state/'monitor.sqlite3'); db.row_factory=sqlite3.Row; self.addCleanup(db.close)
        rows=xtuis._policy_select(db,allowed_posts=xtuis.local_visible(db,self.root/'archive'))
        self.assertTrue(rows)
        self.assertIn('synthetic-edited', ''.join(row['payload'] for row in rows))
        self.assertNotIn('synthetic-newest', ''.join(row['payload'] for row in rows))

    def test_deleted_file_before_enable_is_not_selected(self):
        db=self.seed(); db.close()
        entries=archive_md.read_entries(self.root/'archive')
        next(Path(item['md_path']) for item in entries if item['id']=='newest').unlink()
        with redirect_stdout(io.StringIO()): result=maintain.enable_xtuis('synthetic-token',self.root)
        self.assertEqual(result['selected'],1)
        db=sqlite3.connect(self.state/'monitor.sqlite3'); self.addCleanup(db.close)
        self.assertEqual(db.execute("SELECT post_id FROM xtuis_post_policy WHERE state='queued'").fetchall(), [('older',)])

    def test_delete_after_enable_prevents_sending(self):
        db=self.seed(); db.close()
        with redirect_stdout(io.StringIO()): maintain.enable_xtuis('synthetic-token',self.root)
        entries=archive_md.read_entries(self.root/'archive')
        next(Path(item['md_path']) for item in entries if item['id']=='newest').unlink()
        db=sqlite3.connect(self.state/'monitor.sqlite3'); db.row_factory=sqlite3.Row; self.addCleanup(db.close)
        with patch.object(xtuis,'check_events',return_value={}), patch.object(xtuis,'_post',side_effect=AssertionError('network')):
            result=xtuis.run(db,{'token':'synthetic-token'},archive_root=self.root/'archive')
        self.assertEqual(result['send']['state'],'idle')
        self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_events').fetchone()[0],0)

    def test_edit_after_selection_is_rechecked_before_network(self):
        db=self.seed(); db.close()
        with redirect_stdout(io.StringIO()): maintain.enable_xtuis('synthetic-token',self.root)
        entries=archive_md.read_entries(self.root/'archive')
        latest=next(Path(item['md_path']) for item in entries if item['id']=='newest')
        db=sqlite3.connect(self.state/'monitor.sqlite3'); db.row_factory=sqlite3.Row; self.addCleanup(db.close)
        original=xtuis.local_visible; calls=[]
        def mutate(db,root):
            calls.append(1)
            if len(calls)==2:
                content=latest.read_text(encoding='utf-8')
                latest.write_text(content.replace('synthetic-newest','synthetic-edited'),encoding='utf-8')
            return original(db,root)
        with patch.object(xtuis,'check_events',return_value={}), patch.object(xtuis,'local_visible',side_effect=mutate), \
             patch.object(xtuis,'_post',side_effect=AssertionError('network')):
            result=xtuis.run(db,{'token':'synthetic-token'},archive_root=self.root/'archive')
        self.assertEqual(result['send']['state'],'expired_unsent')
        self.assertEqual(len(calls),2)

    def test_push_credential_failure_does_not_prevent_local_collection(self):
        db=self.seed(); self.addCleanup(db.close)
        args=SimpleNamespace(targets=self.targets,xtuis=True,scan_only=False)
        fetched=[{'ok':True,'history_state':'complete'}]
        with patch.object(monitor,'sync_markdown',return_value={'files':1}), \
             patch.object(multi_monitor,'collect_targets',return_value=fetched) as collect, \
             patch.object(xtuis,'credentials',side_effect=ValueError('synthetic-secret')), \
             redirect_stdout(io.StringIO()) as output:
            self.assertEqual(multi_monitor._run_configured(db,args),1)
        collect.assert_called_once()
        self.assertEqual(json.loads(output.getvalue())['push']['state'],'error')
        self.assertNotIn('synthetic-secret',output.getvalue())

    def test_invalid_push_channel_does_not_block_collection_or_send(self):
        self.seed().close()
        for raw in ('{"channel":"synthetic-secret"}', '{}', '{invalid-json'):
            with self.subTest(settings=raw):
                self.settings.write_text(raw, encoding='utf-8')
                fetched=[{'ok':True,'history_state':'complete'}]
                with patch.object(monitor,'STATE',self.state), patch.object(multi_monitor,'ROOT',self.root), \
                     patch.object(multi_monitor,'TARGETS_FILE',self.targets), \
                     patch.object(monitor,'sync_markdown',return_value={'files':1}), \
                     patch.object(multi_monitor,'collect_targets',return_value=fetched) as collect, \
                     patch.object(xtuis,'credentials',side_effect=AssertionError('must not send')) as credentials, \
                     patch('sys.argv',['multi_monitor.py','--installed-settings',str(self.settings)]), \
                     redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(multi_monitor.main(),1)
                collect.assert_called_once()
                credentials.assert_not_called()
                report=json.loads(output.getvalue())
                self.assertEqual(report['push'],{'state':'error','error_kind':'InvalidChannelConfiguration'})
                self.assertNotIn('synthetic-secret',output.getvalue())


if __name__ == '__main__':
    unittest.main()
