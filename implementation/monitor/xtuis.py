#!/usr/bin/env python3
"""Xtuis WeChat transport for the existing local monitor; no import-time I/O.

The gateway is asynchronous. HTTP acceptance is *not* a delivery receipt.
The exact live status response schema must be checked against a real test.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, time as daytime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import ipaddress
import json
from pathlib import Path
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / 'runtime' / 'xtuis.json'
MAX_BODY = 60000  # conservative margin below documented 64KB
MAX_RESPONSE = 65536
MAX_FINITE_DELAY = 315360000  # longer delays are quarantined indefinitely
QUERY_MIN_SECONDS = 15  # less than the service's 5 queries/minute/IP
SEND_MIN_SECONDS = 5  # less than the service's 30 sends/minute/account
DAY_LIMIT = 280  # reserve headroom for manual tests and shared use
MSG_ID = re.compile(r'wx_[0-9]{14}_[A-Za-z0-9_-]{8,128}\Z')
TOKEN = re.compile(r'[A-Za-z0-9_-]{4,160}\Z')
SAFE_KEYS=frozenset(('code','status','state','msg_id','message_id','id','data','result','success','ok','error'))
SAFE_STATUS=frozenset(('success','delivered','pending','processing','queued','failed','failure','fail','error','sent','ok','submitted'))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def credentials(path=CONFIG):
    obj = json.loads(Path(path).read_text(encoding='utf-8'))
    token = obj.get('token') if isinstance(obj, dict) else None
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError('Invalid Xtuis configuration.')
    return {'token': token}


def _account(config):
    return hashlib.sha256(config['token'].encode()).hexdigest()


def _schema(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS xtuis_events (
       event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, account_id TEXT NOT NULL,
       state TEXT NOT NULL, msg_id TEXT, created_at REAL NOT NULL,
       changed_at REAL NOT NULL, next_attempt REAL NOT NULL DEFAULT 0,
       last_query REAL NOT NULL DEFAULT 0, http_status INTEGER);
     CREATE TABLE IF NOT EXISTS xtuis_items (
       client_id TEXT PRIMARY KEY, event_id TEXT NOT NULL);
     CREATE INDEX IF NOT EXISTS xtuis_items_event ON xtuis_items(event_id);
     CREATE TABLE IF NOT EXISTS xtuis_runtime (
       name TEXT PRIMARY KEY, value REAL NOT NULL);
     CREATE TABLE IF NOT EXISTS xtuis_test_evidence (
       event_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, confirmed_at REAL NOT NULL);
     CREATE TABLE IF NOT EXISTS xtuis_trusted_publications (
       source TEXT NOT NULL, post_id TEXT NOT NULL, published_at TEXT NOT NULL,
       valid INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(source,post_id));
     CREATE TABLE IF NOT EXISTS xtuis_post_policy (
       source TEXT NOT NULL, post_id TEXT NOT NULL, state TEXT NOT NULL,
       published_us INTEGER, revision INTEGER,
       PRIMARY KEY(source,post_id));
     CREATE TABLE IF NOT EXISTS xtuis_policy_state (
       id INTEGER PRIMARY KEY CHECK(id=1), watermark_us INTEGER NOT NULL);
     CREATE TABLE IF NOT EXISTS xtuis_policy_order (
       sequence INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, post_id TEXT NOT NULL,
       UNIQUE(source,post_id));
     CREATE TABLE IF NOT EXISTS xtuis_skipped_posts (
       source TEXT NOT NULL, post_id TEXT NOT NULL, reason TEXT NOT NULL, skipped_at REAL NOT NULL,
       PRIMARY KEY(source,post_id));''')
    db.commit()


def _public_host(host):
    host=host.rstrip('.').lower()
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return ('.' in host and host!='localhost' and
                not host.endswith(('.localhost','.local','.internal')))


def _remote_image(value):
    try:
        p = urllib.parse.urlsplit(value)
        if not (len(value) <= 2048 and p.scheme == 'https' and p.hostname
                and not p.username and not p.password
                and not any(ord(c) < 32 for c in value)):
            return False
        return _public_host(p.hostname)
    except (TypeError, ValueError):
        return False


LOCAL_PATH = re.compile(r'(?i)(?:\bfile://|(?<![\w:/])/(?:Users|Volumes|private|tmp|var|home|mnt|media|run|etc)/|(?<![A-Za-z0-9])(?:[A-Z]:[\\/]|\\\\[A-Za-z0-9._-]+[\\/]))')
URLS = re.compile(r'https?://[^\s<>"\']+',re.I)


def _redacted_text(text):
    """Keep local file paths and obvious internal hosts on this computer.

    Hide complete affected lines, so a filename with spaces is not partially
    leaked. A DNS name can still resolve privately; no DNS guarantee is made.
    """
    output=[]
    for line in text.splitlines(keepends=True):
        sensitive=bool(LOCAL_PATH.search(line))
        for match in URLS.finditer(line):
            try:
                host=urllib.parse.urlsplit(match.group()).hostname
                if not host or not _public_host(host):
                    sensitive=True
            except ValueError:
                sensitive=True
        if sensitive:
            output.append('[本行包含本机路径或内部地址，已隐藏；请在本机归档查看]'+('\n' if line.endswith('\n') else ''))
        else:
            output.append(line)
    return ''.join(output)


def _without_old_excerpt(payload):
    """Remove only the old generated header; leave the original body intact."""
    if not re.match(r'^(?:\[1/\d+\]\n)?【(?:同花顺|抖音) · ',payload):
        return payload
    separator='\n\n原文/作品说明：\n'
    boundary=payload.find(separator)
    if boundary<0:
        return payload
    start=payload.rfind('\n重点（原文摘录）：',0,boundary)
    if start<0:
        return payload
    excerpt=payload[start+len('\n重点（原文摘录）：'):boundary]
    if '\n' in excerpt or len(excerpt)>121:
        return payload
    body=payload[boundary+len(separator):]
    expected=excerpt[:-1] if excerpt.endswith('…') else excerpt
    if not body.startswith(expected):
        return payload
    return payload[:start]+'\n原文/作品说明：\n'+body


def _content(rows):
    chunks = []
    for row in rows:
        if row['kind'] == 'text':
            payload=row['payload']
            if row['part']==0:
                payload=_without_old_excerpt(payload)
            chunks.append(_redacted_text(payload))
        elif row['kind'] == 'image':
            value = row['payload']
            chunks.append(('图片来源链接（可能失效或不可显示）：' + value)
                          if _remote_image(value) else '本地配图未上传，请在本机归档中查看。')
        else:
            raise ValueError('Unsupported queue part.')
    return '\n\n'.join(chunks)


def _instant(value):
    """Accept only a complete, timezone-aware source publication timestamp."""
    if not isinstance(value,str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})",value):
        return None
    try:
        return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(timezone.utc)
    except (ValueError,OverflowError):
        return None


def _micros(value):
    return int(value.timestamp()*1000000)


def _policy_clock(now=None):
    value=now if now is not None else datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError('A timezone-aware clock is required.')
    return value.astimezone(timezone.utc)


def _policy_records(db):
    result=[]
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    target_filter = """WHERE EXISTS (
        SELECT 1 FROM monitor_target_posts m JOIN monitor_active_targets a
        ON a.source=m.source AND a.target_id=m.target_id
        WHERE m.source=p.source AND m.post_id=p.id AND m.state='saved')""" if {
            'monitor_target_posts', 'monitor_active_targets'}.issubset(tables) else ""
    for row in db.execute("""SELECT p.source,p.id,p.data,t.published_at,t.valid
            FROM posts p LEFT JOIN xtuis_trusted_publications t
            ON t.source=p.source AND t.post_id=p.id """ + target_filter):
        stamp=_instant(row['published_at']) if row['valid']==1 else None
        try:
            record=json.loads(row['data'])
            current=_instant(record.get('published_at')) if isinstance(record,dict) else None
        except (ValueError,TypeError):
            current=None
        # Archive edits may alter a published timestamp. The verified original
        # stays the ordering authority; mismatched current content is held.
        result.append((row['source'],row['id'],stamp,stamp is not None and current==stamp))
    return result


def local_visible(db, archive_root):
    """Only current registered Markdown matching the local DB is sendable."""
    import archive_md
    import change_tracking
    visible=set()
    for entry in archive_md.read_entries(Path(archive_root)):
        if not isinstance(entry,dict) or not entry.get('source') or not entry.get('id'):
            continue
        key=(str(entry['source']),str(entry['id']))
        row=db.execute('SELECT data FROM posts WHERE source=? AND id=?',key).fetchone()
        if row is None:
            continue
        try:
            stored=json.loads(row[0])
            if isinstance(stored,dict) and change_tracking.content_hash(stored)==change_tracking.content_hash(entry):
                visible.add(key)
        except (TypeError,ValueError):
            continue
    return visible


def _already_owned(db,source,post_id):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='xtuis_skipped_posts'").fetchone() and db.execute(
        'SELECT 1 FROM xtuis_skipped_posts WHERE source=? AND post_id=?',(source,post_id)).fetchone():
        return True
    if db.execute("""SELECT 1 FROM deliveries WHERE source=? AND post_id=?
        AND status IN ('accepted','reconciled','image_reference','image_unavailable','text_redacted','xtuis_quarantined') LIMIT 1""",(source,post_id)).fetchone():
        return True
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ('xtuis_items','pushplus_items','grok_webhook_items'):
        if table in tables and db.execute(f"""SELECT 1 FROM deliveries d JOIN {table} i
            ON i.client_id=d.client_id WHERE d.source=? AND d.post_id=? LIMIT 1""",(source,post_id)).fetchone():
            return True
    return False


def _latest_revision(db,source,post_id):
    row=db.execute('SELECT MAX(revision) FROM deliveries WHERE source=? AND post_id=?',(source,post_id)).fetchone()
    return row[0] if row else None


def initialize_policy(db,now=None,*,reset=False,schema_ready=False,allowed_posts=None):
    """Snapshot local records only; caller must hold the collector run lock.

    Reset discards only prior local scheduling decisions, never delivery or
    provider-event evidence. A savepoint allows an outer maintenance
    transaction to roll the whole baseline change back safely.
    """
    if not schema_ready:
        _schema(db)
    now=_policy_clock(now)
    if not reset and db.execute('SELECT 1 FROM xtuis_policy_state WHERE id=1').fetchone():
        raise ValueError('Push policy already initialized.')
    today=now.astimezone(ZoneInfo('Asia/Shanghai')).date()
    records=_policy_records(db)
    eligible=[r for r in records if (allowed_posts is None or (r[0],r[1]) in allowed_posts) and r[2] is not None and r[2]<=now and
              r[2].astimezone(ZoneInfo('Asia/Shanghai')).date()==today]
    latest=max(eligible,key=lambda r:(r[2],r[0],r[1])) if eligible else None
    selected=0
    db.execute('SAVEPOINT xtuis_baseline')
    try:
        if reset:
            db.execute('DELETE FROM xtuis_post_policy')
            db.execute('DELETE FROM xtuis_policy_order')
            db.execute('DELETE FROM xtuis_policy_state')
        # Start at the activation instant: items published earlier but only
        # discovered later are historical and cannot enter the new flow.
        db.execute('INSERT INTO xtuis_policy_state VALUES (1,?)',(_micros(now),))
        for source,post_id,stamp,consistent in records:
            state=('skipped' if allowed_posts is not None and (source,post_id) not in allowed_posts else
                   'unknown' if stamp is None or not consistent else 'skipped')
            rev=None
            if latest and (source,post_id)==(latest[0],latest[1]) and consistent:
                rev=_latest_revision(db,source,post_id)
                if rev is not None and not _already_owned(db,source,post_id):
                    state='queued';selected=1
            db.execute('INSERT INTO xtuis_post_policy VALUES (?,?,?,?,?)',
                       (source,post_id,state,_micros(stamp) if stamp else None,rev))
            if state=='queued':
                db.execute('INSERT OR IGNORE INTO xtuis_policy_order(source,post_id) VALUES (?,?)',(source,post_id))
        db.execute('RELEASE SAVEPOINT xtuis_baseline')
    except BaseException:
        db.execute('ROLLBACK TO SAVEPOINT xtuis_baseline')
        db.execute('RELEASE SAVEPOINT xtuis_baseline')
        raise
    return {'initialized':True,'selected':selected}


def _policy_observe(db,now=None,*,allowed_posts=None):
    now=_policy_clock(now)
    row=db.execute('SELECT watermark_us FROM xtuis_policy_state WHERE id=1').fetchone()
    if not row:
        return False
    watermark=row[0]
    today=now.astimezone(ZoneInfo('Asia/Shanghai')).date()
    decisions=[]
    for source,post_id,stamp,consistent in _policy_records(db):
        prior=db.execute('SELECT state,published_us,revision FROM xtuis_post_policy WHERE source=? AND post_id=?',(source,post_id)).fetchone()
        if allowed_posts is not None and (source,post_id) not in allowed_posts:
            if prior and prior[0]=='queued':
                decisions.append((source,post_id,'held',prior[1],prior[2]))
            continue
        if prior and prior[0] not in ('unknown','held'):
            continue
        if stamp is None or not consistent:
            if not prior: decisions.append((source,post_id,'unknown',None,None))
            continue
        us=_micros(stamp)
        eligible=(stamp<=now and stamp.astimezone(ZoneInfo('Asia/Shanghai')).date()==today and
                  us>=watermark)
        revision=(prior[2] if prior is not None and prior[0]=='held' else _latest_revision(db,source,post_id)) if eligible else None
        owned_ok=(prior is not None and prior[0]=='held') or not _already_owned(db,source,post_id)
        state='queued' if eligible and revision is not None and owned_ok else 'skipped'
        decisions.append((source,post_id,state,us,revision))
    # All qualifying ties from this snapshot enter before the watermark moves.
    new_watermark=max([watermark]+[r[3] for r in decisions if r[3] is not None and r[3]<=_micros(now)])
    with db:
        for values in decisions:
            db.execute("""INSERT INTO xtuis_post_policy VALUES (?,?,?,?,?)
                ON CONFLICT(source,post_id) DO UPDATE SET state=excluded.state,
                published_us=excluded.published_us,revision=excluded.revision""",values)
            if values[2]=='queued':
                db.execute('INSERT OR IGNORE INTO xtuis_policy_order(source,post_id) VALUES (?,?)',(values[0],values[1]))
        db.execute('UPDATE xtuis_policy_state SET watermark_us=? WHERE id=1',(new_watermark,))
    return True


def _policy_select(db,now=None,*,allowed_posts=None):
    now=_policy_clock(now)
    today=now.astimezone(ZoneInfo('Asia/Shanghai')).date()
    records={(s,i):(stamp,consistent) for s,i,stamp,consistent in _policy_records(db)}
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for item in db.execute("SELECT p.* FROM xtuis_post_policy p JOIN xtuis_policy_order q USING(source,post_id) WHERE p.state='queued' ORDER BY p.published_us,q.sequence").fetchall():
        source,post_id,us,revision=item['source'],item['post_id'],item['published_us'],item['revision']
        if allowed_posts is not None and (source,post_id) not in allowed_posts:
            with db: db.execute("UPDATE xtuis_post_policy SET state='held' WHERE source=? AND post_id=?",(source,post_id))
            continue
        latest_revision=_latest_revision(db,source,post_id)
        if latest_revision != revision:
            # A wholly unsent post may safely use its current local revision;
            # once any part is owned by a transport, never mix revisions.
            if latest_revision is None or _already_owned(db,source,post_id):
                with db: db.execute("UPDATE xtuis_post_policy SET state='revision_conflict' WHERE source=? AND post_id=?",(source,post_id))
                return []
            revision=latest_revision
            with db: db.execute("UPDATE xtuis_post_policy SET revision=? WHERE source=? AND post_id=?",(revision,source,post_id))
        stamp,consistent=records.get((source,post_id),(None,False))
        # Never start another part of a post after its Beijing publication day.
        if stamp is None or not consistent or _micros(stamp)!=us:
            with db: db.execute("UPDATE xtuis_post_policy SET state='held' WHERE source=? AND post_id=?",(source,post_id))
            continue
        if stamp>now or stamp.astimezone(ZoneInfo('Asia/Shanghai')).date()!=today:
            with db: db.execute("UPDATE xtuis_post_policy SET state='skipped' WHERE source=? AND post_id=?",(source,post_id))
            continue
        if db.execute("SELECT 1 FROM deliveries WHERE source=? AND post_id=? AND revision=? AND status='xtuis_quarantined' LIMIT 1",(source,post_id,revision)).fetchone():
            with db: db.execute("UPDATE xtuis_post_policy SET state='quarantined' WHERE source=? AND post_id=?",(source,post_id))
            continue
        exclusions=' '.join(f'AND NOT EXISTS (SELECT 1 FROM {table} old WHERE old.client_id=d.client_id)'
            for table in ('pushplus_items','grok_webhook_items') if table in tables)
        rows=db.execute(f"""SELECT d.* FROM deliveries d WHERE d.source=? AND d.post_id=? AND d.revision=?
          AND d.status IN ('pending','baseline') AND NOT EXISTS
          (SELECT 1 FROM xtuis_items i WHERE i.client_id=d.client_id) {exclusions}
          ORDER BY d.part""",(source,post_id,revision)).fetchall()
        if rows:
            return rows
        # If any part is in a retained event, don't advance to another post;
        # normally the caller's global in-flight guard catches this first.
        unresolved=db.execute("""SELECT 1 FROM deliveries d JOIN xtuis_items i ON i.client_id=d.client_id
            JOIN xtuis_events e ON e.event_id=i.event_id WHERE d.source=? AND d.post_id=? AND d.revision=?
            AND e.state IN ('sending','unknown','failed','dispatched','rate_limited') LIMIT 1""",(source,post_id,revision)).fetchone()
        if unresolved:
            return []
        with db: db.execute("UPDATE xtuis_post_policy SET state='complete' WHERE source=? AND post_id=?",(source,post_id))
    return []


def _body(title, content):
    payload = urllib.parse.urlencode({'text': title, 'desp': content}).encode('utf-8')
    if len(content.encode('utf-8')) > MAX_BODY or len(payload) > MAX_BODY:
        raise ValueError('Encoded request exceeds safe size.')
    return payload


def _safe_shape(value,depth=0):
    """Fixed-key/type diagnostic only; no messages, ids, URLs or secrets."""
    if not isinstance(value,dict):
        return {'type':'non_object'}
    fields={}
    for key in sorted(k for k in value if isinstance(k,str) and k in SAFE_KEYS):
        item=value[key]
        if isinstance(item,dict) and depth<1:
            fields[key]=_safe_shape(item,depth+1)
        elif type(item) is bool:
            fields[key]={'type':'boolean'}
        elif type(item) is int:
            fields[key]={'type':'integer'}
            if key in ('code','status','state') and -9999<=item<=9999:
                fields[key]['value']=item
        elif isinstance(item,str):
            fields[key]={'type':'string'}
            if key in ('status','state') and item in SAFE_STATUS:
                fields[key]['value']=item
        elif item is None:
            fields[key]={'type':'null'}
        else:
            fields[key]={'type':'other'}
    return {'type':'object','fields':fields,'other_fields':sum(k not in SAFE_KEYS for k in value)}


def _retry_seconds(error, fallback):
    """Read only the provider's bounded retry metadata; never log its body."""
    raw_header=error.headers.get('Retry-After','').strip()
    header_seconds=None
    if raw_header.isdigit():
        header_seconds=float('inf') if len(raw_header)>10 else int(raw_header)
    elif raw_header:
        try:
            dt=parsedate_to_datetime(raw_header)
            if dt.tzinfo is None:
                dt=dt.replace(tzinfo=timezone.utc)
            header_seconds=max(0,int(dt.timestamp()-time.time()+0.999))
        except (TypeError,ValueError,OverflowError):
            pass
    body_seconds=None
    try:
        body=error.read(MAX_RESPONSE+1)
        obj=json.loads(body) if len(body)<=MAX_RESPONSE else None
        if isinstance(obj,dict) and type(obj.get('retry_after_seconds')) is int:
            body_seconds=obj['retry_after_seconds']
    except (ValueError,UnicodeError,OSError):
        pass
    # When both are present, wait for the longer interval.
    positive=[v for v in (header_seconds,body_seconds) if v is not None and v>=0]
    delay=max(60,max(positive) if positive else fallback)
    # Never shorten an advertised delay; absurd values suspend rather than retry.
    return float('inf') if delay>MAX_FINITE_DELAY else delay


