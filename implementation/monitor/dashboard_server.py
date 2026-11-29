#!/usr/bin/env python3
"""Read the desktop Markdown archive through a loopback-only reading window."""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import mimetypes
import os
import re
import sqlite3
import stat
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo
from platform_support import get_desktop_dir

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "dashboard"
ARCHIVE = get_desktop_dir() / "作者内容归档"
STATUS_DB = ROOT / "state/monitor.sqlite3"
TZ = ZoneInfo("Asia/Shanghai")
CONFIRMATION_TIMEOUT = 600
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif"}
STATIC_FILES = {"/": ("index.html", "text/html; charset=utf-8"),
                "/app.css": ("app.css", "text/css; charset=utf-8"),
                "/app.js": ("app.js", "text/javascript; charset=utf-8")}


def inside(root: Path, value: str | Path) -> Path | None:
    """Resolve paths and symlinks, accepting existing archive files only."""
    try:
        candidate = Path(value)
        candidate = (candidate if candidate.is_absolute() else root / candidate).resolve(strict=True)
        candidate.relative_to(root.resolve())
        return candidate if candidate.is_file() else None
    except (ValueError, OSError, RuntimeError):
        return None


def image_path(root: Path, value: str | Path) -> Path | None:
    if not isinstance(value, (str, Path)) or not str(value) or "\x00" in str(value):
        return None
    try:
        if urlsplit(str(value)).scheme:
            return None
    except ValueError:
        return None
    candidate = inside(root, value)
    return candidate if candidate and candidate.suffix.lower() in IMAGE_SUFFIXES else None


def _public_link(value) -> str:
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password:
            return value
    except ValueError:
        pass
    return ""


def read_snapshot(root: Path) -> dict:
    """The source of every entry is archive_md.read_entries, never SQLite."""
    module = importlib.import_module("archive_md")
    rows = module.read_entries(root)
    if not isinstance(rows, list):
        raise ValueError("The Markdown archive reader must return a list.")
    entries = []
    for original in rows:
        if not isinstance(original, dict):
            continue
        md = inside(root, str(original.get("md_path") or ""))
        if not md or md.suffix.lower() != ".md":
            continue
        entry = {key: str(original.get(key) or "") for key in
                 ("source", "author", "id", "title", "text", "published_at", "updated_at", "content_hash")}
        entry["url"] = _public_link(original.get("url"))
        entry["md_path"] = md.relative_to(root.resolve()).as_posix()
        entry["key"] = entry["source"] + ":" + entry["id"]
        stat = md.stat()
        image_hashes = original.get("image_file_hashes") or []
        image_hashes = sorted(value for value in image_hashes if isinstance(value, str)) if isinstance(image_hashes, list) else []
        entry["version"] = hashlib.sha256(
            (str(stat.st_mtime_ns) + "\0" + entry["content_hash"] + "\0" + entry["title"] + "\0" + entry["text"]
             + "\0" + json.dumps(image_hashes, ensure_ascii=False, separators=(",", ":"))).encode()
        ).hexdigest()[:20]
        entry["modified_at"] = datetime.fromtimestamp(stat.st_mtime, TZ).isoformat()
        originals = original.get("images") or []
        originals = [value for value in originals if isinstance(value, str)] if isinstance(originals, list) else []
        cached = original.get("local_images") or []
        cached = cached if isinstance(cached, list) else []
        media = []
        known = set()
        unavailable = 0
        for image in cached:
            value = image.get("path") if isinstance(image, dict) else image
            candidate = image_path(root, value) if value else None
            if not candidate and value and not Path(str(value)).is_absolute():
                candidate = image_path(root, md.parent / unquote(str(value)))
            if not candidate:
                unavailable += 1
                continue
            relative = candidate.relative_to(root.resolve()).as_posix()
            if relative in known:
                continue
            known.add(relative)
            image_stat = candidate.stat()
            media.append({"path": relative, "version": str(image_stat.st_mtime_ns),
                          "size": image_stat.st_size})
        entry["media"] = media
        entry["image_count"] = max(len(originals), len(cached), len(media))
        entry["unavailable_images"] = max(unavailable, entry["image_count"] - len(media))
        entries.append(entry)
    entries.sort(key=lambda entry: (entry["published_at"], entry["key"]), reverse=True)
    serialized = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return {"entries": entries, "version": hashlib.sha256(serialized.encode()).hexdigest(),
            "archive_name": root.name}


