"""Resumable multi-target pagination; all responses are synthetic and offline."""
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import multi_monitor
import douyin_fetch


def post(target_id, post_id):
    return {'source': 'douyin', 'target_id': target_id, 'id': post_id,
            'author': target_id, 'title': post_id, 'text': 'synthetic',
            'url': 'https://example.invalid/' + post_id,
            'published_at': '2026-11-27T09:00:00+08:00', 'images': [],
            'identity_basis': 'response_sec_uid'}


def more(records, cursor):
    return {'records': records, 'complete': False, 'continuity': 'more',
            'next_cursor': cursor, 'reason': None}


def complete(records):
    return {'records': records, 'complete': True, 'continuity': 'complete',
            'next_cursor': None, 'reason': None}


def unverified(records, reason='missing_or_invalid_cursor'):
    return {'records': records, 'complete': False, 'continuity': 'unverified',
            'next_cursor': None, 'reason': reason}


class PaginationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE posts(source TEXT,id TEXT,data TEXT,discovered_at TEXT,PRIMARY KEY(source,id))')
        self.db.execute('CREATE TABLE source_health(source TEXT PRIMARY KEY,last_attempt TEXT,last_success TEXT,count INTEGER,error TEXT)')
        self.a={'platform':'douyin','account_id':'A'}
        self.b={'platform':'douyin','account_id':'B'}

    def run_pages(self, pages, configured=None, archive=None):
        calls=[]
        def fetch_page(*, target, cursor):
            calls.append((target['account_id'],cursor))
            value=pages[(target['account_id'],cursor)]
            if isinstance(value,Exception): raise value
            return value
        collector=Mock(spec=['fetch_page'])
        collector.fetch_page.side_effect=fetch_page
        archived=archive or Mock(return_value={'created':1,'updated':0,'errors':[]})
        with patch.object(multi_monitor.monitor,'STATE',self.root/'state'), \
             patch.object(multi_monitor.monitor,'ARCHIVE',self.root/'archive'), \
             patch.object(multi_monitor.importlib,'import_module',return_value=collector), \
             patch.object(multi_monitor.archive_md,'sync_source_records',archived), \
             patch.object(multi_monitor.time,'sleep') as sleep:
            result=multi_monitor.collect_targets(self.db,configured or [self.a])
        return result,calls,archived,sleep

    def progress(self,target='A'):
        return self.db.execute('SELECT cursor,state,reason FROM monitor_scan_progress WHERE source=? AND target_id=?',('douyin',target)).fetchone()

    def saved(self,target='A'):
        return {row[0] for row in self.db.execute("SELECT post_id FROM monitor_target_posts WHERE target_id=? AND state='saved'",(target,))}

    def test_known_pinned_does_not_stop_and_resume_is_per_cursor(self):
        first={('A',None):more([post('A','pinned'),post('A','new')],'100'),
               ('A','100'):more([post('A','old1')],'90'),
               ('A','90'):more([post('A','old2')],'80')}
        result,calls,_,sleep=self.run_pages(first)
        self.assertEqual(calls,[('A',None),('A','100'),('A','90')])
        self.assertEqual(sleep.call_count,2)
        self.assertEqual(result[0]['history_state'],'partial')
        self.assertEqual(self.progress(),('80','partial',None))
        self.assertEqual(self.saved(),{'pinned','new','old1','old2'})
        second={('A',None):more([post('A','pinned'),post('A','new2')],'95'),
                ('A','80'):more([post('A','old3')],'70'),
                ('A','70'):complete([post('A','old4')])}
        result,calls,_,_=self.run_pages(second)
        self.assertEqual(calls,[('A',None),('A','80'),('A','70')])
        self.assertEqual(self.progress(),('95','partial',None))
        self.assertTrue({'new2','old3','old4'} <= self.saved())
        self.assertEqual(result[0]['history_state'],'partial')
        # A known pinned item did not prove the new gap empty. A further head
        # change queues *another* gap while finishing the first one.
        result,calls,_,_=self.run_pages({('A',None):more([post('A','new3')],'120'),
            ('A','95'):more([post('A','between1')],'100'),
            ('A','120'):more([post('A','between2')],'95')})
        self.assertEqual(calls,[('A',None),('A','95'),('A','120')])
        self.assertEqual(self.progress(),(None,'complete',None))
        self.assertTrue({'between1','between2'} <= self.saved())

    def test_stable_head_skips_history_until_periodic_recheck(self):
        head=more([post('A','head')],'100')
        with patch.object(multi_monitor.time,'time',return_value=1000):
            self.run_pages({('A',None):head,('A','100'):complete([post('A','old')])})
        with patch.object(multi_monitor.time,'time',return_value=1300):
            result,calls,_,_=self.run_pages({('A',None):head})
        self.assertEqual(calls,[('A',None)])
        self.assertEqual(result[0]['history_state'],'complete')
        with patch.object(multi_monitor.time,'time',return_value=1000+multi_monitor.HISTORY_RECHECK_SECONDS):
            _,calls,_,_=self.run_pages({('A',None):head,('A','100'):complete([post('A','backdated')])})
        self.assertEqual(calls,[('A',None),('A','100')])
        self.assertIn('backdated',self.saved())

    def test_legacy_checkpoint_resumes_and_current_head_is_verified_independently(self):
        self.db.execute("CREATE TABLE monitor_scan_progress(source TEXT,target_id TEXT,cursor TEXT,"
                        "state TEXT,reason TEXT,PRIMARY KEY(source,target_id))")
        self.db.execute("INSERT INTO monitor_scan_progress VALUES ('douyin','A','80','partial',NULL)")
        self.db.commit()
        result,calls,_,_=self.run_pages({('A',None):more([post('A','new')],'130'),
            ('A','80'):complete([post('A','old')]),
            ('A','130'):more([post('A','overflow')],'100')})
        self.assertEqual(calls,[('A',None),('A','80'),('A','130')])
        self.assertEqual(result[0]['history_state'],'partial')
        self.assertEqual(self.progress(),('100','partial',None))
        self.run_pages({('A',None):more([post('A','new')],'130'),('A','100'):complete([])})
        self.assertEqual(self.progress(),(None,'complete',None))
        self.assertEqual(self.saved(),{'new','overflow','old'})

    def test_legacy_complete_without_head_boundary_gets_verified_once(self):
        self.db.execute("CREATE TABLE monitor_scan_progress(source TEXT,target_id TEXT,cursor TEXT,"
                        "state TEXT,reason TEXT,PRIMARY KEY(source,target_id))")
        self.db.execute("INSERT INTO monitor_scan_progress VALUES ('douyin','A',NULL,'complete',NULL)")
        self.db.commit()
        head=more([post('A','head')],'100')
        result,calls,_,_=self.run_pages({('A',None):head,('A','100'):complete([post('A','missed')])})
        self.assertEqual(calls,[('A',None),('A','100')])
        self.assertEqual(result[0]['history_state'],'complete')
        self.assertIn('missed',self.saved())
        self.assertEqual(self.run_pages({('A',None):head})[1],[('A',None)])

    def test_targets_have_independent_history_and_request_spacing(self):
        pages={('A',None):more([post('A','a0')],'100'),('A','100'):more([post('A','a1')],'90'),
               ('A','90'):more([post('A','a2')],'80'),('B',None):more([post('B','b0')],'300'),
               ('B','300'):complete([post('B','b1')])}
        result,calls,_,sleep=self.run_pages(pages,[self.a,self.b])
        self.assertEqual(calls,[('A',None),('A','100'),('A','90'),('B',None),('B','300')])
        self.assertEqual(sleep.call_count,4)
        self.assertTrue(all(r['ok'] for r in result))
        self.assertEqual(self.progress('A'),('80','partial',None))
        self.assertEqual(self.progress('B'),(None,'complete',None))
        self.assertEqual(self.saved('B'),{'b0','b1'})
        self.assertEqual(dict(self.db.execute('SELECT target_id,state FROM monitor_target_health')),
                         {'A':'partial','B':'ok'})

    def test_history_network_failure_keeps_prior_pages_and_retries_cursor(self):
        pages={('A',None):more([post('A','head')],'100'),
               ('A','100'):more([post('A','saved')],'90'),
               ('A','90'):RuntimeError('sensitive exception text')}
        result,calls,_,_=self.run_pages(pages)
        self.assertEqual(calls,[('A',None),('A','100'),('A','90')])
        self.assertTrue(result[0]['ok'])
        self.assertEqual(result[0]['history_error_kind'],'RuntimeError')
        self.assertNotIn('sensitive exception text',str(result))
        self.assertEqual(self.progress(),('90','unverified','page_failed'))
        self.assertEqual(self.db.execute("SELECT state FROM monitor_target_health WHERE target_id='A'").fetchone()[0],
                         'unverified')
        self.assertEqual(self.saved(),{'head','saved'})
        result,calls,_,_=self.run_pages({('A',None):more([post('A','head')],'100'),
                                         ('A','90'):complete([post('A','recovered')])})
        self.assertEqual(calls,[('A',None),('A','90')])
        self.assertEqual(self.progress(),(None,'complete',None))
        self.assertIn('recovered',self.saved())

    def test_oversized_history_page_does_not_advance_checkpoint(self):
        def item(pid):
            return {'aweme_id':str(pid), 'author':{'sec_uid':'A'},
                    'create_time':1794185705, 'desc':'synthetic'}
        head={'status_code':0, 'aweme_list':[item(1)], 'has_more':1, 'max_cursor':'100'}
        too_many={'status_code':0,
                  'aweme_list':[item(i) for i in range(2, douyin_fetch.MAX_PAGE_ITEMS+3)],
                  'has_more':0}
        with patch.object(multi_monitor.monitor,'STATE',self.root/'state'), \
             patch.object(multi_monitor.monitor,'ARCHIVE',self.root/'archive'), \
             patch.object(multi_monitor.importlib,'import_module',return_value=douyin_fetch), \
             patch.object(multi_monitor.archive_md,'sync_source_records',return_value={'created':1,'updated':0,'errors':[]}), \
             patch.object(multi_monitor.time,'sleep'), \
             patch.object(douyin_fetch,'_request_page',side_effect=[head,too_many]):
            result=multi_monitor.collect_targets(self.db,[self.a])
        self.assertEqual(self.progress(),('100','unverified','page_failed'))
        self.assertEqual(self.saved(),{'1'})
        self.assertEqual(result[0]['state'],'unverified')
        self.assertEqual(result[0]['history_error_kind'],'DouyinFetchError')

    def test_invalid_head_continuity_saves_head_without_inventing_cursor(self):
        result,calls,_,_=self.run_pages({('A',None):unverified([post('A','head')])})
        self.assertEqual(calls,[('A',None)])
        self.assertTrue(result[0]['ok'])
        self.assertEqual(result[0]['history_state'],'unverified')
        self.assertEqual(self.progress(),(None,'unverified','missing_or_invalid_cursor'))
        self.assertEqual(self.saved(),{'head'})
        self.assertEqual(result[0]['state'],'unverified')

    def test_later_invalid_head_preserves_previous_cursor(self):
        self.run_pages({('A',None):more([post('A','head')],'100'),
                        ('A','100'):more([post('A','one')],'90'),
                        ('A','90'):more([post('A','two')],'80')})
        result,calls,_,_=self.run_pages({('A',None):unverified([post('A','fresh')],'missing_has_more')})
        self.assertEqual(calls,[('A',None)])
        self.assertEqual(self.progress(),('80','unverified','missing_has_more'))
        self.assertIn('fresh',self.saved())
        self.assertEqual(result[0]['history_state'],'unverified')

    def test_repeated_cursor_keeps_valid_page_and_last_checkpoint(self):
        pages={('A',None):more([post('A','head')],'100'),
               ('A','100'):more([post('A','one')],'90'),
               ('A','90'):more([post('A','two')],'100')}
        result,calls,_,_=self.run_pages(pages)
        self.assertEqual(calls,[('A',None),('A','100'),('A','90')])
        self.assertEqual(self.progress(),('90','unverified','repeated_cursor'))
        self.assertEqual(self.saved(),{'head','one','two'})
        self.assertEqual(result[0]['history_reason'],'repeated_cursor')

    def test_archive_failure_does_not_advance_checkpoint(self):
        def archive(records,root):
            if records[0]['id']=='bad': return {'errors':['synthetic failure']}
            return {'created':1,'updated':0,'errors':[]}
        pages={('A',None):more([post('A','head')],'100'),('A','100'):complete([post('A','bad')])}
        result,calls,_,_=self.run_pages(pages,archive=Mock(side_effect=archive))
        self.assertTrue(result[0]['ok'])
        self.assertEqual(result[0]['history_state'],'unverified')
        self.assertEqual(self.progress(),('100','unverified','page_failed'))
        self.assertEqual(self.saved(),{'head'})
        self.assertEqual(self.db.execute("SELECT state FROM monitor_target_posts WHERE post_id='bad'").fetchone()[0],'reserved')
        result,calls,_,_=self.run_pages(pages)
        self.assertEqual(calls,[('A',None),('A','100')])
        self.assertEqual(self.saved(),{'head','bad'})
        self.assertEqual(self.progress(),(None,'complete',None))

    def test_one_author_failure_does_not_stop_other_author(self):
        pages={('A',None):RuntimeError('synthetic private message'),('B',None):complete([post('B','b')])}
        result,calls,_,_=self.run_pages(pages,[self.a,self.b])
        self.assertEqual([r['ok'] for r in result],[False,True])
        self.assertNotIn('synthetic private message',str(result))
        self.assertEqual(self.saved('B'),{'b'})

    def test_checkpoint_survives_closing_and_reopening_database(self):
        self.db.close()
        path=self.root/'scan.sqlite3'
        self.db=sqlite3.connect(path)
        self.db.execute('CREATE TABLE posts(source TEXT,id TEXT,data TEXT,discovered_at TEXT,PRIMARY KEY(source,id))')
        self.db.execute('CREATE TABLE source_health(source TEXT PRIMARY KEY,last_attempt TEXT,last_success TEXT,count INTEGER,error TEXT)')
        self.run_pages({('A',None):more([post('A','head')],'100'),
                        ('A','100'):more([post('A','one')],'90'),
                        ('A','90'):more([post('A','two')],'80')})
        self.db.close()
        self.db=sqlite3.connect(path)
        self.addCleanup(self.db.close)
        result,calls,_,_=self.run_pages({('A',None):more([post('A','head')],'100'),
                                         ('A','80'):complete([post('A','three')])})
        self.assertEqual(calls,[('A',None),('A','80')])
        self.assertEqual(self.progress(),(None,'complete',None))
        self.assertEqual(self.saved(),{'head','one','two','three'})

    def test_explicit_empty_terminal_history_page_finishes_scan(self):
        result,calls,_,_=self.run_pages({('A',None):more([post('A','head')],'100'),
                                         ('A','100'):complete([])})
        self.assertEqual(calls,[('A',None),('A','100')])
        self.assertEqual(self.progress(),(None,'complete',None))
        self.assertEqual(self.saved(),{'head'})

    def test_invalid_history_is_visible_in_platform_health(self):
        self.run_pages({('A',None):unverified([post('A','head')])})
        error=self.db.execute('SELECT error FROM source_health WHERE source=?',('douyin',)).fetchone()[0]
        self.assertEqual(error,'one_or_more_target_histories_unverified')

    def test_head_conflict_saves_safe_records_but_keeps_prior_checkpoint(self):
        multi_monitor.ensure_target_schema(self.db)
        self.db.execute("INSERT INTO monitor_target_posts VALUES ('douyin','B','collision','saved')")
        self.db.execute("INSERT INTO monitor_scan_progress VALUES ('douyin','A','80','partial',NULL)")
        self.db.commit()
        head=more([post('A','collision'),post('A','safe')],'100')
        result,calls,archived,_=self.run_pages({('A',None):head})
        self.assertEqual(calls,[('A',None)])
        self.assertFalse(result[0]['ok'])
        self.assertEqual(result[0]['state'],'unverified')
        self.assertEqual(result[0]['ownership_conflicts'],1)
        self.assertEqual(self.progress(),('80','unverified','ownership_conflict'))
        self.assertEqual(self.saved(),{'safe'})
        archived.assert_called_once_with([post('A','safe')],self.root/'archive')
        self.assertEqual(self.db.execute("SELECT target_id FROM monitor_target_posts WHERE post_id='collision'").fetchone()[0],'B')
        # Retrying while the conflict remains does not duplicate safe records.
        result,_,_,_=self.run_pages({('A',None):head})
        self.assertFalse(result[0]['ok'])
        self.assertEqual(self.saved(),{'safe'})
        self.assertEqual(self.progress(),('80','unverified','ownership_conflict'))

    def test_history_conflict_saves_safe_subset_without_advancing_cursor(self):
        multi_monitor.ensure_target_schema(self.db)
        self.db.execute("INSERT INTO monitor_target_posts VALUES ('douyin','B','collision','saved')")
        self.db.commit()
        pages={('A',None):more([post('A','head')],'100'),
               ('A','100'):more([post('A','collision'),post('A','safe')],'90')}
        result,calls,archived,_=self.run_pages(pages)
        self.assertTrue(result[0]['ok'])
        self.assertEqual(result[0]['state'],'unverified')
        self.assertEqual(result[0]['history_reason'],'ownership_conflict')
        self.assertEqual(result[0]['ownership_conflicts'],1)
        self.assertEqual(calls,[('A',None),('A','100')])
        self.assertEqual(self.saved(),{'head','safe'})
        self.assertEqual(self.progress(),('100','unverified','ownership_conflict'))
        self.assertEqual(archived.call_count,2)
        self.assertEqual(archived.call_args.args[0],[post('A','safe')])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM monitor_scan_seen_cursors WHERE cursor='100'").fetchone()[0],0)

    def test_conflicting_duplicate_ids_in_one_page_do_not_overwrite(self):
        one=post('A','duplicate');two={**one,'text':'different synthetic text'}
        result,calls,archived,_=self.run_pages({('A',None):complete([one,two,post('A','safe')])})
        self.assertFalse(result[0]['ok'])
        self.assertEqual(result[0]['ownership_conflicts'],1)
        self.assertEqual(self.saved(),{'safe'})
        self.assertEqual(self.progress(),(None,'unverified','ownership_conflict'))
        archived.assert_called_once_with([post('A','safe')],self.root/'archive')

    def test_duplicate_id_different_fetch_time_is_not_a_content_conflict(self):
        one={**post('A','same'), 'fetched_at':'2026-11-27T09:00:00+08:00'}
        two={**one, 'fetched_at':'2026-11-27T09:00:01+08:00'}
        result,_,archived,_=self.run_pages({('A',None):complete([one,two])})
        self.assertTrue(result[0]['ok'])
        self.assertEqual(self.saved(), {'same'})
        archived.assert_called_once_with([one], self.root/'archive')

if __name__=='__main__':
    unittest.main()
