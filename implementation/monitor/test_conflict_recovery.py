"""Explicit conflict recovery; no platform, credential or network access."""
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import maintain
import monitor
import xtuis


class ConflictRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name).resolve()
        if os.name == 'nt':
            # Reproduce the protected installation DACL independently of the
            # temporary parent directory inherited from the Windows runner.
            from secure_cookie_storage import prepare_private_directory
            prepare_private_directory(self.root)
        self.state=self.root/'state'; self.state.mkdir(mode=0o700)
        if os.name == 'nt':
            prepare_private_directory(self.state)
        with patch.object(monitor,'STATE',self.state): db=monitor.connect()
        xtuis._schema(db)
        db.execute('INSERT INTO xtuis_policy_state VALUES (1,0)')
        for index, post in enumerate(('synthetic-first','synthetic-second')):
            db.execute("INSERT INTO xtuis_post_policy VALUES ('douyin',?,'revision_conflict',?,1)",(post,123+index))
            for part, status in ((0,'accepted'),(1,'pending')):
                db.execute('''INSERT INTO deliveries(client_id,source,post_id,revision,part,kind,payload,status)
                              VALUES (?,?,?,?,?,?,?,?)''',
                           (post+'-'+str(part),'douyin',post,1,part,'text','synthetic-private-body',status))
            db.execute("INSERT INTO xtuis_events(event_id,kind,account_id,state,created_at,changed_at) VALUES(?, 'post','account','provider_reported_success',1,1)",(post+'-event',))
            db.execute('INSERT INTO xtuis_items VALUES (?,?)',(post+'-0',post+'-event'))
        db.commit(); db.close()
        self.database=self.state/'monitor.sqlite3'

    def connect(self):
        db=sqlite3.connect(self.database); db.row_factory=sqlite3.Row; self.addCleanup(db.close); return db

    def ids(self):
        listed=maintain.list_revision_conflicts(self.root)
        db=self.connect(); key=db.execute("SELECT value FROM monitor_maintenance WHERE key='conflict_id_key'").fetchone()[0]
        return {post:maintain._conflict_identifier(key,'douyin',post) for post in ('synthetic-first','synthetic-second')}, listed

    def test_list_is_stable_and_does_not_expose_post_id_or_body(self):
        ids, listed=self.ids(); again=maintain.list_revision_conflicts(self.root)
        self.assertEqual(listed,again)
        self.assertEqual({item['conflict_id'] for item in listed},set(ids.values()))
        self.assertNotIn('synthetic-first',json.dumps(listed))
        self.assertNotIn('synthetic-private-body',json.dumps(listed))
        self.assertTrue(all(item['platform']=='douyin' for item in listed))
        self.assertTrue(all('published_at_beijing' not in item for item in listed))
        details=maintain.list_revision_conflicts(self.root,local_details=True)
        self.assertTrue(all(item['published_at_beijing'].endswith('+08:00') and item['pending_parts']==1 for item in details))
        self.assertNotIn('synthetic-private-body',json.dumps(details))
        self.assertNotIn('synthetic-first',json.dumps(details))

    def test_explicit_single_skip_preserves_sent_evidence_and_other_conflict(self):
        ids, _=self.ids()
        with redirect_stdout(io.StringIO()): maintain.skip_revision_conflict(ids['synthetic-first'],True,self.root)
        db=self.connect()
        self.assertEqual(dict(db.execute('SELECT post_id,state FROM xtuis_post_policy')),
                         {'synthetic-first':'revision_conflict_skipped','synthetic-second':'revision_conflict'})
        self.assertEqual(dict(db.execute("SELECT part,status FROM deliveries WHERE post_id='synthetic-first'")),
                         {0:'accepted',1:'revision_conflict_skipped'})
        self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_events').fetchone()[0],2)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_items').fetchone()[0],2)
        self.assertTrue(xtuis._already_owned(db,'douyin','synthetic-first'))
        self.assertEqual(len(maintain.list_revision_conflicts(self.root)),1)
        with patch.object(xtuis,'check_events',return_value={}), patch.object(xtuis,'_post',side_effect=AssertionError('network')):
            self.assertEqual(xtuis.run(db,{'token':'synthetic'})['send']['state'],'revision_conflict')
        with self.assertRaises(ValueError): maintain.skip_revision_conflict(ids['synthetic-first'],True,self.root)
        with redirect_stdout(io.StringIO()): maintain.skip_revision_conflict(ids['synthetic-second'],True,self.root)
        self.assertEqual(maintain.list_revision_conflicts(self.root),[])
        with patch.object(xtuis,'check_events',return_value={}), patch.object(xtuis,'_post',side_effect=AssertionError('network')):
            self.assertEqual(xtuis.run(db,{'token':'synthetic'})['send']['state'],'idle')

    def test_explicit_confirmation_and_exact_identifier_required(self):
        ids, _=self.ids()
        for identifier,confirmation in ((ids['synthetic-first'],False),('bad',True),('a'*64,True)):
            with self.subTest(identifier=identifier[:3],confirmation=confirmation), self.assertRaises(ValueError):
                maintain.skip_revision_conflict(identifier,confirmation,self.root)
        db=self.connect()
        self.assertEqual(db.execute("SELECT COUNT(*) FROM xtuis_post_policy WHERE state='revision_conflict'").fetchone()[0],2)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM deliveries WHERE status='pending'").fetchone()[0],2)

    def test_unknown_or_inflight_event_blocks_skip_without_mutation(self):
        ids, _=self.ids(); db=self.connect()
        db.execute("UPDATE xtuis_events SET state='unknown' WHERE event_id='synthetic-second-event'"); db.commit()
        with self.assertRaisesRegex(ValueError,'未确认'):
            maintain.skip_revision_conflict(ids['synthetic-first'],True,self.root)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM xtuis_post_policy WHERE state='revision_conflict'").fetchone()[0],2)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_skipped_posts').fetchone()[0],0)

    def test_failure_during_transaction_rolls_back_all_changes(self):
        ids, _=self.ids(); db=self.connect()
        db.execute("CREATE TRIGGER synthetic_failure BEFORE UPDATE ON deliveries BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
        db.commit()
        with self.assertRaises(sqlite3.Error): maintain.skip_revision_conflict(ids['synthetic-first'],True,self.root)
        self.assertEqual(db.execute('SELECT COUNT(*) FROM xtuis_skipped_posts').fetchone()[0],0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM xtuis_post_policy WHERE state='revision_conflict'").fetchone()[0],2)

    def test_tombstone_blocks_reenable_reselection_after_policy_reset(self):
        ids, _=self.ids()
        with redirect_stdout(io.StringIO()): maintain.skip_revision_conflict(ids['synthetic-first'],True,self.root)
        db=self.connect()
        db.execute("DELETE FROM xtuis_post_policy WHERE post_id='synthetic-first'"); db.commit()
        self.assertTrue(xtuis._already_owned(db,'douyin','synthetic-first'))

    def test_indistinguishable_items_are_marked_and_cannot_be_skipped_blindly(self):
        db=self.connect(); db.execute('UPDATE xtuis_post_policy SET published_us=123'); db.commit()
        details=maintain.list_revision_conflicts(self.root,local_details=True)
        self.assertTrue(all(item['ambiguous'] for item in details))
        with self.assertRaisesRegex(ValueError,'无法区分'):
            maintain.skip_revision_conflict(details[0]['conflict_id'],True,self.root)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM xtuis_post_policy WHERE state='revision_conflict'").fetchone()[0],2)

    def test_local_title_and_filename_are_redacted_and_identify_items(self):
        import setup_support
        settings=self.root/'collector-settings.json'
        setup_support.private_write(settings,json.dumps({'channel':'none','archive_dir':str(self.root/'archive')}))
        (self.root/'runtime').mkdir(mode=0o700)
        setup_support.private_write(self.root/'runtime'/'xtuis.json',json.dumps({'token':'synthetic-secret'}))
        entries=[{'source':'douyin','id':'synthetic-first','title':'标题 synthetic-secret\x1b',
                  'md_path':str(self.root/'archive'/'first-synthetic-secret.md')},
                 {'source':'douyin','id':'synthetic-second','title':'标题二',
                  'md_path':str(self.root/'archive'/'second.md')}]
        with patch('archive_md.read_entries',return_value=entries):
            details=maintain.list_revision_conflicts(self.root,local_details=True)
        self.assertNotIn('synthetic-secret',json.dumps(details,ensure_ascii=False))
        self.assertNotIn('\\u001b',json.dumps(details))
        self.assertFalse(any(item['ambiguous'] for item in details))
        self.assertEqual({item['local_title'] for item in details},{'标题 [已隐藏]','标题二'})


if __name__=='__main__': unittest.main()