def _post(config, title, content):
    body = _body(title,content)
    req = urllib.request.Request('https://wx.xtuis.cn/' + config['token'] + '.send',
        data=body, headers={'Content-Type':'application/x-www-form-urlencoded; charset=utf-8',
                            'Accept':'application/json'}, method='POST')
    try:
        with urllib.request.build_opener(NoRedirect()).open(req,timeout=20) as response:
            status=response.status
            raw=response.read(MAX_RESPONSE+1)
    except urllib.error.HTTPError as error:
        status=error.code
        delay=_retry_seconds(error,3600) if status==429 else 3600
        error.close()
        return {'http':status,'retry_after':delay}
    except (OSError, TimeoutError):
        return {'http':None}
    if len(raw)>MAX_RESPONSE:
        return {'http':status}
    try:
        obj=json.loads(raw)
    except (ValueError,UnicodeError):
        obj=None
    # Do not surface raw response body, url, request, token, or exception.
    candidate = obj.get('msg_id') if isinstance(obj,dict) else None
    if not candidate and isinstance(obj,dict) and isinstance(obj.get('data'),dict):
        candidate=obj['data'].get('msg_id')
    if isinstance(obj,dict) and (obj.get('ok') is False or
       ('code' in obj and (type(obj['code']) is not int or obj['code'] not in (0,200)))):
        candidate=None
    return {'http':status,'msg_id':candidate if isinstance(candidate,str) and MSG_ID.fullmatch(candidate) else None,
            'response_schema':_safe_shape(obj)}


