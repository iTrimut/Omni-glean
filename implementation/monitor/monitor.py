#!/usr/bin/env python3
"""Poll the two configured authors locally, queue records, send without any LLM."""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import archive_md
import change_tracking
from evidence_health import inspect_evidence
from platform_support import acquire_file_lock, get_desktop_dir

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("LOCAL_CONTENT_MONITOR_STATE_DIR", str(ROOT / "state")))
TZ = ZoneInfo("Asia/Shanghai")
COLLECTORS = {"tonghuashun": "ths_fetch", "douyin": "douyin_fetch"}
ARCHIVE = Path(os.environ.get("LOCAL_CONTENT_MONITOR_ARCHIVE_DIR", str(get_desktop_dir()/"作者内容归档")))
_SOURCE_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})\Z")


def source_publication_time(value):
    """Accept only a complete source timestamp with an explicit timezone."""
    if not isinstance(value, str) or not _SOURCE_TIME.fullmatch(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.utcoffset() is None:
            return None
        return parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')
    except (ValueError, OverflowError):
        return None


def register_trusted_publications(db, source, records):
    """Persist source-feed publication evidence; never infer a missing time.

    The caller commits with its own source collection or import transaction.
    Conflicts invalidate the post permanently until explicitly reconciled.
    """
    if source not in COLLECTORS or not isinstance(records, list):
        raise ValueError('Invalid source records.')
    db.execute('''CREATE TABLE IF NOT EXISTS xtuis_trusted_publications (
        source TEXT NOT NULL, post_id TEXT NOT NULL, published_at TEXT NOT NULL,
        valid INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(source,post_id))''')
    counts={'valid':0, 'skipped':0, 'conflicts':0}
    for record in records:
        if not isinstance(record,dict) or record.get('source') != source:
            counts['skipped'] += 1
            continue
        identifier=record.get('id')
        stamp=source_publication_time(record.get('published_at'))
        if isinstance(identifier,bool) or not isinstance(identifier,(str,int)) or not str(identifier).strip() or stamp is None:
            counts['skipped'] += 1
            continue
        identifier=str(identifier)
        row=db.execute('SELECT published_at,valid FROM xtuis_trusted_publications WHERE source=? AND post_id=?', (source,identifier)).fetchone()
        if row is None:
            db.execute('INSERT INTO xtuis_trusted_publications(source,post_id,published_at,valid) VALUES (?,?,?,1)',(source,identifier,stamp))
            counts['valid'] += 1
        elif source_publication_time(row[0]) != stamp:
            db.execute('UPDATE xtuis_trusted_publications SET valid=0 WHERE source=? AND post_id=?',(source,identifier))
            counts['conflicts'] += 1
        elif row[1] == 1:
            counts['valid'] += 1
        else:
            counts['conflicts'] += 1
    return counts


def now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def display_published_at(value) -> str:
    if not value:
        return "未知"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=TZ)
        return parsed.astimezone(TZ).strftime("%Y-%m-%d·%H:%M:%S")
    except (TypeError, ValueError):
        return str(value)


