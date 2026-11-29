"""Isolated multi-author collection: no cookies, platform requests or pushes."""
import json
import io
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import multi_monitor
import xtuis
from platform_support import is_private_file


def complete_page(records):
    return {'records': records, 'complete': True, 'continuity': 'complete',
            'next_cursor': None, 'reason': None}


class MultiAuthorCollectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE source_health
            (source TEXT PRIMARY KEY,last_attempt TEXT,last_success TEXT,count INTEGER,error TEXT);
            CREATE TABLE posts(source TEXT,id TEXT,data TEXT,discovered_at TEXT,PRIMARY KEY(source,id));''')
        self.targets = [
            {"platform": "douyin", "account_id": "author_A", "name": "甲"},
            {"platform": "douyin", "account_id": "author_B", "name": "乙"},
        ]

    def collect(self, fetch):
        collector = Mock()
        def fetch_page(*, target, cursor):
            self.assertIsNone(cursor)
            known = {r[0] for r in self.db.execute(
                "SELECT post_id FROM monitor_target_posts WHERE source=? AND target_id=? AND state='saved'",
                (target['platform'], target['account_id']))}
            return complete_page(fetch(known, target=target))
        collector.fetch_page.side_effect = fetch_page
        archived = Mock(return_value={"created": 1, "updated": 0, "errors": []})
        with patch.object(multi_monitor.monitor, 'STATE', self.root), \
             patch.object(multi_monitor.monitor, 'ARCHIVE', self.root / 'archive'), \
             patch.object(multi_monitor.importlib, 'import_module', return_value=collector), \
             patch.object(multi_monitor.archive_md, 'sync_source_records', archived), \
             patch.object(multi_monitor.time, 'sleep'):
            results = multi_monitor.collect_targets(self.db, self.targets)
        return results, collector, archived

    def test_accounts_get_separate_cursors_and_snapshots(self):
        seen = []
        def fetch(known, *, target):
            seen.append((target['account_id'], set(known)))
            return [{"source": "douyin", "target_id": target['account_id'],
                     "id": 'post-' + target['account_id'], "author": target['name'],
                     "published_at": "2026-11-27T09:00:00+08:00"}]
        result, _, archived = self.collect(fetch)
        self.assertTrue(all(item['ok'] for item in result))
        self.assertEqual(seen, [('author_A', set()), ('author_B', set())])
        self.assertEqual(archived.call_count, 2)
        files = list(self.root.glob('target_*_latest.json'))
        self.assertEqual(len(files), 2)
        self.assertTrue(all(is_private_file(p) for p in files))
        saved = {json.loads(p.read_text(encoding='utf-8'))[0]['target_id'] for p in files}
        self.assertEqual(saved, {'author_A', 'author_B'})
        seen.clear()
        self.collect(fetch)
        self.assertEqual(seen, [('author_A', {'post-author_A'}), ('author_B', {'post-author_B'})])

    def test_wrong_account_rejected_and_other_account_continues(self):
        def fetch(known, *, target):
            return [{"source": "douyin", "target_id": 'wrong' if target['account_id']=='author_A' else 'author_B',
                     "id": 'post', "author": "作者", "published_at": "2026-11-27T09:00:00+08:00"}]
        results, _, archived = self.collect(fetch)
        self.assertEqual([r['ok'] for r in results], [False, True])
        self.assertEqual(archived.call_count, 1)
        rows = self.db.execute('SELECT target_id,state FROM monitor_target_health ORDER BY target_id').fetchall()
        self.assertEqual([tuple(row) for row in rows], [('author_A', 'error'), ('author_B', 'ok')])
        source = self.db.execute('SELECT error FROM source_health WHERE source=?', ('douyin',)).fetchone()
        self.assertEqual(source['error'], 'one_or_more_targets_need_attention')

    def test_empty_result_is_not_claimed_as_verified_account(self):
        results, _, archived = self.collect(lambda known, *, target: [])
        self.assertTrue(all(item['state'] == 'empty_unverified' for item in results))
        self.assertFalse(any(item['ok'] for item in results))
        archived.assert_not_called()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM monitor_target_posts WHERE state='saved'").fetchone()[0], 0)

    def test_archive_failure_does_not_mark_post_as_known(self):
        records = [{"source": "douyin", "target_id": "author_A", "id": "post-A", "author": "甲"}]
        collector = Mock()
        collector.fetch_page.return_value = complete_page(records)
        with patch.object(multi_monitor.monitor, 'STATE', self.root), \
             patch.object(multi_monitor.monitor, 'ARCHIVE', self.root / 'archive'), \
             patch.object(multi_monitor.importlib, 'import_module', return_value=collector), \
             patch.object(multi_monitor.archive_md, 'sync_source_records', return_value={'errors': ['failure']}):
            result = multi_monitor.collect_targets(self.db, self.targets[:1])
        self.assertEqual(result[0]['state'], 'error')
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM monitor_target_posts WHERE state='saved'").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT state FROM monitor_target_posts WHERE post_id='post-A'").fetchone()[0], 'reserved')

    def test_snapshot_uses_cross_platform_private_file_helper_before_writing(self):
        dest = self.root / 'snapshot.json'
        observed = []
        def private_file(path, *, fd):
            observed.append((path.stat().st_size, isinstance(fd, int)))
        with patch.object(multi_monitor, 'prepare_private_output', side_effect=private_file):
            multi_monitor._write_snapshot(dest, [{'source': 'douyin'}])
        self.assertEqual(observed, [(0, True)])
        self.assertEqual(json.loads(dest.read_text()), [{'source': 'douyin'}])

    def test_cold_start_two_authors_write_local_archives_without_forwarding(self):
        config = self.root / 'targets.json'
        config.write_text(json.dumps(self.targets), encoding='utf-8')
        def fetch(known, *, target):
            return [{"source": "douyin", "target_id": target['account_id'],
                     "id": 'post-' + target['account_id'], "author": target['name'],
                     "title": '标题', "text": '测试正文', "images": [],
                     "url": 'https://example.com/' + target['account_id'],
                     "published_at": '2026-11-27T09:00:00+08:00'}]
        collector = Mock()
        collector.fetch_page.side_effect = lambda *, target, cursor: complete_page(fetch(set(), target=target))
        original_import = multi_monitor.importlib.import_module
        def load(name, *args, **kwargs):
            return collector if name == 'douyin_fetch' else original_import(name, *args, **kwargs)
        output = io.StringIO()
        with patch.object(multi_monitor.monitor, 'STATE', self.root / 'state'), \
             patch.object(multi_monitor.monitor, 'ARCHIVE', self.root / 'archive'), \
             patch.object(multi_monitor.importlib, 'import_module', side_effect=load), \
             patch.object(multi_monitor.time, 'sleep'), \
             patch.object(sys, 'argv', ['multi_monitor.py', '--targets', str(config), '--quiet']), \
             redirect_stdout(output):
            code = multi_monitor.main()
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report['push']['state'], 'disabled')
        self.assertEqual(len(report['targets']), 2)
        self.assertTrue(all(item['ok'] for item in report['targets']))
        self.assertEqual(len(list((self.root / 'archive').glob('*.md'))), 2)
        with closing(sqlite3.connect(self.root / 'state/monitor.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM posts').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM monitor_target_posts').fetchone()[0], 2)

    def test_first_forwarding_run_initializes_from_local_collected_records(self):
        config = self.root / 'targets.json'
        config.write_text(json.dumps(self.targets), encoding='utf-8')
        def fetch(known, *, target):
            minute = '00' if target['account_id'] == 'author_A' else '01'
            return [{"source": "douyin", "target_id": target['account_id'],
                     "id": 'post-' + target['account_id'], "author": target['name'],
                     "title": '标题', "text": '测试正文', "images": [],
                     "url": 'https://example.com/' + target['account_id'],
                     "published_at": f'2026-11-27T09:{minute}:00+08:00'}]
        collector = Mock()
        collector.fetch_page.side_effect = lambda *, target, cursor: complete_page(fetch(set(), target=target))
        original_import = multi_monitor.importlib.import_module
        def load(name, *args, **kwargs):
            return collector if name == 'douyin_fetch' else original_import(name, *args, **kwargs)
        fixed = datetime.fromisoformat('2026-11-27T09:05:00+08:00')
        with patch.object(multi_monitor.monitor, 'STATE', self.root / 'state'), \
             patch.object(multi_monitor.monitor, 'ARCHIVE', self.root / 'archive'), \
             patch.object(multi_monitor.importlib, 'import_module', side_effect=load), \
             patch.object(multi_monitor.time, 'sleep'), \
             patch.object(xtuis, 'credentials', return_value={'token': 'synthetic'}), \
             patch.object(xtuis, '_policy_clock', side_effect=lambda now=None: now or fixed), \
             patch.object(xtuis, 'run', return_value={'send': {'state': 'test_only'}}), \
             patch.object(sys, 'argv', ['multi_monitor.py', '--targets', str(config), '--xtuis']), \
             redirect_stdout(io.StringIO()):
            code = multi_monitor.main()
        self.assertEqual(code, 0)
        with closing(sqlite3.connect(self.root / 'state/monitor.sqlite3')) as db:
            states = dict(db.execute('SELECT post_id,state FROM xtuis_post_policy'))
        self.assertEqual(states, {'post-author_A': 'skipped', 'post-author_B': 'queued'})

    def test_no_active_targets_keeps_forwarding_quiet(self):
        config = self.root / 'targets.json'
        config.write_text('[]', encoding='utf-8')
        output = io.StringIO()
        with patch.object(multi_monitor.monitor, 'STATE', self.root / 'state'), \
             patch.object(multi_monitor.monitor, 'ARCHIVE', self.root / 'archive'), \
             patch.object(xtuis, 'credentials', side_effect=AssertionError('should not access credentials')), \
             patch.object(xtuis, 'run', side_effect=AssertionError('should not push')), \
             patch.object(sys, 'argv', ['multi_monitor.py', '--targets', str(config), '--xtuis']), \
             redirect_stdout(output):
            code = multi_monitor.main()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())['push']['state'], 'paused_no_targets')

    def test_first_forwarding_uses_successful_local_records_when_one_target_fails(self):
        config = self.root / 'targets.json'
        config.write_text(json.dumps(self.targets), encoding='utf-8')
        def fetch(known, *, target):
            if target['account_id'] == 'author_A':
                raise RuntimeError('simulated failure')
            return [{"source": "douyin", "target_id": target['account_id'],
                     "id": 'post-B', "author": target['name'], "title": '标题',
                     "text": '测试正文', "images": [], "url": 'https://example.com/B',
                     "published_at": '2026-11-27T09:01:00+08:00'}]
        collector = Mock()
        collector.fetch_page.side_effect = lambda *, target, cursor: complete_page(fetch(set(), target=target))
        original_import = multi_monitor.importlib.import_module
        def load(name, *args, **kwargs):
            return collector if name == 'douyin_fetch' else original_import(name, *args, **kwargs)
        output = io.StringIO()
        fixed = datetime.fromisoformat('2026-11-27T09:05:00+08:00')
        with patch.object(multi_monitor.monitor, 'STATE', self.root / 'state'), \
             patch.object(multi_monitor.monitor, 'ARCHIVE', self.root / 'archive'), \
             patch.object(multi_monitor.importlib, 'import_module', side_effect=load), \
             patch.object(multi_monitor.time, 'sleep'), \
             patch.object(xtuis, 'credentials', return_value={'token': 'synthetic'}), \
             patch.object(xtuis, '_policy_clock', side_effect=lambda now=None: now or fixed), \
             patch.object(xtuis, 'run', return_value={'state': 'checked_locally'}) as send, \
             patch.object(sys, 'argv', ['multi_monitor.py', '--targets', str(config), '--xtuis']), \
             redirect_stdout(output):
            code = multi_monitor.main()
        self.assertEqual(code, 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report['push']['state'], 'checked_locally')
        self.assertEqual([r['state'] for r in report['targets']], ['error', 'ok'])
        send.assert_called_once()
        with closing(sqlite3.connect(self.root / 'state/monitor.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_policy_state').fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT post_id FROM xtuis_post_policy WHERE state='queued'").fetchone()[0], 'post-B')

    def test_first_forwarding_uses_safe_post_despite_head_ownership_conflict(self):
        config = self.root / 'targets.json'
        config.write_text(json.dumps(self.targets), encoding='utf-8')
        def record(target_id, post_id):
            return {'source':'douyin','target_id':target_id,'id':post_id,'author':target_id,
                    'title':post_id,'text':'synthetic text','images':[],
                    'url':'https://example.invalid/'+post_id,'published_at':'2026-11-27T09:00:00+08:00'}
        collector=Mock()
        collector.fetch_page.side_effect=lambda *, target, cursor: complete_page(
            [record('author_A','collision'),record('author_A','safe')]
            if target['account_id']=='author_A' else [record('author_B','collision')])
        original_import=multi_monitor.importlib.import_module
        def load(name,*args,**kwargs):
            return collector if name=='douyin_fetch' else original_import(name,*args,**kwargs)
        output=io.StringIO()
        fixed=datetime.fromisoformat('2026-11-27T09:05:00+08:00')
        with patch.object(multi_monitor.monitor,'STATE',self.root/'state'), \
             patch.object(multi_monitor.monitor,'ARCHIVE',self.root/'archive'), \
             patch.object(multi_monitor.importlib,'import_module',side_effect=load), \
             patch.object(multi_monitor.time,'sleep'), \
             patch.object(xtuis,'credentials',return_value={'token':'synthetic'}), \
             patch.object(xtuis,'_policy_clock',side_effect=lambda now=None:now or fixed), \
             patch.object(xtuis,'run',return_value={'state':'checked_locally'}) as send, \
             patch.object(sys,'argv',['multi_monitor.py','--targets',str(config),'--xtuis']), \
             redirect_stdout(output):
            with closing(multi_monitor.monitor.connect()) as db:
                multi_monitor.ensure_target_schema(db)
                db.execute("INSERT INTO monitor_target_posts VALUES ('douyin','author_B','collision','saved')")
                db.commit()
            code=multi_monitor.main()
        report=json.loads(output.getvalue())
        self.assertEqual(code,1)
        self.assertEqual(report['push']['state'],'checked_locally')
        self.assertEqual(report['targets'][0]['ownership_conflicts'],1)
        send.assert_called_once()
        with closing(sqlite3.connect(self.root/'state/monitor.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_policy_state').fetchone()[0],1)
            self.assertEqual(db.execute("SELECT state FROM monitor_target_posts WHERE post_id='safe'").fetchone()[0],'saved')
            self.assertEqual(db.execute("SELECT post_id FROM xtuis_post_policy WHERE state='queued'").fetchone()[0],'safe')

    def test_empty_author_does_not_block_latest_local_post_for_another_author(self):
        config = self.root / 'targets.json'
        config.write_text(json.dumps(self.targets), encoding='utf-8')
        def fetch(*, target, cursor):
            if target['account_id'] == 'author_A':
                return complete_page([])
            return complete_page([
                {'source':'douyin','target_id':'author_B','id':post_id,'author':'乙',
                 'title':post_id,'text':'synthetic','images':[],
                 'url':'https://example.invalid/'+post_id,'published_at':stamp}
                for post_id,stamp in [('older','2026-11-27T09:00:00+08:00'),
                                      ('latest','2026-11-27T09:01:00+08:00')]])
        collector=Mock(); collector.fetch_page.side_effect=fetch
        original_import=multi_monitor.importlib.import_module
        def load(name,*args,**kwargs):
            return collector if name == 'douyin_fetch' else original_import(name,*args,**kwargs)
        fixed=datetime.fromisoformat('2026-11-27T09:05:00+08:00')
        output=io.StringIO()
        with patch.object(multi_monitor.monitor,'STATE',self.root/'state'), \
             patch.object(multi_monitor.monitor,'ARCHIVE',self.root/'archive'), \
             patch.object(multi_monitor.importlib,'import_module',side_effect=load), \
             patch.object(multi_monitor.time,'sleep'), \
             patch.object(xtuis,'credentials',return_value={'token':'synthetic'}), \
             patch.object(xtuis,'_policy_clock',side_effect=lambda now=None: now or fixed), \
             patch.object(xtuis,'run',return_value={'state':'checked_locally'}), \
             patch.object(sys,'argv',['multi_monitor.py','--targets',str(config),'--xtuis']), \
             redirect_stdout(output):
            code=multi_monitor.main()
        report=json.loads(output.getvalue())
        self.assertEqual(code,1)
        self.assertEqual([r['state'] for r in report['targets']], ['empty_unverified','ok'])
        self.assertEqual(report['push']['state'],'checked_locally')
        with closing(sqlite3.connect(self.root/'state/monitor.sqlite3')) as db:
            self.assertEqual(dict(db.execute('SELECT post_id,state FROM xtuis_post_policy')),
                             {'older':'skipped','latest':'queued'})

    def test_all_initial_sources_fail_recovery_never_backfills_old_posts(self):
        config=self.root/'targets.json'
        config.write_text(json.dumps(self.targets[:1]),encoding='utf-8')
        clock=[datetime.fromisoformat('2026-11-27T09:05:00+08:00')]
        failed=[True]
        def fetch(*,target,cursor):
            if failed[0]:
                raise RuntimeError('synthetic source failure')
            return complete_page([
                {'source':'douyin','target_id':'author_A','id':post_id,'author':'甲',
                 'title':post_id,'text':'synthetic','images':[],
                 'url':'https://example.invalid/'+post_id,'published_at':stamp}
                for post_id,stamp in [('old','2026-11-27T09:04:00+08:00'),
                                      ('new','2026-11-27T09:06:00+08:00')]])
        collector=Mock(); collector.fetch_page.side_effect=fetch
        original_import=multi_monitor.importlib.import_module
        def load(name,*args,**kwargs):
            return collector if name=='douyin_fetch' else original_import(name,*args,**kwargs)
        def observe(db,config,*,archive_root):
            self.assertTrue(xtuis._policy_observe(db))
            return {'state':'checked_locally'}
        with patch.object(multi_monitor.monitor,'STATE',self.root/'state'), \
             patch.object(multi_monitor.monitor,'ARCHIVE',self.root/'archive'), \
             patch.object(multi_monitor.importlib,'import_module',side_effect=load), \
             patch.object(xtuis,'credentials',return_value={'token':'synthetic'}), \
             patch.object(xtuis,'_policy_clock',side_effect=lambda now=None: now or clock[0]), \
             patch.object(xtuis,'run',side_effect=observe), \
             patch.object(sys,'argv',['multi_monitor.py','--targets',str(config),'--xtuis']):
            first=io.StringIO()
            with redirect_stdout(first):
                self.assertEqual(multi_monitor.main(),1)
            self.assertEqual(json.loads(first.getvalue())['targets'][0]['state'],'error')
            with closing(sqlite3.connect(self.root/'state/monitor.sqlite3')) as db:
                self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_policy_state').fetchone()[0],1)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_post_policy').fetchone()[0],0)
            failed[0]=False
            clock[0]=datetime.fromisoformat('2026-11-27T09:10:00+08:00')
            second=io.StringIO()
            with redirect_stdout(second):
                self.assertEqual(multi_monitor.main(),0)
            self.assertEqual(json.loads(second.getvalue())['targets'][0]['state'],'ok')
        with closing(sqlite3.connect(self.root/'state/monitor.sqlite3')) as db:
            self.assertEqual(dict(db.execute('SELECT post_id,state FROM xtuis_post_policy')),
                             {'old':'skipped','new':'queued'})

    def test_unverified_history_reports_failure_but_successful_head_can_initialize(self):
        config=self.root/'targets.json'
        config.write_text(json.dumps(self.targets[:1]),encoding='utf-8')
        record={'source':'douyin','target_id':'author_A','id':'post-A','author':'甲',
                'title':'标题','text':'synthetic','images':[],'url':'https://example.invalid/a',
                'published_at':'2026-11-27T09:00:00+08:00'}
        collector=Mock()
        collector.fetch_page.return_value={'records':[record],'complete':False,'continuity':'unverified',
                                           'next_cursor':None,'reason':'missing_has_more'}
        original_import=multi_monitor.importlib.import_module
        def load(name,*args,**kwargs):
            return collector if name=='douyin_fetch' else original_import(name,*args,**kwargs)
        fixed=datetime.fromisoformat('2026-11-27T09:05:00+08:00')
        output=io.StringIO()
        with patch.object(multi_monitor.monitor,'STATE',self.root/'state'), \
             patch.object(multi_monitor.monitor,'ARCHIVE',self.root/'archive'), \
             patch.object(multi_monitor.importlib,'import_module',side_effect=load), \
             patch.object(xtuis,'credentials',return_value={'token':'synthetic'}), \
             patch.object(xtuis,'_policy_clock',side_effect=lambda now=None:now or fixed), \
             patch.object(xtuis,'run',return_value={'send':{'state':'test_only'}}) as send, \
             patch.object(sys,'argv',['multi_monitor.py','--targets',str(config),'--xtuis']), \
             redirect_stdout(output):
            code=multi_monitor.main()
        report=json.loads(output.getvalue())
        self.assertEqual(code,1)
        self.assertTrue(report['targets'][0]['ok'])
        self.assertEqual(report['targets'][0]['state'],'unverified')
        send.assert_called_once()
        with closing(sqlite3.connect(self.root/'state/monitor.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_policy_state').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT state FROM monitor_target_health').fetchone()[0],'unverified')

    def test_scan_only_never_initializes_or_sends(self):
        with patch.object(sys, 'argv', ['multi_monitor.py', '--scan-only', '--xtuis']), \
             patch.object(multi_monitor.monitor, 'connect', side_effect=AssertionError('must not open DB')), \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as error:
                multi_monitor.main()
        self.assertEqual(error.exception.code, 2)

    def test_removed_target_cannot_enter_or_remain_in_push_selection(self):
        db = self.db
        db.executescript('''CREATE TABLE deliveries(client_id TEXT PRIMARY KEY,source TEXT,post_id TEXT,revision INTEGER,
            part INTEGER,kind TEXT,payload TEXT,status TEXT DEFAULT 'pending',accepted_at TEXT,last_result TEXT);''')
        xtuis._schema(db)
        multi_monitor.set_active_targets(db, self.targets)
        fixed = datetime.fromisoformat('2026-11-27T09:05:00+08:00')
        for idx, target in enumerate(self.targets):
            post_id = 'post-' + target['account_id']
            published = f'2026-11-27T09:0{idx}:00+08:00'
            db.execute('INSERT INTO posts VALUES (?,?,?,?)', ('douyin', post_id, json.dumps({'published_at': published}), ''))
            db.execute('INSERT INTO deliveries(client_id,source,post_id,revision,part,kind,payload) VALUES (?,?,?,?,?,?,?)',
                       ('client-' + post_id, 'douyin', post_id, 1, 0, 'text', '测试'))
            db.execute('INSERT INTO monitor_target_posts(source,target_id,post_id) VALUES (?,?,?)', ('douyin', target['account_id'], post_id))
            db.execute('INSERT INTO xtuis_trusted_publications VALUES (?,?,?,1)', ('douyin', post_id, published))
        db.commit()
        xtuis.initialize_policy(db, fixed)
        self.assertEqual(db.execute("SELECT post_id FROM xtuis_post_policy WHERE state='queued'").fetchone()[0], 'post-author_B')
        multi_monitor.set_active_targets(db, self.targets[:1])
        self.assertEqual(xtuis._policy_select(db, fixed), [])

    def test_same_post_id_from_different_accounts_never_overwrites_first(self):
        def fetch(known, *, target):
            return [{"source": "douyin", "target_id": target['account_id'],
                     "id": 'same-post', "author": target['name'],
                     "published_at": "2026-11-27T09:00:00+08:00"}]
        results, _, archived = self.collect(fetch)
        self.assertEqual([result['ok'] for result in results], [True, False])
        self.assertEqual(archived.call_count, 1)
        self.assertEqual(self.db.execute("SELECT target_id FROM monitor_target_posts WHERE post_id='same-post'").fetchone()[0], 'author_A')

    def test_existing_unowned_post_is_not_overwritten(self):
        self.db.execute('INSERT INTO posts VALUES (?,?,?,?)', ('douyin', 'same-post', '{}', ''))
        self.db.commit()
        def fetch(known, *, target):
            return [{"source": "douyin", "target_id": target['account_id'],
                     "id": 'same-post', "author": target['name']}]
        results, _, archived = self.collect(fetch)
        self.assertFalse(any(result['ok'] for result in results))
        archived.assert_not_called()

    def test_legacy_monitor_entrypoint_only_exposes_explicit_target_runner(self):
        script = Path(multi_monitor.__file__).with_name('monitor.py')
        proc = subprocess.run([sys.executable, '-B', str(script), '--help'],
                              cwd=self.root, capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0)
        self.assertIn('--targets', proc.stdout)
        self.assertNotIn('--grok-webhook', proc.stdout)
        self.assertNotIn('--pushplus', proc.stdout)


if __name__ == '__main__':
    unittest.main()