def _query(msg_id):
    if not isinstance(msg_id,str) or not MSG_ID.fullmatch(msg_id):
        return {'state':'unrecognized','response_schema':{'type':'not_queried'}}
    req=urllib.request.Request('https://msgstatus.xtuis.cn/status/'+msg_id,headers={'Accept':'application/json'})
    try:
        with urllib.request.build_opener(NoRedirect()).open(req,timeout=15) as response:
            status=response.status
            raw=response.read(MAX_RESPONSE+1)
    except urllib.error.HTTPError as error:
        status=error.code
        delay=_retry_seconds(error,60) if status==429 else 60
        error.close()
        return {'state':'rate_limited' if status==429 else 'unavailable',
                'retry_after':delay,
                'response_schema':{'type':'http_error','http_status':status}}
    except (OSError,TimeoutError):
        return {'state':'unavailable','response_schema':{'type':'not_received'}}
    if status!=200:
        return {'state':'unavailable','response_schema':{'type':'http_error','http_status':status}}
    if len(raw)>MAX_RESPONSE:
        return {'state':'unavailable','response_schema':{'type':'response_too_large'}}
    try:
        obj=json.loads(raw)
    except (ValueError,UnicodeError):
        return {'state':'unrecognized','response_schema':{'type':'not_json'}}
    shape=_safe_shape(obj)
    # Correlate only by a boolean. Never include either identifier in output.
    if isinstance(obj,dict) and isinstance(obj.get('msg_id'),str):
        shape['msg_id_matches_request']=(obj['msg_id']==msg_id)
    # Narrowly recognize the observed response of a test the user received.
    # This reports only the provider's success status, not proven delivery of
    # each future message or successful rendering of its content.
    if (isinstance(obj,dict) and obj.get('msg_id')==msg_id and
        'code' in obj and obj['code'] is None and obj.get('status')=='success' and
        (obj.get('ok') is None or obj.get('ok') is True) and
        (obj.get('success') is None or obj.get('success') is True) and
        obj.get('state') in (None,'success') and obj.get('error') in (None,'') and
        (obj.get('error_code') is None or
         (type(obj.get('error_code')) is int and obj['error_code']==0))):
        return {'state':'provider_reported_success','response_schema':shape}
    return {'state':'unrecognized','response_schema':shape}


