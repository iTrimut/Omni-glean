import json
import sqlite3
import unittest
from datetime import datetime
from unittest.mock import patch

import xtuis


def dt(text):
    return datetime.fromisoformat(text)


class TodayPolicyTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE posts(source TEXT,id TEXT,data TEXT,discovered_at TEXT,PRIMARY KEY(source,id));
        CREATE TABLE deliveries(client_id TEXT PRIMARY KEY,source TEXT,post_id TEXT,revision INTEGER,
          part INTEGER,kind TEXT,payload TEXT,status TEXT DEFAULT 'pending',accepted_at TEXT,last_result TEXT);''')
        xtuis._schema(self.db)
        self.start=dt('2026-11-25T12:00:00+08:00')

    def tearDown(self): self.db.close()

    def post(self,name,when,*,status='pending',trusted=True,source='douyin',revision=1,parts=1):
        self.db.execute('INSERT OR REPLACE INTO posts VALUES(?,?,?,?)',(source,name,json.dumps({'published_at':when}),'2026-11-25T12:00:00+08:00'))
        if trusted:
            self.db.execute('INSERT OR REPLACE INTO xtuis_trusted_publications VALUES(?,?,?,1)',(source,name,when))
        for n in range(parts):
            self.db.execute('INSERT INTO deliveries VALUES(?,?,?,?,?,?,?,?,?,?)',
              (name+'-'+str(revision)+'-'+str(n),source,name,revision,n,'text','content',status,None,None))
        self.db.commit()

    def names(self,at):
        return [r['post_id'] for r in xtuis._policy_select(self.db,dt(at))]

    def test_initialization_selects_only_latest_including_baseline(self):
        self.post('yesterday','2026-11-24T18:00:00+08:00')
        self.post('early','2026-11-25T09:00:00+08:00')
        self.post('latest','2026-11-25T11:00:00+08:00',status='baseline')
        self.assertEqual(xtuis.initialize_policy(self.db,self.start)['selected'],1)
        self.assertEqual(self.names('2026-11-25T12:01:00+08:00'),['latest'])
        self.assertEqual(self.db.execute("SELECT count(*) FROM xtuis_post_policy WHERE state='queued'").fetchone()[0],1)

    def test_latest_already_sent_does_not_select_older(self):
        self.post('older','2026-11-25T09:00:00+08:00')
        self.post('latest','2026-11-25T11:00:00+08:00',status='accepted')
        self.assertEqual(xtuis.initialize_policy(self.db,self.start)['selected'],0)
        self.assertEqual(self.names('2026-11-25T12:01:00+08:00'),[])

    def test_batch_sort_ties_and_late_old_excluded(self):
        xtuis.initialize_policy(self.db,self.start)
        self.post('a','2026-11-25T12:10:00+08:00')
        self.post('b','2026-11-25T12:10:00+08:00')
        self.post('c','2026-11-25T12:15:00+08:00')
        self.post('d','2026-11-24T23:59:00+08:00')
        xtuis._policy_observe(self.db,dt('2026-11-25T12:20:00+08:00'))
        self.assertEqual(self.names('2026-11-25T12:20:00+08:00'),['a'])
        self.db.execute("UPDATE xtuis_post_policy SET state='complete' WHERE post_id='a'")
        self.assertEqual(self.names('2026-11-25T12:20:00+08:00'),['b'])
        self.post('late','2026-11-25T12:12:00+08:00')
        self.post('aa_late_tie','2026-11-25T12:15:00+08:00')
        xtuis._policy_observe(self.db,dt('2026-11-25T12:21:00+08:00'))
        self.assertEqual(dict(self.db.execute("SELECT post_id,state FROM xtuis_post_policy WHERE post_id in ('late','aa_late_tie','d')")),{'late':'skipped','aa_late_tie':'queued','d':'skipped'})
        self.db.execute("UPDATE xtuis_post_policy SET state='complete' WHERE post_id='b'")
        self.assertEqual(self.names('2026-11-25T12:21:00+08:00'),['c'])
        self.db.execute("UPDATE xtuis_post_policy SET state='complete' WHERE post_id='c'")
        self.assertEqual(self.names('2026-11-25T12:21:00+08:00'),['aa_late_tie'])

    def test_late_pre_activation_post_and_unknown_not_sent(self):
        self.post('unverified','2026-11-25T11:00:00+08:00',trusted=False)
        xtuis.initialize_policy(self.db,self.start)
        self.post('late','2026-11-25T11:45:00+08:00')
        xtuis._policy_observe(self.db,dt('2026-11-25T12:10:00+08:00'))
        self.assertEqual(self.names('2026-11-25T12:10:00+08:00'),[])
        self.assertEqual(self.db.execute("SELECT state FROM xtuis_post_policy WHERE post_id='unverified'").fetchone()[0],'unknown')
        self.assertEqual(self.db.execute("SELECT state FROM xtuis_post_policy WHERE post_id='late'").fetchone()[0],'skipped')

    def test_unknown_becoming_verified_is_reconsidered_without_using_observation_time(self):
        self.post('later','2026-11-25T12:02:00+08:00',trusted=False)
        xtuis.initialize_policy(self.db,self.start)
        xtuis._policy_observe(self.db,dt('2026-11-25T12:03:00+08:00'))
        self.db.execute('INSERT INTO xtuis_trusted_publications VALUES(?,?,?,1)',('douyin','later','2026-11-25T12:02:00+08:00'))
        self.db.commit()
        xtuis._policy_observe(self.db,dt('2026-11-25T12:04:00+08:00'))
        self.assertEqual(self.names('2026-11-25T12:04:00+08:00'),['later'])

    def test_midnight_and_partial_posts_do_not_continue(self):
        xtuis.initialize_policy(self.db,self.start)
        self.post('night','2026-11-25T23:59:00+08:00',parts=2)
        xtuis._policy_observe(self.db,dt('2026-11-25T23:59:30+08:00'))
        self.assertEqual(self.names('2026-11-25T23:59:30+08:00'),['night','night'])
        self.assertEqual(self.names('2026-11-26T00:00:00+08:00'),[])
        self.assertEqual(self.db.execute("SELECT state FROM xtuis_post_policy WHERE post_id='night'").fetchone()[0],'skipped')

    def test_invalid_and_untrusted_timestamp_do_not_guess(self):
        for i,value in enumerate(('2026-11-25','2026-11-25T11:00:00','invalid','')):
            self.post('bad'+str(i),value)
        self.assertEqual(xtuis.initialize_policy(self.db,self.start)['selected'],0)
        self.assertEqual(self.names('2026-11-25T12:01:00+08:00'),[])

    def test_revision_does_not_requeue_post(self):
        xtuis.initialize_policy(self.db,self.start)
        self.post('x','2026-11-25T12:01:00+08:00')
        xtuis._policy_observe(self.db,dt('2026-11-25T12:02:00+08:00'))
        self.db.execute("UPDATE deliveries SET status='accepted' WHERE post_id='x'")
        self.assertEqual(self.names('2026-11-25T12:02:00+08:00'),[])
        self.post('x','2026-11-25T12:01:00+08:00',revision=2)
        xtuis._policy_observe(self.db,dt('2026-11-25T12:03:00+08:00'))
        self.assertEqual(self.names('2026-11-25T12:03:00+08:00'),[])

    def test_unsent_revision_can_advance_but_partial_delivery_holds_conflict(self):
        self.post('x','2026-11-25T11:00:00+08:00')
        xtuis.initialize_policy(self.db,self.start)
        self.post('x','2026-11-25T11:00:00+08:00',revision=2)
        rows=xtuis._policy_select(self.db,dt('2026-11-25T12:01:00+08:00'))
        self.assertTrue(rows)
        self.assertTrue(all(row['revision']==2 for row in rows))
        self.db.execute("UPDATE xtuis_post_policy SET revision=1 WHERE post_id='x'")
        self.db.execute("UPDATE deliveries SET status='accepted' WHERE post_id='x' AND revision=1")
        self.db.commit()
        self.assertEqual(xtuis._policy_select(self.db,dt('2026-11-25T12:02:00+08:00')),[])
        self.assertEqual(self.db.execute("SELECT state FROM xtuis_post_policy WHERE post_id='x'").fetchone()[0], 'revision_conflict')
        xtuis._policy_observe(self.db,dt('2026-11-25T12:03:00+08:00'))
        self.assertEqual(self.db.execute("SELECT state FROM xtuis_post_policy WHERE post_id='x'").fetchone()[0], 'revision_conflict')
        with patch.object(xtuis,'check_events',return_value={}), patch.object(xtuis,'_post',side_effect=AssertionError('network')):
            self.assertEqual(xtuis.run(self.db,{'token':'synthetic'})['send']['state'],'revision_conflict')

    def test_edited_publication_time_is_not_accepted(self):
        self.post('edited','2026-11-25T11:00:00+08:00')
        self.db.execute("UPDATE posts SET data=? WHERE id='edited'",(json.dumps({'published_at':'2026-11-25T11:30:00+08:00'}),))
        self.assertEqual(xtuis.initialize_policy(self.db,self.start)['selected'],0)
        self.assertEqual(self.names('2026-11-25T12:01:00+08:00'),[])

    def test_temporarily_untrusted_queued_post_can_resume_if_not_overtaken(self):
        xtuis.initialize_policy(self.db,self.start)
        self.post('a','2026-11-25T12:01:00+08:00',parts=2)
        xtuis._policy_observe(self.db,dt('2026-11-25T12:02:00+08:00'))
        self.db.execute("UPDATE xtuis_trusted_publications SET valid=0 WHERE post_id='a'")
        self.assertEqual(self.names('2026-11-25T12:02:00+08:00'),[])
        self.assertEqual(self.db.execute("SELECT state FROM xtuis_post_policy WHERE post_id='a'").fetchone()[0],'held')
        self.db.execute("UPDATE xtuis_trusted_publications SET valid=1 WHERE post_id='a'")
        self.db.execute("UPDATE deliveries SET status='accepted' WHERE post_id='a' AND part=0")
        self.db.commit()
        xtuis._policy_observe(self.db,dt('2026-11-25T12:03:00+08:00'))
        self.assertEqual(self.names('2026-11-25T12:03:00+08:00'),['a'])

    def test_midnight_during_preparation_never_calls_transport(self):
        xtuis.initialize_policy(self.db,self.start)
        self.post('night','2026-11-25T23:59:00+08:00')
        last=dt('2026-11-25T23:59:59+08:00')
        midnight=dt('2026-11-26T00:00:00+08:00')
        with patch.object(xtuis,'_policy_clock',side_effect=[last,last,midnight]), \
             patch.object(xtuis,'_post') as post:
            self.assertEqual(xtuis.run(self.db,{'token':'abc'})['send']['state'],'expired_unsent')
            post.assert_not_called()
        self.assertEqual(self.db.execute("SELECT state FROM xtuis_events WHERE kind='post'").fetchone()[0],'expired_unsent')
        self.assertEqual(self.db.execute("SELECT count(*) FROM xtuis_items").fetchone()[0],0)

    def test_no_implicit_legacy_mode(self):
        with patch.object(xtuis,'_post') as post:
            self.assertEqual(xtuis.run(self.db,{'token':'abc'})['send']['state'],'policy_not_initialized')
            post.assert_not_called()

    def test_oversized_baseline_is_quarantined_once_not_partially_sent(self):
        self.post('latest','2026-11-25T11:00:00+08:00',status='baseline',parts=2)
        self.db.execute("UPDATE deliveries SET payload=? WHERE post_id='latest' AND part=0",('x'*200,))
        self.db.commit()
        xtuis.initialize_policy(self.db,self.start)
        with patch.object(xtuis,'_policy_clock',side_effect=lambda now=None: now or self.start), \
             patch.object(xtuis,'MAX_BODY',100), patch.object(xtuis,'_post') as post:
            self.assertEqual(xtuis.run(self.db,{'token':'abc'})['send']['state'],'content_quarantined')
            self.assertEqual(xtuis.run(self.db,{'token':'abc'})['send']['state'],'idle')
            post.assert_not_called()
        self.assertEqual(self.db.execute("SELECT state FROM xtuis_post_policy WHERE post_id='latest'").fetchone()[0],'quarantined')
        self.assertEqual(self.db.execute("SELECT status FROM deliveries WHERE post_id='latest' AND part=0").fetchone()[0],'xtuis_quarantined')

    def test_initialize_is_atomic_on_write_failure(self):
        self.post('a','2026-11-25T11:00:00+08:00')
        self.db.execute("CREATE TRIGGER reject_policy BEFORE INSERT ON xtuis_post_policy BEGIN SELECT RAISE(ABORT,'test'); END")
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            xtuis.initialize_policy(self.db,self.start)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM xtuis_policy_state').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM xtuis_post_policy').fetchone()[0],0)

    def test_observe_is_atomic_on_write_failure(self):
        xtuis.initialize_policy(self.db,self.start)
        self.post('a','2026-11-25T12:01:00+08:00')
        self.db.execute("CREATE TRIGGER reject_policy BEFORE INSERT ON xtuis_post_policy BEGIN SELECT RAISE(ABORT,'test'); END")
        self.db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            xtuis._policy_observe(self.db,dt('2026-11-25T12:02:00+08:00'))
        self.assertEqual(self.db.execute('SELECT watermark_us FROM xtuis_policy_state').fetchone()[0],xtuis._micros(self.start))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM xtuis_post_policy').fetchone()[0],0)

    def test_baseline_completion_and_full_post_fragments(self):
        self.post('latest','2026-11-25T11:00:00+08:00',status='baseline',parts=2)
        xtuis.initialize_policy(self.db,self.start)
        rows=xtuis._policy_select(self.db,dt('2026-11-25T12:02:00+08:00'))
        self.assertEqual(len(rows),2)
        event=xtuis._reserve(self.db,{'token':'abc'},'post',rows)
        self.db.execute("UPDATE xtuis_events SET state='dispatched',msg_id=? WHERE event_id=?",('wx_20261125120000_abcdefgh',event))
        self.db.commit()
        with patch.object(xtuis,'_query',return_value={'state':'provider_reported_success'}):
            xtuis.check_events(self.db,{'token':'abc'})
        self.assertEqual([r[0] for r in self.db.execute('SELECT status FROM deliveries ORDER BY part')],['accepted','accepted'])
        self.assertEqual(self.names('2026-11-25T12:03:00+08:00'),[])

if __name__=='__main__': unittest.main()
