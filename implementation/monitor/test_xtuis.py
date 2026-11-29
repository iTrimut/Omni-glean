import json
import io
import sqlite3
import time
import tempfile
import unittest
import urllib.error
from email.message import Message
from datetime import datetime, timedelta
from unittest.mock import patch
import xtuis


MID='wx_20260623164956_8db1c691e77fe369'


class XtuisTests(unittest.TestCase):
    def test_old_generated_excerpt_is_removed_without_altering_original(self):
        body='正文首句。\n重点（原文摘录）：这是作者原话\n\n原文/作品说明：\n也属于原文'
        payload='【抖音 · 作者】\n主题：主题\n发布时间：今天\n重点（原文摘录）：正文首句。\n\n原文/作品说明：\n'+body
        result=xtuis._without_old_excerpt(payload)
        self.assertEqual(result,'【抖音 · 作者】\n主题：主题\n发布时间：今天\n原文/作品说明：\n'+body)
        self.assertEqual(xtuis._without_old_excerpt(body),body)

    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.db.row_factory=sqlite3.Row
        self.db.executescript('''CREATE TABLE posts(source TEXT,id TEXT,data TEXT,discovered_at TEXT);
          CREATE TABLE deliveries(client_id TEXT PRIMARY KEY,source TEXT,post_id TEXT,revision INTEGER,
          part INTEGER,kind TEXT,payload TEXT,status TEXT DEFAULT 'pending',accepted_at TEXT,last_result TEXT);''')
        self.config={'token':'fake-test-token'}
        xtuis._schema(self.db)
        # Exercise the transport against posts genuinely eligible for today's
        # policy, using a deterministic Beijing clock and trusted source times.
        self.policy_now=datetime.fromisoformat('2026-11-25T18:00:00+08:00')
        self.clock_patch=patch.object(xtuis,'_policy_clock',side_effect=lambda now=None: now or self.policy_now)
        self.clock_patch.start()
        self.addCleanup(self.clock_patch.stop)
        self.db.execute('INSERT INTO xtuis_policy_state VALUES (1,?)',
                        (xtuis._micros(self.policy_now.replace(hour=0)),))

    def tearDown(self):
        self.db.close()

    def post(self,post,published,parts,revision=1):
        old=datetime.fromisoformat(published.replace('Z','+00:00'))
        local=old.astimezone(self.policy_now.tzinfo)
        # Preserve the original test's relative order while placing all
        # transport fixtures after the initial watermark on the fixed day.
        offset=timedelta(hours=9+(local.day-20),minutes=local.hour,seconds=local.minute)
        published=(self.policy_now.replace(hour=0)+offset).isoformat()
        if not self.db.execute('SELECT 1 FROM posts WHERE id=?',(post,)).fetchone():
            self.db.execute('INSERT INTO posts VALUES(?,?,?,?)',('tonghuashun',post,json.dumps({'published_at':published}),'2026-11-01T00:00:00Z'))
            self.db.execute('INSERT INTO xtuis_trusted_publications VALUES (?,?,?,1)',('tonghuashun',post,published))
        for i,(kind,payload) in enumerate(parts):
            self.db.execute('INSERT INTO deliveries(client_id,source,post_id,revision,part,kind,payload) VALUES(?,?,?,?,?,?,?)',
                (f'{post}-{revision}-{i}','tonghuashun',post,revision,i,kind,payload))
        self.db.commit()

    def test_by_publish_order_one_post_and_full_parts(self):
        self.post('later','2026-11-23T12:00:00+08:00',[('text','new')])
        self.post('earlier','2026-11-23T03:00:00Z',[('text','raw one'),('text','raw two'),('image','https://example.com/a.png')])
        with patch.object(xtuis,'_post',return_value={'http':200,'msg_id':MID}) as req:
            outcome=xtuis.run(self.db,self.config)
        self.assertEqual(outcome['send']['state'],'dispatched')
        self.assertEqual([x['post_id'] for x in self.db.execute('SELECT d.post_id FROM deliveries d JOIN xtuis_items i USING(client_id)')],['earlier']*3)
        self.assertIn('raw one',req.call_args.args[2]);self.assertIn('raw two',req.call_args.args[2])
        self.assertTrue(all(x[0]=='pending' for x in self.db.execute("SELECT status FROM deliveries WHERE post_id='earlier'")))

    def test_unknown_response_and_crash_never_resend(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','first')])
        self.post('two','2026-11-21T00:00:00Z',[('text','second')])
        with patch.object(xtuis,'_post',return_value={'http':None}) as post:
            self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'unknown')
            self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'paused_unknown')
            self.assertEqual(post.call_count,1)
        self.db.execute("UPDATE xtuis_events SET state='sending'")
        self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'paused_sending')

    def test_http_408_is_unknown_not_definitely_failed(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','first')])
        with patch.object(xtuis,'_post',return_value={'http':408}):
            self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'unknown')
            self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'paused_unknown')

    def test_delivered_updates_text_and_honest_image_flags(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','test'),('image','https://example.com/a.jpg'),('image','/local/a.jpg')])
        with patch.object(xtuis,'_post',return_value={'http':200,'msg_id':MID}),patch.object(xtuis,'_query',return_value={'state':'provider_reported_success'}):
            xtuis.run(self.db,self.config)
            self.assertEqual(xtuis.check_events(self.db,self.config)['state'],'provider_reported_success')
        self.assertEqual([r[0] for r in self.db.execute('SELECT status FROM deliveries ORDER BY part')],['accepted','image_reference','image_unavailable'])

    def test_unknown_query_keeps_items_pending_and_blocks_new_send(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','first')])
        self.post('two','2026-11-21T00:00:00Z',[('text','second')])
        with patch.object(xtuis,'_post',return_value={'http':200,'msg_id':MID}) as post,patch.object(xtuis,'_query',return_value={'state':'unrecognized'}):
            xtuis.run(self.db,self.config)
            self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'awaiting_prior')
            self.assertEqual(post.call_count,1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM deliveries WHERE status='pending'").fetchone()[0],2)

    def test_old_channel_ownership_and_previous_revision_not_replayed(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','old')])
        self.post('one','2026-11-20T00:00:00Z',[('text','new')],revision=2)
        self.db.execute('CREATE TABLE pushplus_items(client_id TEXT,event_id TEXT)')
        self.db.execute('INSERT INTO pushplus_items VALUES(?,?)',('one-1-0','old'))
        xtuis._policy_observe(self.db)
        self.assertEqual(xtuis._policy_select(self.db),[])
        self.db.execute("UPDATE deliveries SET status='accepted' WHERE client_id='one-1-0'")
        self.assertEqual(xtuis._policy_select(self.db),[])

    def test_429_reserves_until_retry_and_never_fakes_delivery(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','first')])
        with patch.object(xtuis,'_post',return_value={'http':429,'retry_after':180}) as post:
            self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'rate_limited')
            self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'awaiting_prior')
            self.assertEqual(post.call_count,1)
        self.assertEqual(self.db.execute('SELECT status FROM deliveries').fetchone()[0],'pending')
        self.db.execute('UPDATE xtuis_events SET next_attempt=?,created_at=?',(time.time()-1,time.time()-20))
        self.db.commit()
        xtuis._clear_elapsed_rate_limit(self.db)
        self.assertEqual([x['client_id'] for x in xtuis._policy_select(self.db)],['one-1-0'])

    def test_partial_batch_never_truncates_and_blocks_later_parts(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','文'*1400) for _ in range(20)])
        with patch.object(xtuis,'_post',return_value={'http':200,'msg_id':MID}) as post:
            xtuis.run(self.db,self.config)
            self.assertLessEqual(len(xtuis._body('示例作者 · 内容更新',post.call_args.args[2])),xtuis.MAX_BODY)
            count=self.db.execute('SELECT COUNT(*) FROM xtuis_items').fetchone()[0]
            self.assertGreater(count,0);self.assertLess(count,20)
            self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'awaiting_prior')
            self.assertEqual(post.call_count,1)

    def test_dispatched_query_failure_and_daily_guard(self):
        for i in range(xtuis.DAY_LIMIT):
            self.db.execute('INSERT INTO xtuis_events(event_id,kind,account_id,state,created_at,changed_at) VALUES(?,?,?,?,?,?)',
                (str(i),'test','x','delivered',time.time()-20,time.time()-20))
        self.db.commit()
        self.assertEqual(xtuis._guard(self.db),'daily_limit_locally')

    def test_status_adapter_requires_explicit_recognized_state(self):
        # Parsing network responses is separately covered by HTTP mocking.
        with patch('urllib.request.build_opener') as build:
            class Response:
                status=200
                def __enter__(self): return self
                def __exit__(self,*a): pass
                def read(self,n): return b'{"status":"mystery"}'
            build.return_value.open.return_value=Response()
            self.assertEqual(xtuis._query(MID)['state'],'unrecognized')
            for response in (b'{"status":"success"}',b'{"status":"delivered"}',b'{"status":"failed"}',b'{"status":"processing"}'):
                with self.subTest(response=response):
                    Response.read=lambda self,n:response
                    self.assertEqual(xtuis._query(MID)['state'],'unrecognized')

    def test_query_early_returns_report_only_redacted_shape(self):
        class Response:
            status=200
            def __enter__(self): return self
            def __exit__(self,*a): pass
            def read(self,n): return self.body
        cases=(
            (b'plain SECRET', 'not_json'),
            (b'["SECRET"]', 'non_object'),
            (b'{"msg_id":"SECRET","status":"success","token":"SECRET"}', 'object'),
            (b'{"code":501,"error":"SECRET","token":"SECRET"}', 'object'),
        )
        with patch('urllib.request.build_opener') as build:
            for body,expected in cases:
                with self.subTest(expected=expected):
                    response=Response();response.body=body
                    build.return_value.open.return_value=response
                    result=xtuis._query(MID)
                    self.assertEqual(result['state'],'unrecognized')
                    self.assertEqual(result['response_schema']['type'],expected)
                    self.assertNotIn('SECRET',repr(result))
                    self.assertNotIn('token',repr(result))
        self.assertEqual(xtuis._query('invalid')['response_schema']['type'],'not_queried')

    def test_query_recognizes_only_correlated_observed_success(self):
        class Response:
            status=200
            def __enter__(self): return self
            def __exit__(self,*a): pass
            def read(self,n): return json.dumps(self.obj).encode()
        valid={'msg_id':MID,'status':'success','code':None}
        cases=[(valid,True),({**valid,'msg_id':'wrong-private'},False),
               ({'status':'success','code':None},False),
               ({'msg_id':MID,'status':'success'},False),
               ({**valid,'code':0},False),({**valid,'status':'processing'},False),
               ({**valid,'error':'failure'},False),({**valid,'error_code':12},False),
               ({**valid,'ok':False},False),({**valid,'success':False},False),
               ({**valid,'state':'failed'},False)]
        with patch('urllib.request.build_opener') as build:
            for obj,success in cases:
                with self.subTest(obj=obj):
                    response=Response();response.obj=obj
                    build.return_value.open.return_value=response
                    result=xtuis._query(MID)
                    self.assertEqual(result['state'], 'provider_reported_success' if success else 'unrecognized')
                    if 'msg_id' in obj:
                        self.assertEqual(result['response_schema']['msg_id_matches_request'],obj['msg_id']==MID)
                    self.assertNotIn(MID,repr(result))
                    self.assertNotIn('wrong-private',repr(result))

    def test_internal_images_and_local_paths_are_not_sent(self):
        for url in ('https://127.0.0.1/a.png','https://192.168.1.9/a','https://localhost/a',
                    'https://server.local/a','https://server.internal/a','https://printer/a'):
            self.assertFalse(xtuis._remote_image(url),url)
        self.assertTrue(xtuis._remote_image('https://example.com/a.png'))
        source='公开一行\n/Users/name/My Documents/private.png\n网页 https://127.0.0.1/private\n来源 https://example.com/Users/news\nC:\\Users\\person\\a.txt\n'
        redacted=xtuis._redacted_text(source)
        for private in ('/Users/name','Documents/private','127.0.0.1','C:\\Users'):
            self.assertNotIn(private,redacted)
        self.assertIn('https://example.com/Users/news',redacted)
        self.assertIn('公开一行',redacted)

    def test_text_redaction_is_recorded_honestly_after_delivery(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','/Users/name/private file.txt')])
        with patch.object(xtuis,'_post',return_value={'http':200,'msg_id':MID}) as post,patch.object(xtuis,'_query',return_value={'state':'provider_reported_success'}):
            xtuis.run(self.db,self.config)
            self.assertNotIn('/Users/name',post.call_args.args[2])
            xtuis.check_events(self.db,self.config)
        self.assertEqual(self.db.execute('SELECT status FROM deliveries').fetchone()[0],'text_redacted')

    def test_status_query_interruption_requires_manual_reconciliation(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','first')])
        with patch.object(xtuis,'_post',return_value={'http':200,'msg_id':MID}):
            xtuis.run(self.db,self.config)
        with patch.object(xtuis,'_query',side_effect=RuntimeError('simulated crash')) as query:
            self.assertEqual(xtuis.check_events(self.db,self.config)['state'],'query_interrupted')
            self.db.execute("UPDATE xtuis_runtime SET value=0 WHERE name='status_query_not_before'")
            self.db.commit()
            self.assertEqual(xtuis.check_events(self.db,self.config)['state'],'query_interrupted')
            self.assertEqual(query.call_count,1)

    def test_config_token_policy_matches_input_page(self):
        import setup_web
        for token,valid in (('x'*3,False),('x'*4,True),('x'*160,True),('x'*161,False),('abcd/ef',False)):
            self.assertEqual(bool(xtuis.TOKEN.fullmatch(token)),valid)
            self.assertEqual(bool(setup_web.TOKEN.fullmatch(token)),valid)

    def test_diagnostic_never_returns_sensitive_keys_or_values(self):
        specimen={'status':'success','msg_id':'wx_PRIVATE_ID','token':'SECRET',
                  'unknown_SUPERSECRET':'VALUE','data':{'message':'PRIVATE BODY','code':200,'ip':'1.2.3.4'}}
        rendered=json.dumps(xtuis._safe_shape(specimen))
        for secret in ('wx_PRIVATE_ID','SECRET','VALUE','PRIVATE BODY','1.2.3.4','token','unknown_SUPERSECRET','ip'):
            self.assertNotIn(secret,rendered)
        self.assertIn('status',rendered);self.assertIn('success',rendered)

    def test_manual_test_confirmation_does_not_verify_provider_or_enable(self):
        event=xtuis._reserve(self.db,self.config,'test',[])
        self.db.execute("UPDATE xtuis_events SET state='dispatched',msg_id=? WHERE event_id=?",(MID,event));self.db.commit()
        with self.assertRaises(ValueError):xtuis.confirm_test_in_wechat(self.db,self.config,event,False)
        result=xtuis.confirm_test_in_wechat(self.db,self.config,event,True)
        self.assertEqual(result['state'],'user_confirmed_only')
        self.assertFalse(xtuis.test_verified(self.db,self.config))
        self.assertEqual(self.db.execute('SELECT state FROM xtuis_events WHERE event_id=?',(event,)).fetchone()[0],'dispatched')
        self.db.execute("UPDATE xtuis_events SET state='provider_reported_success' WHERE event_id=?",(event,));self.db.commit()
        self.assertTrue(xtuis.test_verified(self.db,self.config))
        self.db.execute('DELETE FROM xtuis_test_evidence WHERE event_id=?',(event,));self.db.commit()
        self.assertFalse(xtuis.test_verified(self.db,self.config))
        xtuis.confirm_test_in_wechat(self.db,self.config,event,True)
        with self.assertRaises(ValueError):xtuis.confirm_test_in_wechat(self.db,{'token':'different-token'},event,True)
        self.db.execute("UPDATE xtuis_events SET kind='post' WHERE event_id=?",(event,));self.db.commit()
        with self.assertRaises(ValueError):xtuis.confirm_test_in_wechat(self.db,self.config,event,True)

    def test_network_error_never_leaks_credentials(self):
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect=OSError('fake-test-token secret')
            response=xtuis._post(self.config,'title','body')
        self.assertNotIn('token',repr(response)); self.assertIsNone(response['http'])

    def test_429_body_retry_is_honored_without_leaking_body(self):
        headers=Message()
        err=urllib.error.HTTPError('https://wx.xtuis.cn/fake-test-token.send',429,'slow',headers,
                                   io.BytesIO(b'{"retry_after_seconds":7200,"token":"private"}'))
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect=err
            result=xtuis._post(self.config,'title','body')
        self.assertEqual(result,{'http':429,'retry_after':7200})
        self.assertNotIn('private',repr(result));self.assertNotIn('token',repr(result))

    def test_query_429_takes_longer_of_header_and_body(self):
        headers=Message();headers['Retry-After']='300'
        err=urllib.error.HTTPError('https://msgstatus.xtuis.cn/status/'+MID,429,'slow',headers,
                                   io.BytesIO(b'{"retry_after_seconds":259200}'))
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect=err
            result=xtuis._query(MID)
        self.assertEqual(result,{'state':'rate_limited','retry_after':259200,
                                 'response_schema':{'type':'http_error','http_status':429}})

    def test_query_backoff_is_global_and_persists_across_restart(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','first')])
        with patch.object(xtuis,'_post',return_value={'http':200,'msg_id':MID}):
            xtuis.run(self.db,self.config)
        base=time.time()
        with patch.object(xtuis,'_query',return_value={'state':'rate_limited','retry_after':259200}) as query:
            with patch.object(xtuis.time,'time',return_value=base):
                self.assertEqual(xtuis.check_events(self.db,self.config)['state'],'rate_limited')
            with tempfile.NamedTemporaryFile() as temp:
                disk=sqlite3.connect(temp.name)
                self.db.backup(disk);disk.close()
                disk=sqlite3.connect(temp.name);disk.row_factory=sqlite3.Row
                try:
                    with patch.object(xtuis.time,'time',return_value=base+172801):
                        self.assertEqual(xtuis.check_events(disk,self.config)['state'],'query_wait')
                    self.assertEqual(query.call_count,1)
                    with patch.object(xtuis.time,'time',return_value=base+259201):
                        self.assertEqual(xtuis.check_events(disk,self.config)['state'],'rate_limited')
                    self.assertEqual(query.call_count,2)
                finally: disk.close()

    def test_interrupted_query_requires_explicit_reconciliation(self):
        self.post('one','2026-11-20T00:00:00Z',[('text','first')])
        with patch.object(xtuis,'_post',return_value={'http':200,'msg_id':MID}):
            xtuis.run(self.db,self.config)
        with patch.object(xtuis,'_query',side_effect=RuntimeError('interrupted')) as query:
            self.assertEqual(xtuis.check_events(self.db,self.config)['state'],'query_interrupted')
            self.assertEqual(xtuis.check_events(self.db,self.config)['state'],'query_interrupted')
            self.assertEqual(query.call_count,1)
        with self.assertRaises(ValueError):
            xtuis.clear_interrupted_query(self.db,False)
        self.assertTrue(self.db.execute("SELECT 1 FROM xtuis_runtime WHERE name='status_query_inflight'").fetchone())
        self.assertEqual(xtuis.clear_interrupted_query(self.db,True)['state'],'query_interruption_cleared')
        self.assertFalse(self.db.execute("SELECT 1 FROM xtuis_runtime WHERE name='status_query_inflight'").fetchone())
        self.assertEqual(xtuis.check_events(self.db,self.config)['state'],'query_wait')

    def test_oversize_item_is_quarantined_and_other_post_can_proceed(self):
        huge='x'*70000
        self.post('old','2026-11-20T00:00:00Z',[('text',huge),('text','same-post')])
        self.post('new','2026-11-21T00:00:00Z',[('text','other-post')])
        with patch.object(xtuis,'_post',return_value={'http':200,'msg_id':MID}) as post:
            first=xtuis.run(self.db,self.config)
            self.assertEqual(first['send']['state'],'content_quarantined')
            self.assertEqual(first['send']['reason'],'oversized')
            self.assertEqual(self.db.execute("SELECT payload FROM deliveries WHERE client_id='old-1-0'").fetchone()[0],huge)
            self.assertEqual(self.db.execute("SELECT status FROM deliveries WHERE client_id='old-1-0'").fetchone()[0],'xtuis_quarantined')
            self.assertEqual(xtuis.run(self.db,self.config)['send']['state'],'dispatched')
            self.assertEqual(post.call_count,1)
            self.assertEqual(self.db.execute('SELECT post_id FROM deliveries JOIN xtuis_items USING(client_id)').fetchone()[0],'new')


if __name__=='__main__':
    unittest.main()