def _reserve(db, config, kind, rows):
    event=uuid.uuid4().hex
    stamp=time.time()
    with db:
        db.execute('INSERT INTO xtuis_events(event_id,kind,account_id,state,created_at,changed_at) VALUES (?,?,?,\'sending\',?,?)',
                   (event,kind,_account(config),stamp,stamp))
        db.executemany('INSERT INTO xtuis_items VALUES (?,?)',[(r['client_id'],event) for r in rows])
    return event


def _dispatch(db,config,event,title,content):
    response=_post(config,title,content)
    http=response.get('http')
    mid=response.get('msg_id')
    now=time.time()
    # An HTTP 408 can be generated by a proxy after upstream processing has
    # begun; unlike a definite rejection, it does not establish non-delivery.
    state=('dispatched' if isinstance(http,int) and 200<=http<300 and mid else
           'rate_limited' if http==429 else
           'failed' if isinstance(http,int) and 400<=http<500 and http!=408 else 'unknown')
    retry=max(60,response.get('retry_after',3600)) if state=='rate_limited' else 0
    with db:
        db.execute('UPDATE xtuis_events SET state=?,msg_id=?,changed_at=?,next_attempt=?,http_status=? WHERE event_id=?',
                   (state,mid if state=='dispatched' else None,now,now+retry if retry else 0,http,event))
    result={'state':state,'event_id':event}
    if 'response_schema' in response:
        result['response_schema']=response['response_schema']
    return result


