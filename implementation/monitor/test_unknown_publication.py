import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STAGE = ROOT
RUNTIME = ROOT
sys.path.insert(0, str(RUNTIME))


def load(name):
    spec = importlib.util.spec_from_file_location('unknown_time_' + name, STAGE / (name + '.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


archive = load('archive_md')
ths = load('ths_fetch')
douyin = load('douyin_fetch')
import change_tracking


class UnknownPublicationTests(unittest.TestCase):
    def test_ths_missing_or_invalid_time_keeps_entire_feed(self):
        feed={'status_code':0,'data':{'contents':[
            {'info':{'id':'a','ctime':None,'title':'A'},'abstract':{'content':'A'}},
            {'info':{'id':'b','ctime':'invalid','title':'B'},'abstract':{'content':'B'}},
            {'info':{'id':'c','ctime':1700000000000,'title':'C'},'abstract':{'content':'C'}},
        ]}}
        rows=ths.normalize_feed(feed, {"platform":"tonghuashun", "account_id":"synthetic"})
        by_id={r['id']:r for r in rows}
        self.assertEqual(set(by_id),{'a','b','c'})
        self.assertEqual(by_id['a']['published_at'],'')
        self.assertEqual(by_id['b']['published_at'],'')
        self.assertIn('+08:00',by_id['c']['published_at'])

    def test_douyin_missing_or_invalid_time_keeps_entire_page(self):
        author={'sec_uid':'synthetic-sec','uid':'42','nickname':'synthetic'}
        feed={'status_code':0,'aweme_list':[
            {'aweme_id':'1','author':author,'desc':'A'},
            {'aweme_id':'2','author':author,'desc':'B','create_time':float('inf')},
            {'aweme_id':'3','author':author,'desc':'C','create_time':1700000000},
        ]}
        rows=douyin._normalize(feed,20,{"platform":"douyin", "account_id":"synthetic-sec", "author_uid":"42"})
        self.assertEqual([r['published_at'] for r in rows[:2]],['',''])
        self.assertIn('+08:00',rows[2]['published_at'])

    def test_unknown_is_archived_read_and_ingested_without_inventing_time(self):
        record={'source':'tonghuashun','id':'1','author':'示例作者','title':'主题','text':'内容','url':'https://example.com/a','published_at':'','images':[]}
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            result=archive.sync_source_records([record],root)
            self.assertEqual(result['created'],1)
            self.assertEqual(result['errors'],[])
            path=next(root.glob('*.md'))
            self.assertTrue(path.name.startswith('未知发布时间_'))
            self.assertIn('- 发布时间：未知',path.read_text())
            entries=archive.read_entries(root)
            self.assertEqual(len(entries),1)
            self.assertEqual(entries[0]['published_at'],'')
            db=sqlite3.connect(':memory:')
            self.addCleanup(db.close)
            db.execute('create table posts(source text not null,id text not null,data text not null,discovered_at text not null,primary key(source,id))')
            change_tracking.sync_entries(db,entries,lambda entry:[('text',entry['text'])])
            saved=json.loads(db.execute('select data from posts').fetchone()[0])
            self.assertEqual(saved['published_at'],'')

    def test_unknown_temporarily_does_not_erase_previously_known_time(self):
        record={'source':'tonghuashun','id':'1','author':'示例作者','title':'主题','text':'内容','url':'https://example.com/a','published_at':'2026-11-25T10:00:00+08:00','images':[]}
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            archive.sync_source_records([record],root)
            archive.sync_source_records([{**record,'published_at':'','text':'更新'}],root)
            self.assertEqual(archive.read_entries(root)[0]['published_at'],record['published_at'])

    def test_naive_time_is_not_inferred(self):
        self.assertEqual(archive._published_or_unknown('2026-11-25T08:00:00'),'')
        self.assertEqual(archive._published_or_unknown('2026-11-25'),'')
        self.assertEqual(archive._published_or_unknown('not-a-date'),'')


if __name__=='__main__':
    unittest.main()