def _success_time(value) -> str | None:
    # The database can also contain arbitrary error text and credentials. Only
    # validated timestamps, fixed names, counts and booleans cross this boundary.
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.isoformat(timespec="seconds") if parsed.tzinfo else None
    except ValueError:
        return None


def _publication_micros(value):
    """Validate and normalize a source publication time without guessing."""
    if not isinstance(value,str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})",value):
        return None
    try:
        dt=datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(timezone.utc)
        return int(dt.timestamp()*1000000)
    except (ValueError,OverflowError,OSError):
        return None


def _policy_queue_counts(db,tables,timestamp):
    """Count only currently eligible policy posts, not historical deliveries."""
    if not {'xtuis_post_policy','xtuis_trusted_publications','posts'}.issubset(tables):
        return 0,0
    now=datetime.fromtimestamp(timestamp,TZ)
    start=now.replace(hour=0,minute=0,second=0,microsecond=0)
    lower=int(start.timestamp()*1000000)
    upper=min(int((start+timedelta(days=1)).timestamp()*1000000)-1,int(timestamp*1000000))
    legacy=[table for table in ('pushplus_items','grok_webhook_items') if table in tables]
    exclusions=' '.join(f'AND NOT EXISTS (SELECT 1 FROM {table} li WHERE li.client_id=d.client_id)' for table in legacy)
    assigned='AND NOT EXISTS (SELECT 1 FROM xtuis_items xi WHERE xi.client_id=d.client_id)' if 'xtuis_items' in tables else ''
    queued=waiting=0
    rows=db.execute('''SELECT q.source,q.post_id,q.revision,q.published_us,t.published_at,p.data
        FROM xtuis_post_policy q JOIN xtuis_trusted_publications t
        ON t.source=q.source AND t.post_id=q.post_id AND t.valid=1
        JOIN posts p ON p.source=q.source AND p.id=q.post_id
        WHERE q.state='queued' AND q.published_us BETWEEN ? AND ?''',(lower,upper)).fetchall()
    for row in rows:
        try:
            record=json.loads(row['data'])
            current=_publication_micros(record.get('published_at')) if isinstance(record,dict) else None
        except (TypeError,ValueError):
            continue
        if _publication_micros(row['published_at'])!=row['published_us'] or current!=row['published_us']:
            continue
        args=(row['source'],row['post_id'],row['revision'])
        unassigned=db.execute(f'''SELECT 1 FROM deliveries d
            WHERE d.source=? AND d.post_id=? AND d.revision=?
            AND d.status IN ('pending','baseline') {assigned} {exclusions} LIMIT 1''',args).fetchone()
        inflight=None
        if {'xtuis_items','xtuis_events'}.issubset(tables):
            inflight=db.execute('''SELECT 1 FROM deliveries d
                JOIN xtuis_items i ON i.client_id=d.client_id
                JOIN xtuis_events e ON e.event_id=i.event_id
                WHERE d.source=? AND d.post_id=? AND d.revision=? AND e.state='dispatched' LIMIT 1''',args).fetchone()
        if unassigned or inflight:
            queued+=1
            waiting+=bool(inflight)
    return queued,waiting