def _guard(db):
    row=db.execute("SELECT state FROM xtuis_events WHERE state IN ('sending','unknown','failed') ORDER BY created_at LIMIT 1").fetchone()
    if row:
        return 'paused_'+row['state']
    latest=db.execute('SELECT MAX(created_at) FROM xtuis_events').fetchone()[0]
    if latest and time.time()-latest<SEND_MIN_SECONDS:
        return 'rate_limited_locally'
    tz=ZoneInfo('Asia/Shanghai')
    start=datetime.combine(datetime.now(tz).date(),daytime.min,tzinfo=tz).timestamp()
    if db.execute('SELECT COUNT(*) FROM xtuis_events WHERE created_at>=?',(start,)).fetchone()[0]>=DAY_LIMIT:
        return 'daily_limit_locally'
    return None


def check_events(db,config):
    _schema(db)
    row=db.execute("SELECT * FROM xtuis_events WHERE state='dispatched' AND account_id=? ORDER BY created_at LIMIT 1",(_account(config),)).fetchone()
    if not row:
        return {'checked':0}
    if db.execute("SELECT 1 FROM xtuis_runtime WHERE name='status_query_inflight'").fetchone():
        return {'checked':0,'state':'query_interrupted'}
    now=time.time()
    limit=db.execute("SELECT value FROM xtuis_runtime WHERE name='status_query_not_before'").fetchone()
    if (limit and now<float(limit[0])) or now-row['last_query']<QUERY_MIN_SECONDS:
        return {'checked':0,'state':'query_wait'}
    with db:
        # Reservation is durable before the network request, even after a crash.
        db.execute('UPDATE xtuis_events SET last_query=? WHERE event_id=?',(now,row['event_id']))
        db.execute("INSERT OR REPLACE INTO xtuis_runtime VALUES ('status_query_not_before',?)",(now+QUERY_MIN_SECONDS,))
        db.execute("INSERT OR REPLACE INTO xtuis_runtime VALUES ('status_query_inflight',?)",(now,))
    try:
        result=_query(row['msg_id'])
    except Exception:
        # Preserve the durable in-flight marker; after a crash or unexpected
        # error we cannot know whether the provider sent a longer Retry-After.
        return {'checked':0,'state':'query_interrupted'}
    state=result['state']
    with db:
        if state=='rate_limited':
            retry=result.get('retry_after',60)
            retry=retry if type(retry) in (int,float) and retry>0 else 60
            db.execute("INSERT OR REPLACE INTO xtuis_runtime VALUES ('status_query_not_before',?)",(time.time()+max(60,retry),))
        if state in ('provider_reported_success','failed'):
            db.execute('UPDATE xtuis_events SET state=?,changed_at=? WHERE event_id=? AND state=\'dispatched\'',(state,time.time(),row['event_id']))
            if state=='provider_reported_success':
                parts=db.execute('SELECT d.client_id,d.kind,d.payload FROM deliveries d JOIN xtuis_items i ON i.client_id=d.client_id WHERE i.event_id=? AND d.status IN (\'pending\',\'baseline\')',(row['event_id'],)).fetchall()
                for part in parts:
                    status=(('text_redacted' if _redacted_text(part['payload'])!=part['payload'] else 'accepted') if part['kind']=='text' else
                            'image_reference' if _remote_image(part['payload']) else 'image_unavailable')
                    db.execute('UPDATE deliveries SET status=?,accepted_at=CASE WHEN ?=\'accepted\' THEN datetime(\'now\') ELSE NULL END,last_result=? WHERE client_id=? AND status IN (\'pending\',\'baseline\')',
                        (status,status,json.dumps({'channel':'xtuis','provider_status':'provider_reported_success','image_rendered':False,'content_filter_possible':True}),part['client_id']))
        db.execute("DELETE FROM xtuis_runtime WHERE name='status_query_inflight'")
    report={'checked':1,'state':state}
    if 'response_schema' in result:
        report['response_schema']=result['response_schema']
    return report


