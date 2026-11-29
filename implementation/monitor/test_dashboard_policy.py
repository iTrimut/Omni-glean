"""Dashboard reports only eligible current-policy posts, in isolation."""
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT=Path(__file__).resolve().parent
STAGE=ROOT
BASE=ROOT
sys.path[:0]=[str(STAGE),str(BASE),str(ROOT)]
spec=importlib.util.spec_from_file_location('_policy_dashboard_test',STAGE/'dashboard_server.py')
dashboard=importlib.util.module_from_spec(spec)
spec.loader.exec_module(dashboard)


class DashboardPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.state=self.root/'state';self.state.mkdir()
        self.path=self.state/'monitor.sqlite3'
        self.settings=self.root/'collector-settings.json'
        self.settings.write_text(json.dumps({'channel':'xtuis'}),encoding='utf-8')
        self.db=sqlite3.connect(self.path)
        self.db.executescript('''
          CREATE TABLE deliveries (client_id TEXT,source TEXT,post_id TEXT,revision INTEGER,part INTEGER,kind TEXT,payload TEXT,status TEXT,last_result TEXT);
          CREATE TABLE runtime (key TEXT,value TEXT);
          CREATE TABLE source_health (source TEXT,last_success TEXT);
          CREATE TABLE posts (source TEXT,id TEXT,data TEXT);
          CREATE TABLE xtuis_events (event_id TEXT,kind TEXT,state TEXT,created_at REAL);
          CREATE TABLE xtuis_items (client_id TEXT,event_id TEXT);
        ''')
        self.now=datetime.fromisoformat('2026-11-25T12:00:00+08:00').timestamp()

    def tearDown(self):
        self.db.close();self.tmp.cleanup()

    def health(self):
        self.db.commit()
        return dashboard.read_health(self.path,timestamp=self.now)['forwarding']

    def enable_policy_tables(self):
        self.db.executescript('''
          CREATE TABLE xtuis_post_policy (source TEXT,post_id TEXT,state TEXT,published_us INTEGER,revision INTEGER);
          CREATE TABLE xtuis_trusted_publications (source TEXT,post_id TEXT,published_at TEXT,valid INTEGER);
        ''')

    def add_post(self,pid,stamp,*,valid=1,current=None,state='queued',item_status='pending'):
        instant=int(datetime.fromisoformat(stamp).astimezone(timezone.utc).timestamp()*1000000)
        self.db.execute('INSERT INTO xtuis_post_policy VALUES (?,?,?,?,?)',('douyin',pid,state,instant,1))
        self.db.execute('INSERT INTO xtuis_trusted_publications VALUES (?,?,?,?)',('douyin',pid,stamp,valid))
        self.db.execute('INSERT INTO posts VALUES (?,?,?)',('douyin',pid,json.dumps({'published_at':current if current is not None else stamp})))
        self.db.execute('INSERT INTO deliveries VALUES (?,?,?,?,?,?,?,?,?)',(pid,'douyin',pid,1,0,'text','',item_status,None))

    def test_without_policy_old_pending_is_not_reported_as_queued(self):
        self.db.execute("INSERT INTO deliveries(client_id,status) VALUES ('old','pending')")
        self.db.execute("INSERT INTO xtuis_events VALUES ('prior','post','provider_reported_success',?)",(self.now,))
        h=self.health()
        self.assertEqual((h['pending'],h['awaiting_confirmation'],h['state']),(0,0,'idle'))

    def test_only_current_policy_eligible_queue_is_counted(self):
        self.enable_policy_tables()
        self.add_post('today','2026-11-25T10:00:00+08:00')
        self.add_post('yesterday','2026-11-24T10:00:00+08:00')
        self.add_post('future','2026-11-25T13:00:00+08:00')
        self.add_post('unknown','2026-11-25T10:10:00+08:00',valid=0)
        self.add_post('edited','2026-11-25T10:20:00+08:00',current='2026-11-25T11:00:00+08:00')
        self.add_post('skipped','2026-11-25T10:30:00+08:00',state='skipped')
        h=self.health()
        self.assertEqual((h['pending'],h['awaiting_confirmation'],h['state']),(1,0,'queued'))

    def test_inflight_baseline_is_one_waiting_post_not_many_parts(self):
        self.enable_policy_tables()
        self.add_post('inflight','2026-11-25T10:00:00+08:00',item_status='baseline')
        self.db.execute("INSERT INTO xtuis_events VALUES ('e','post','dispatched',?)",(self.now,))
        self.db.execute("INSERT INTO xtuis_items VALUES ('inflight','e')")
        h=self.health()
        self.assertEqual((h['pending'],h['awaiting_confirmation'],h['state']),(1,1,'waiting'))

    def test_revision_conflict_is_reported_without_post_or_content(self):
        self.enable_policy_tables()
        private='SYNTHETIC_PRIVATE_POST_ID'
        self.add_post(private,'2026-11-25T10:00:00+08:00',state='revision_conflict')
        self.db.execute("UPDATE deliveries SET payload='SYNTHETIC_PRIVATE_BODY' WHERE post_id=?",(private,))
        h=self.health()
        self.assertEqual((h['state'],h['revision_conflicts']),('unknown',1))
        self.assertNotIn(private,json.dumps(h))
        self.assertNotIn('SYNTHETIC_PRIVATE_BODY',json.dumps(h))

    def test_disabled_settings_and_gate_are_reported_as_disabled(self):
        self.settings.write_text(json.dumps({'channel':'none'}),encoding='utf-8')
        h=self.health()
        self.assertEqual((h['state'],h['configuration']),('paused','disabled'))
        self.settings.write_text(json.dumps({'channel':'xtuis'}),encoding='utf-8')
        gate=self.state/'push-disabled';gate.write_text('private synthetic value',encoding='utf-8')
        h=self.health()
        self.assertEqual((h['state'],h['configuration']),('paused','disabled'))
        self.assertNotIn('private synthetic value',json.dumps(h))
        gate.unlink()
        self.assertEqual(self.health()['configuration'],'enabled')

    def test_missing_invalid_or_linked_settings_have_unknown_state(self):
        for contents in ('not json',json.dumps({'channel':'unexpected'})):
            self.settings.write_text(contents,encoding='utf-8')
            h=self.health()
            self.assertEqual((h['state'],h['configuration']),('unknown','unknown'))
        self.settings.unlink()
        self.assertEqual(self.health()['configuration'],'unknown')
        outside=self.root/'outside';outside.write_text(json.dumps({'channel':'xtuis','token':'SYNTHETIC_PRIVATE'}),encoding='utf-8')
        try:
            self.settings.symlink_to(outside)
        except OSError:
            return # Windows may not grant symlink creation to the test user.
        h=self.health()
        self.assertEqual((h['state'],h['configuration']),('unknown','unknown'))
        self.assertNotIn('SYNTHETIC_PRIVATE',json.dumps(h))

    def test_any_present_gate_disables_without_following_or_reading_it(self):
        target=self.root/'outside';target.write_text('SYNTHETIC_PRIVATE',encoding='utf-8')
        gate=self.state/'push-disabled'
        try:
            gate.symlink_to(target)
        except OSError:
            return # Windows may not grant symlink creation to the test user.
        h=self.health()
        self.assertEqual((h['state'],h['configuration']),('paused','disabled'))
        self.assertNotIn('SYNTHETIC_PRIVATE',json.dumps(h))


if __name__=='__main__':
    unittest.main()