def _installed_channel(database: Path) -> str:
    """Read only the local channel choice and gate; never return file content.

    The installer places the DB in <install>/state and settings in <install>.
    If that relationship, either path, or the configuration cannot be verified,
    return unknown rather than suggesting that sending is enabled or stopped.
    """
    database = Path(os.path.abspath(Path(database).expanduser()))
    state, root = database.parent, database.parent.parent
    if database.name != 'monitor.sqlite3' or state.name != 'state':
        return 'unknown'
    try:
        for directory in (root, state):
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode) or
                getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
                return 'unknown'
        info = database.lstat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or
            getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
            return 'unknown'
        gate = state / 'push-disabled'
        try:
            gate.lstat()
        except FileNotFoundError:
            pass
        else:
            # The collector itself treats any present gate, including a link,
            # as disabled and never reads its content.
            return 'disabled'
        path = root / 'collector-settings.json'
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or info.st_size > 8192 or
            getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
            return 'unknown'
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        try:
            opened, current = os.fstat(fd), path.lstat()
            if (not stat.S_ISREG(opened.st_mode) or opened.st_size > 8192 or
                (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino) or
                stat.S_ISLNK(current.st_mode) or
                getattr(current, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
                return 'unknown'
            with os.fdopen(fd, 'r', encoding='utf-8') as stream:
                fd = -1
                value = json.loads(stream.read(8193))
        finally:
            if fd != -1:
                os.close(fd)
        if not isinstance(value, dict) or value.get('channel') not in ('none', 'xtuis'):
            return 'unknown'
        return 'disabled' if value['channel'] == 'none' else 'enabled'
    except (OSError, ValueError, UnicodeError, RuntimeError):
        return 'unknown'


def read_health(database: Path, *, timestamp: float | None = None) -> dict:
    """Read delivery metadata only; never run monitor code or return raw rows."""
    timestamp = time.time() if timestamp is None else timestamp
    unavailable = {"available": False, "forwarding": {"state": "unavailable"}}
    db = None
    try:
        # mode=ro cannot create a missing database. Do not use immutable=1: the
        # collector may have committed newer receipts in a live WAL file.
        uri = database.expanduser().resolve().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=0.25)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        counts = dict(db.execute("""SELECT
            SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending,
            SUM(CASE WHEN status='accepted' THEN 1 ELSE 0 END) AS accepted,
            SUM(CASE WHEN status='reconciled' THEN 1 ELSE 0 END) AS reconciled,
            SUM(CASE WHEN status='baseline' THEN 1 ELSE 0 END) AS baseline,
            SUM(CASE WHEN status NOT IN ('pending','accepted','reconciled','baseline')
                THEN 1 ELSE 0 END) AS other FROM deliveries""").fetchone())
        counts = {key: int(value or 0) for key, value in counts.items()}
        paused = bool(db.execute("SELECT 1 FROM runtime WHERE key='grok_delivery_blocked' LIMIT 1").fetchone())
        sources = []
        for source in ("tonghuashun", "douyin"):
            row = db.execute("SELECT last_success FROM source_health WHERE source=?", (source,)).fetchone()
            sources.append({"source": source, "last_success": _success_time(row[0]) if row else None})
        waiting, events, oldest = 0, 0, None
        tables = {row[0] for row in db.execute("""SELECT name FROM sqlite_master
            WHERE type='table' AND name IN ('grok_webhook_events','grok_webhook_items')""")}
        if len(tables) == 2:
            row = db.execute("""SELECT COUNT(DISTINCT d.client_id) AS messages,
                COUNT(DISTINCT e.event_id) AS events,
                MIN(COALESCE(e.dispatched_at,e.last_attempt,e.created_at)) AS oldest
                FROM deliveries d JOIN grok_webhook_items i ON i.client_id=d.client_id
                JOIN grok_webhook_events e ON e.event_id=i.event_id
                WHERE d.status='pending' AND e.status IN ('sending','dispatched','unknown')""").fetchone()
            waiting, events = int(row["messages"]), int(row["events"])
            try:
                started = float(row["oldest"])
                if math.isfinite(started) and started > 0:
                    oldest = max(0, int(timestamp - started))
            except (ValueError, TypeError, OverflowError):
                pass
        all_tables={row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # This build is dedicated to Xtuis even before its first test creates
        # the Xtuis tables. Legacy events must never masquerade as this channel.
        channel='xtuis'
        previous_grok_events=events
        previous_pushplus_unresolved=(db.execute("SELECT COUNT(*) FROM pushplus_events WHERE state IN ('sending','unknown','failed','dispatched')").fetchone()[0]
                                      if 'pushplus_events' in all_tables else 0)
        quarantined=redacted=0
        revision_conflicts=(int(db.execute("SELECT COUNT(*) FROM xtuis_post_policy WHERE state='revision_conflict'").fetchone()[0])
                            if 'xtuis_post_policy' in all_tables else 0)
        pending,waiting=_policy_queue_counts(db,all_tables,timestamp)
        if 'xtuis_events' in all_tables and 'xtuis_items' in all_tables:
            channel='xtuis'
            state_row=db.execute("""SELECT
                SUM(CASE WHEN state IN ('sending','unknown','failed') THEN 1 ELSE 0 END),
                SUM(CASE WHEN state='dispatched' THEN 1 ELSE 0 END),
                SUM(CASE WHEN state='rate_limited' THEN 1 ELSE 0 END),
                SUM(CASE WHEN state='provider_reported_success' AND kind='post' THEN 1 ELSE 0 END),
                MIN(CASE WHEN state='dispatched' THEN created_at END)
                FROM xtuis_events""").fetchone()
            errors,events,rate,provider_success=(int(value or 0) for value in state_row[:4])
            try:
                started=float(state_row[4]); oldest=max(0,int(timestamp-started)) if math.isfinite(started) and started>0 else None
            except (TypeError,ValueError,OverflowError):
                oldest=None
            interrupted=('xtuis_runtime' in all_tables and bool(db.execute("SELECT 1 FROM xtuis_runtime WHERE name='status_query_inflight'").fetchone()))
            quarantined=int(db.execute("SELECT COUNT(*) FROM deliveries WHERE status='xtuis_quarantined'").fetchone()[0])
            redacted=int(db.execute("SELECT COUNT(*) FROM deliveries WHERE status='text_redacted'").fetchone()[0])
            state=('unknown' if errors or interrupted or quarantined or revision_conflicts else 'paused' if rate else 'waiting' if events else
                   'queued' if pending else 'sent' if provider_success and 'xtuis_post_policy' in all_tables else 'idle')
        else:
            events=0;oldest=None
            quarantined=int(db.execute("SELECT COUNT(*) FROM deliveries WHERE status='xtuis_quarantined'").fetchone()[0])
            redacted=int(db.execute("SELECT COUNT(*) FROM deliveries WHERE status='text_redacted'").fetchone()[0])
            state='unknown' if quarantined or revision_conflicts else 'queued' if pending else 'idle'
        configuration = _installed_channel(database)
        if configuration == 'disabled':
            state = 'paused'
        elif configuration == 'unknown':
            state = 'unknown'
        image_reference = db.execute("SELECT COUNT(*) FROM deliveries WHERE status='image_reference' AND json_valid(last_result) AND json_extract(last_result,'$.channel')='xtuis'").fetchone()[0]
        image_unavailable = db.execute("SELECT COUNT(*) FROM deliveries WHERE status='image_unavailable' AND json_valid(last_result) AND json_extract(last_result,'$.channel')='xtuis'").fetchone()[0]
        return {"available": True,
                "checked_at": datetime.fromtimestamp(timestamp, TZ).isoformat(timespec="seconds"),
                "sources": sources, "deliveries": counts,
                "previous_channels": {"grok_unconfirmed_events":previous_grok_events,
                                      "pushplus_unresolved_events":int(previous_pushplus_unresolved)},
                "forwarding": {"channel":channel,"state": state, "configuration":configuration, "pending": pending,
                               "awaiting_confirmation": waiting, "unconfirmed_events": events,
                               "image_reference": image_reference, "image_unavailable": image_unavailable,
                               "quarantined":quarantined, "redacted_text":redacted,
                               "revision_conflicts":revision_conflicts,
                               "oldest_unconfirmed_seconds": oldest,
                               "confirmation_timeout_seconds": CONFIRMATION_TIMEOUT,
                               "overdue": oldest is not None and oldest >= CONFIRMATION_TIMEOUT}}
    except (OSError, sqlite3.Error, ValueError):
        return unavailable
    finally:
        if db is not None:
            db.close()


def _supported_image(header: bytes) -> bool:
    return (header.startswith(b"\x89PNG\r\n\x1a\n") or header.startswith(b"\xff\xd8\xff")
            or header.startswith((b"GIF87a", b"GIF89a"))
            or (header.startswith(b"RIFF") and header[8:12] == b"WEBP")
            or (len(header) >= 12 and header[4:8] == b"ftyp" and header[8:12] in (b"avif", b"avis")))


def handler_for(archive_root: Path, status_db: Path = STATUS_DB):
    archive_root = archive_root.expanduser().resolve()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # No archive paths, content, or five-second request noise in logs.

        def _headers(self, status: int, mime: str, size: int):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
            self.end_headers()

        def _json(self, status: int, body: dict, head=False):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self._headers(status, "application/json; charset=utf-8", len(data))
            if not head:
                self.wfile.write(data)

        def _get(self, head=False):
            try:
                hostname = urlsplit("http://" + self.headers.get("Host", "")).hostname
            except ValueError:
                hostname = None
            if hostname not in ("127.0.0.1", "localhost"):
                return self._json(403, {"error": "仅限本机访问。"}, head)
            target = urlsplit(self.path)
            if target.path == "/api/health":
                return self._json(200, read_health(status_db), head)
            if target.path == "/api/entries":
                try:
                    snapshot = read_snapshot(archive_root)
                except ImportError:
                    return self._json(503, {"error": "归档正在准备，稍后自动重试。"}, head)
                except Exception:
                    return self._json(500, {"error": "暂时无法读取桌面归档，稍后自动重试。"}, head)
                return self._json(200, snapshot, head)
            if target.path == "/media":
                parameters = parse_qs(target.query)
                values = parameters.get("path", [])
                if len(values) != 1:
                    return self._json(400, {"error": "无效配图。"}, head)
                candidate = image_path(archive_root, values[0])
                if not candidate:
                    return self._json(404, {"error": "配图不存在。"}, head)
                try:
                    with candidate.open("rb") as stream:
                        if not _supported_image(stream.read(32)):
                            return self._json(415, {"error": "不支持的配图格式。"}, head)
                        size = candidate.stat().st_size
                        if size > 50 * 1024 * 1024:
                            return self._json(413, {"error": "配图文件过大。"}, head)
                        mime = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
                        self._headers(200, mime, size)
                        if not head:
                            stream.seek(0)
                            while chunk := stream.read(256 * 1024):
                                self.wfile.write(chunk)
                except (OSError, ValueError):
                    return
                return
            if target.path in STATIC_FILES:
                name, mime = STATIC_FILES[target.path]
                try:
                    data = (STATIC / name).read_bytes()
                except OSError:
                    return self._json(404, {"error": "阅读窗口文件尚未就绪。"}, head)
                self._headers(200, mime, len(data))
                if not head:
                    self.wfile.write(data)
                return
            self._json(404, {"error": "页面不存在。"}, head)

        def do_GET(self):
            try:
                self._get()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_HEAD(self):
            try:
                self._get(head=True)
            except (BrokenPipeError, ConnectionResetError):
                pass

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--archive-root", type=Path, default=ARCHIVE)
    parser.add_argument("--status-db", type=Path, default=STATUS_DB,
                        help="Read-only delivery status database; archive content still comes from Markdown.")
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(args.archive_root, args.status_db))
    print(f"本机阅读窗口：http://127.0.0.1:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