def _clear_elapsed_rate_limit(db):
    with db:
        rows=db.execute("SELECT event_id FROM xtuis_events WHERE state='rate_limited' AND next_attempt<=?",(time.time(),)).fetchall()
        for r in rows:
            db.execute('DELETE FROM xtuis_items WHERE event_id=?',(r['event_id'],))
            db.execute("UPDATE xtuis_events SET state='released_rate_limit',changed_at=? WHERE event_id=?",(time.time(),r['event_id']))


def clear_interrupted_query(db, confirmed):
    """Allow an operator to reconcile a query interrupted before its response.

    Its unseen response could have contained Retry-After.  An operator must
    first verify the provider's current restriction and wait for it to expire;
    the regular persisted query interval is still respected after clearance.
    """
    if not confirmed:
        raise ValueError('Confirm that the provider query backoff has expired.')
    with db:
        deleted=db.execute("DELETE FROM xtuis_runtime WHERE name='status_query_inflight'").rowcount
    return {'state':'query_interruption_cleared' if deleted else 'no_interrupted_query'}


def run(db,config,*,archive_root=None):
    check=check_events(db,config)
    _clear_elapsed_rate_limit(db)
    try:
        visible=local_visible(db,archive_root) if archive_root is not None else None
    except Exception:
        return {'check':check,'send':{'state':'local_archive_unavailable'}}
    if not _policy_observe(db,allowed_posts=visible):
        return {'check':check,'send':{'state':'policy_not_initialized'}}
    conflicts=db.execute("SELECT COUNT(*) FROM xtuis_post_policy WHERE state='revision_conflict'").fetchone()[0]
    if conflicts:
        return {'check':check,'send':{'state':'revision_conflict','count':conflicts}}
    guard=_guard(db)
    if guard and guard.startswith('paused_'):
        return {'check':check,'send':{'state':guard}}
    if db.execute("SELECT 1 FROM xtuis_events WHERE state IN ('dispatched','rate_limited') LIMIT 1").fetchone():
        return {'check':check,'send':{'state':'awaiting_prior'}}
    if guard:
        return {'check':check,'send':{'state':guard}}
    rows=_policy_select(db,allowed_posts=visible)
    if not rows:
        conflicts=db.execute("SELECT COUNT(*) FROM xtuis_post_policy WHERE state='revision_conflict'").fetchone()[0]
        if conflicts:
            return {'check':check,'send':{'state':'revision_conflict','count':conflicts}}
        return {'check':check,'send':{'state':'idle'}}
    batch=[]
    for row in rows:
        try:
            _body('作者动态 · 内容更新',_content(batch+[row]))
        except ValueError:
            break
        batch.append(row)
    if not batch:
        first=rows[0]
        reason='unsupported_kind' if first['kind'] not in ('text','image') else 'oversized'
        # Preserve the original payload in the queue. This post/revision remains
        # blocked, but other posts can proceed on the next scheduled run.
        with db:
            db.execute("UPDATE deliveries SET status='xtuis_quarantined',last_result=? WHERE client_id=? AND status IN ('pending','baseline')",
                (json.dumps({'channel':'xtuis','reason':reason}),first['client_id']))
            db.execute("UPDATE xtuis_post_policy SET state='quarantined' WHERE source=? AND post_id=?",
                       (first['source'],first['post_id']))
        return {'check':check,'send':{'state':'content_quarantined','reason':reason,'client_id':first['client_id']}}
    event=_reserve(db,config,'post',batch)
    # Recheck immediately before dispatch: collection and batch construction may
    # cross Beijing midnight. No request has been made at this point.
    first=batch[0]
    now=_policy_clock()
    actual={(s,i):(stamp,consistent) for s,i,stamp,consistent in _policy_records(db)}
    stamp,consistent=actual.get((first['source'],first['post_id']),(None,False))
    policy=db.execute('SELECT state,published_us FROM xtuis_post_policy WHERE source=? AND post_id=?',
                      (first['source'],first['post_id'])).fetchone()
    try:
        still_visible=(archive_root is None or (first['source'],first['post_id']) in local_visible(db,archive_root))
    except Exception:
        still_visible=False
    if (not policy or policy['state']!='queued' or stamp is None or not consistent or
        not still_visible or _latest_revision(db,first['source'],first['post_id'])!=first['revision'] or
        _micros(stamp)!=policy['published_us'] or stamp>now or
        stamp.astimezone(ZoneInfo('Asia/Shanghai')).date()!=now.astimezone(ZoneInfo('Asia/Shanghai')).date()):
        with db:
            db.execute('DELETE FROM xtuis_items WHERE event_id=?',(event,))
            db.execute("UPDATE xtuis_events SET state='expired_unsent',changed_at=? WHERE event_id=?",(time.time(),event))
            db.execute("UPDATE xtuis_post_policy SET state='skipped' WHERE source=? AND post_id=?",(first['source'],first['post_id']))
        return {'check':check,'send':{'state':'expired_unsent'}}
    return {'check':check,'send':_dispatch(db,config,event,'作者动态 · 内容更新',_content(batch))}