def connect() -> sqlite3.Connection:
    STATE.mkdir(mode=0o700, exist_ok=True)
    os.chmod(STATE, 0o700)
    db = sqlite3.connect(STATE / "monitor.sqlite3")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS posts (
          source TEXT NOT NULL, id TEXT NOT NULL, data TEXT NOT NULL,
          discovered_at TEXT NOT NULL, PRIMARY KEY(source,id));
        CREATE TABLE IF NOT EXISTS deliveries (
          client_id TEXT PRIMARY KEY, source TEXT NOT NULL, post_id TEXT NOT NULL,
          part INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
          last_attempt TEXT, accepted_at TEXT, last_result TEXT,
          UNIQUE(source,post_id,part));
        CREATE TABLE IF NOT EXISTS source_health (
          source TEXT PRIMARY KEY, last_attempt TEXT, last_success TEXT,
          count INTEGER, error TEXT);
        CREATE TABLE IF NOT EXISTS runtime (
          key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    columns = {row[1] for row in db.execute("PRAGMA table_info(deliveries)")}
    if "next_attempt" not in columns:
        db.execute("ALTER TABLE deliveries ADD COLUMN next_attempt REAL NOT NULL DEFAULT 0")
    change_tracking.ensure_schema(db)
    db.commit()
    os.chmod(STATE / "monitor.sqlite3", 0o600)
    return db


def _image_snapshot(image: dict, expected_hash: str) -> str | None:
    """Keep the actual changed bytes stable until Grok forwards this revision."""
    try:
        root = ARCHIVE.resolve(strict=True)
        path = Path(image["absolute_path"])
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            return None
        logical_root=ARCHIVE.absolute()
        path.relative_to(logical_root)
        probe = path
        while probe != logical_root:
            if probe.is_symlink() or probe.parent == probe:
                return None
            probe = probe.parent
        if not 0 < path.stat().st_size <= archive_md.media_cache.MAX_IMAGE_BYTES:
            return None
        with path.open("rb") as stream:
            data=stream.read(archive_md.media_cache.MAX_IMAGE_BYTES+1)
        if len(data)>archive_md.media_cache.MAX_IMAGE_BYTES or hashlib.sha256(data).hexdigest() != expected_hash:
            return None
        extension = archive_md.media_cache._image_extension(data[:32], "")
        directory = root / ".archive/notification_media"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if directory.is_symlink() or directory.parent.is_symlink() or not directory.resolve().is_relative_to(root):
            return None
        target = directory / (expected_hash + extension)
        if target.exists() and not target.is_symlink() and hashlib.sha256(target.read_bytes()).hexdigest() == expected_hash:
            return str(target)
        fd, temporary_name = tempfile.mkstemp(prefix=".notification-", dir=directory)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
            temporary.chmod(0o600)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        return str(target)
    except (OSError, ValueError, KeyError, RuntimeError, archive_md.media_cache.MediaCacheError):
        return None


def message_parts(post: dict) -> list[tuple[str, str]]:
    label = "同花顺" if post["source"] == "tonghuashun" else "抖音"
    original_text = post.get("text") or ""
    has_text = bool(original_text.strip())
    has_images = bool(post.get("images") or post.get("manual_image_refs"))
    text = original_text if has_text else ("（此动态仅含图片，作者未附文字说明。）" if has_images
                                          else "（此作品未附文字说明，见原链接。）")
    title=archive_md.effective_title(post)
    if title == "未命名内容" and has_images:
        title = "图片动态"
    revision=int(post.get("_revision") or 1)
    change=post.get("_change") or {}
    fields=change.get("fields") or []
    field_names={"title":"主题","text":"原文","published_at":"发布时间","images":"配图",
                 "manual_image_refs":"本地配图","cover_url":"视频封面","url":"原文链接","author":"作者",
                 "image_file_hashes":"图片内容"}
    changed=revision>1
    changes=""
    if changed:
        changes="本次变化："+"、".join(field_names.get(field,field) for field in fields)+"\n"
        before,after=change.get("before") or {},change.get("after") or {}
        for field in ("title","published_at","url","author"):
            if field in fields:
                old_value,new_value=before.get(field,''),after.get(field,'')
                if field == "published_at":
                    old_value,new_value=display_published_at(old_value),display_published_at(new_value)
                changes+=f"{field_names[field]}：{old_value} → {new_value}\n"
        if "text" in fields:
            changes+="原文已更新，以下为更新后的完整内容。\n"
    header = (f"【{label} · {post['author']}{' · 内容更新' if changed else ''}】\n"
              f"主题：{title}\n"
              f"发布时间：{display_published_at(post.get('published_at'))}\n"
              f"{changes}" + ("原文/作品说明：\n" if has_text else "内容：\n"))
    combined = f"{header}{text}\n\n来源：{post['url']}\n（本机自动采集）"
    # Split rather than truncate the collected text. All text precedes images.
    chunks = [combined[i:i+1400] for i in range(0, len(combined), 1400)]
    parts = [("text", chunk if len(chunks) == 1 else f"[{i+1}/{len(chunks)}]\n{chunk}")
             for i, chunk in enumerate(chunks)]
    # Empty change fields are used only to refresh signed URLs of an existing
    # pending revision, without creating new work.
    refreshing=changed and not fields
    # Cover metadata stays in the archive, but Douyin covers are never media
    # notifications, including signed/CDN aliases and cached local snapshots.
    cover_urls=[]
    if post.get("source")=="douyin":
        cover_urls=list(dict.fromkeys(value for value in
            (post.get("cover_url"), (change.get("before") or {}).get("cover_url"),
             (change.get("after") or {}).get("cover_url")) if isinstance(value,str) and value))
    cover_ids={change_tracking.image_identity(cover,{"cover_url":cover}) for cover in cover_urls}
    def is_cover_ref(reference):
        return bool(cover_ids) and change_tracking.image_identity(
            reference,{"cover_url":reference}) in cover_ids
    cover_paths={str(Path(value)) for image in post.get("local_images") or []
                 if is_cover_ref(image.get("url") or image.get("reference") or "")
                 for value in (image.get("path"),image.get("absolute_path")) if value}
    image_urls=list(post.get("images") or [])
    if changed and not refreshing:
        if "images" in fields:
            old_images=(change.get("before") or {}).get("images") or []
            old_ids={change_tracking.image_identity(url,post) for url in old_images}
            image_urls=[url for url in image_urls if change_tracking.image_identity(url,post) not in old_ids]
        else:
            image_urls=[]
        if post.get("source")!="douyin" and "cover_url" in fields and post.get("cover_url"):
            image_urls.append(post["cover_url"])
    def hashes(values):
        return {change_tracking.image_identity(ref,post):digest
                for value in values if isinstance(value,str) and "|" in value
                for ref,digest in [value.rsplit("|",1)] if digest}
    old_hashes=hashes((change.get("before") or {}).get("image_file_hashes") or [])
    actual_hashes=hashes(post.get("image_file_hashes") or [])
    local_payloads=[]
    for image in post.get("local_images") or []:
        reference=image.get("url") or image.get("path") or image.get("reference") or ""
        if is_cover_ref(reference) or any(str(Path(value)) in cover_paths
                for value in (image.get("path"),image.get("absolute_path")) if value):
            continue
        identity=change_tracking.image_identity(reference,post)
        digest=actual_hashes.get(identity)
        bytes_changed=("image_file_hashes" in fields and identity in old_hashes
                       and digest and old_hashes[identity]!=digest)
        manual_added=(image.get("status")=="manual" and
                      (not changed or refreshing or "manual_image_refs" in fields))
        if image.get("absolute_path") and digest and (bytes_changed or manual_added):
            snapshot=_image_snapshot(image,digest)
            if snapshot:
                local_payloads.append(snapshot)
                image_urls=[url for url in image_urls if change_tracking.image_identity(url,post)!=identity]
    for url in dict.fromkeys(image_urls):
        if isinstance(url, str) and url.startswith(("https://", "http://")) and not is_cover_ref(url):
            parts.append(("image", url))
    parts.extend(("image",path) for path in dict.fromkeys(local_payloads))
    return parts


def ingest(db: sqlite3.Connection, source: str, posts: list[dict]) -> int:
    for post in posts:
        if post.get("source")!=source or not post.get("author") or not post.get("id"):
            raise ValueError("Collector returned a mismatched author/source or missing post ID.")
    with db:
        report=change_tracking.sync_entries(db,posts,message_parts)
    return report["new"]+report["updated"]


def sync_markdown(db: sqlite3.Connection) -> dict:
    entries=archive_md.read_entries(ARCHIVE)
    with db:
        report=change_tracking.sync_entries(db,entries,message_parts)
    report.update({"files":len(entries),"directory":str(ARCHIVE)})
    return report


def collect(db: sqlite3.Connection, sources: list[str], limit: int) -> dict:
    result = {}
    for source in sources:
        attempted = now()
        try:
            module = importlib.import_module(COLLECTORS[source])
            known_ids = {row[0] for row in db.execute("SELECT id FROM posts WHERE source=?", (source,))}
            records = module.fetch_since(known_ids) if hasattr(module,"fetch_since") else module.fetch_posts(limit=limit)
            if not records:
                raise RuntimeError("The configured author returned no records; success is unverified.")
            archived=archive_md.sync_source_records(records,ARCHIVE)
            snapshot = STATE / f"{source}_latest.json"
            temporary = snapshot.with_suffix(".tmp")
            temporary.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.chmod(0o600)
            temporary.replace(snapshot)
            with db:
                register_trusted_publications(db,source,records)
                db.execute("""INSERT INTO source_health VALUES (?,?,?,?,?)
                    ON CONFLICT(source) DO UPDATE SET last_attempt=excluded.last_attempt,
                    last_success=excluded.last_success,count=excluded.count,error=NULL""",
                    (source, attempted, now(), len(records), None))
            result[source] = {"ok": True, "fetched": len(records),
                              "new":archived["created"],"updated":archived["updated"],
                              "archive_errors":archived["errors"]}
        except Exception as exc:
            # Collectors must use credential-free exception messages.
            error = f"{type(exc).__name__}: {str(exc)[:400]}"
            with db:
                db.execute("""INSERT INTO source_health (source,last_attempt,error) VALUES (?,?,?)
                    ON CONFLICT(source) DO UPDATE SET last_attempt=excluded.last_attempt,error=excluded.error""",
                    (source, attempted, error))
            result[source] = {"ok": False, "error": error}
    return result


def deliver(db: sqlite3.Connection, max_messages: int) -> list[dict]:
    import wechat_send
    results = []
    try:
        route = wechat_send.load_route()
        route_version = hashlib.sha256((route.token + "\0" + route.context_token).encode()).hexdigest()
    except Exception:
        route_version = "unavailable"
    blocked = db.execute("SELECT value FROM runtime WHERE key='blocked_route'").fetchone()
    if blocked and blocked["value"] == route_version:
        return [{"source": None, "post_id": None, "kind": "deferred", "result": {
            "ok": False, "status": "deferred", "error": {"category": "session",
            "message": "Waiting for Weixin re-authentication; no request was sent."}}}]
    for _ in range(max_messages):
        item = db.execute("""SELECT d.*,p.data FROM deliveries d
            JOIN posts p ON p.source=d.source AND p.id=d.post_id
            WHERE d.status='pending' AND d.next_attempt<=? AND NOT EXISTS (
              SELECT 1 FROM deliveries earlier WHERE earlier.source=d.source
              AND earlier.post_id=d.post_id AND earlier.revision=d.revision
              AND earlier.part<d.part AND earlier.status NOT IN ('accepted','reconciled'))
            ORDER BY p.discovered_at,p.rowid,d.revision,d.part LIMIT 1""", (time.time(),)).fetchone()
        if not item:
            break
        if item["kind"] == "text":
            response = wechat_send.send_text(item["payload"], item["client_id"])
        else:
            sender = getattr(wechat_send, "send_image", None)
            if sender is None:
                response = {"ok": False, "error": {"category": "image_setup", "message": "Image sender is not ready."}}
            else:
                post = json.loads(item["data"])
                observed_hosts = post.get("verified_image_hosts") or []
                response = sender(item["payload"], item["client_id"], verified_douyin_hosts=observed_hosts)
        accepted = bool(response.get("ok")) and response.get("status") == "accepted"
        with db:
            db.execute("""UPDATE deliveries SET attempts=attempts+1,last_attempt=?,
                status=?,accepted_at=?,last_result=?,next_attempt=? WHERE client_id=?""",
                (now(), "accepted" if accepted else "pending", now() if accepted else None,
                 json.dumps(response, ensure_ascii=False), 0 if accepted else time.time() + 300, item["client_id"]))
            if not accepted and (response.get("error") or {}).get("category") == "session":
                db.execute("INSERT OR REPLACE INTO runtime VALUES ('blocked_route',?)", (route_version,))
            elif accepted:
                db.execute("DELETE FROM runtime WHERE key='blocked_route'")
        results.append({"source": item["source"], "post_id": item["post_id"],
                        "kind": item["kind"], "result": response})
        # A media problem holds that post without blocking other posts; a dead
        # session stops the account until credentials/context change.
        if not accepted and (response.get("error") or {}).get("category") in ("session", "configuration"):
            break
    return results


def status(db: sqlite3.Connection) -> dict:
    has_xtuis = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='xtuis_events'").fetchone()
    if has_xtuis:
        relay_blocked=db.execute("SELECT state AS value FROM xtuis_events WHERE state IN ('unknown','sending','failed') LIMIT 1").fetchone()
        if not relay_blocked and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='xtuis_runtime'").fetchone():
            relay_blocked=db.execute("SELECT 'query_interrupted' AS value FROM xtuis_runtime WHERE name='status_query_inflight' LIMIT 1").fetchone()
        channel='Xtuis WeChat official account'
    else:
        relay_blocked=None
        channel='Xtuis WeChat official account'
    return {
        "checked_at": now(), "runner": "local Python + Node collection; no LLM calls while collecting",
        "forwarding": {"channel":channel, "blocked":bool(relay_blocked),
                       "block_reason":relay_blocked["value"] if relay_blocked else None},
        "sources": [dict(row) for row in db.execute("SELECT * FROM source_health ORDER BY source")],
        "posts": db.execute("SELECT COUNT(*) FROM posts").fetchone()[0],
        "markdown_archive":str(ARCHIVE),
        "content_revisions":db.execute("SELECT COUNT(*) FROM post_revisions").fetchone()[0],
        "messages": {row["status"]: row["n"] for row in db.execute("SELECT status,COUNT(*) n FROM deliveries GROUP BY status")},
        "last_send": [dict(row) for row in db.execute("""SELECT source,post_id,kind,status,attempts,last_attempt,last_result
            FROM deliveries WHERE last_attempt IS NOT NULL ORDER BY last_attempt DESC,rowid DESC LIMIT 2""")],
    }


def main() -> int:
    """Use the explicit-target runner; never start a legacy forwarding route."""
    from multi_monitor import main as run_multi
    return run_multi()


if __name__ == "__main__":
    sys.exit(main())