def send_test(db,config):
    _schema(db)
    _clear_elapsed_rate_limit(db)
    guard=_guard(db)
    if guard:
        return {'state':guard}
    if db.execute("SELECT 1 FROM xtuis_events WHERE state IN ('dispatched','rate_limited') LIMIT 1").fetchone():
        return {'state':'awaiting_prior'}
    event=_reserve(db,config,'test',[])
    return _dispatch(db,config,event,'作者动态 · 测试','这是一条虾推啥推送测试消息。')


def test_verified(db,config):
    _schema(db)
    return bool(db.execute("""SELECT 1 FROM xtuis_events e JOIN xtuis_test_evidence t
        ON t.event_id=e.event_id AND t.account_id=e.account_id
        WHERE e.kind='test' AND e.state='provider_reported_success' AND e.account_id=?""",(_account(config),)).fetchone())


def confirm_test_in_wechat(db,config,event,confirmed):
    """Record user observation for one dispatched test; never claim delivery."""
    _schema(db)
    if not confirmed:
        raise ValueError('User must first confirm receipt in WeChat.')
    row=db.execute("SELECT kind,state,account_id,msg_id FROM xtuis_events WHERE event_id=?",(event,)).fetchone()
    if (not row or row['kind']!='test' or row['state'] not in ('dispatched','provider_reported_success') or
        row['account_id']!=_account(config) or not isinstance(row['msg_id'],str) or not MSG_ID.fullmatch(row['msg_id']) or
        db.execute('SELECT 1 FROM xtuis_items WHERE event_id=? LIMIT 1',(event,)).fetchone()):
        raise ValueError('Not an eligible unambiguous test event.')
    with db:
        db.execute('INSERT OR REPLACE INTO xtuis_test_evidence VALUES (?,?,?)',(event,_account(config),time.time()))
    return {'state':'user_confirmed_only','event_id':event,'provider_verified':False}


def main():
    from platform_support import configure_console, console_json
    configure_console()
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['test','check','status','confirm-test','release-failed','release-unknown','clear-query-interrupted'])
    parser.add_argument('--event-id')
    parser.add_argument('--confirmed-not-received',action='store_true')
    parser.add_argument('--confirmed-backoff-expired',action='store_true')
    parser.add_argument('--confirmed-in-wechat',action='store_true')
    args=parser.parse_args()
    from setup_support import apply_install_settings
    apply_install_settings(ROOT)
    from monitor import connect, STATE
    from platform_support import acquire_file_lock
    with closing(connect()) as db, (STATE/'run.lock').open('a') as lock:
        try:
            acquire_file_lock(lock,blocking=False)
        except BlockingIOError:
            print('Another monitor run is active; try later.')
            return 1
        try:
            gate = STATE / 'push-disabled'
            if args.command == 'test' and (gate.exists() or gate.is_symlink()):
                print('Push is disabled; no test message was sent.')
                return 1
            config=credentials()
            if args.command=='test':
                result=send_test(db,config)
            elif args.command=='check':
                result=check_events(db,config)
                result['test_verified']=test_verified(db,config)
            elif args.command=='status':
                _schema(db)
                rows=db.execute("SELECT event_id,kind,state,created_at FROM xtuis_events WHERE state IN ('sending','unknown','failed','dispatched','rate_limited') ORDER BY created_at").fetchall()
                quarantine=db.execute("SELECT client_id,last_result FROM deliveries WHERE status='xtuis_quarantined' ORDER BY rowid").fetchall()
                quarantined=[]
                for item in quarantine:
                    try:
                        reason=json.loads(item['last_result'] or '{}').get('reason')
                    except (ValueError,TypeError,AttributeError):
                        reason=None
                    quarantined.append({'client_id':item['client_id'],
                                        'reason':reason if reason in ('oversized','unsupported_kind') else 'unknown'})
                result={'test_verified':test_verified(db,config),'events_needing_attention':[dict(row) for row in rows],
                        'query_interrupted':bool(db.execute("SELECT 1 FROM xtuis_runtime WHERE name='status_query_inflight'").fetchone()),
                        'revision_conflicts':db.execute("SELECT COUNT(*) FROM xtuis_post_policy WHERE state='revision_conflict'").fetchone()[0],
                        'redacted_text_count':db.execute("SELECT COUNT(*) FROM deliveries WHERE status='text_redacted'").fetchone()[0],
                        'quarantined':quarantined}
            elif args.command=='clear-query-interrupted':
                _schema(db)
                result=clear_interrupted_query(db,args.confirmed_backoff_expired)
            elif args.command=='confirm-test':
                if not args.event_id:
                    parser.error('--event-id is required')
                result=confirm_test_in_wechat(db,config,args.event_id,args.confirmed_in_wechat)
            else:
                _schema(db)
                if not args.event_id:
                    parser.error('--event-id is required')
                if args.command=='release-unknown' and not args.confirmed_not_received:
                    parser.error('Verify provider and WeChat, then specify --confirmed-not-received')
                row=db.execute('SELECT state,account_id FROM xtuis_events WHERE event_id=?',(args.event_id,)).fetchone()
                allowed=('failed',) if args.command=='release-failed' else ('unknown','sending')
                if not row or row['account_id']!=_account(config) or row['state'] not in allowed:
                    raise ValueError('Event is not eligible for release.')
                with db:
                    db.execute('DELETE FROM xtuis_items WHERE event_id=?',(args.event_id,))
                    db.execute('UPDATE xtuis_events SET state=?,changed_at=? WHERE event_id=?',('released_'+row['state'],time.time(),args.event_id))
                result={'state':'released_for_next_cycle','event_id':args.event_id}
        except (OSError,ValueError,sqlite3.Error):
            print('Xtuis operation failed. Check local configuration and event state; no secrets were displayed.')
            return 1
    print(console_json(result, indent=2))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
