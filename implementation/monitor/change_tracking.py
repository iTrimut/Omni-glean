"""Track semantic Markdown content revisions and queue each revision once.

Only the caller's message-parts callback formats notifications. This module
sends nothing, never acknowledges work, and keeps the four-column posts table.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


_TZ = ZoneInfo("Asia/Shanghai")
_CORE_FIELDS = ("title", "text", "url", "published_at", "images", "manual_image_refs", "cover_url", "image_file_hashes")


def _now() -> str:
    return datetime.now(_TZ).isoformat(timespec="microseconds")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _text(value: Any) -> str:
    return str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _title(record: dict) -> str:
    title = _text(record.get("title"))
    if title:
        return title
    return next((line.strip()[:60] for line in _text(record.get("text")).splitlines() if line.strip()), "未命名内容")


def _image_identity(value: Any) -> str:
    if not value:
        return ""
    if not isinstance(value, str):
        raise ValueError("Image references must be strings.")
    value = value.strip()
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value.split("?", 1)[0].split("#", 1)[0]
    # Scheme upgrades and signed query/fragment changes do not change an image.
    if parsed.netloc:
        return "//" + parsed.netloc.lower() + parsed.path
    return str(PurePosixPath(parsed.path)) if parsed.path else ""


def _image_list(record: dict, key: str) -> list[str]:
    values = record.get(key) or []
    if not isinstance(values, (list, tuple)):
        raise ValueError(f"{key} must be a list of image references.")
    return list(dict.fromkeys(_image_identity(value) for value in values if value))


def _cover_identity(value: Any) -> str:
    identity = _image_identity(value)
    if not isinstance(value, str):
        return identity
    try:
        parsed = urlsplit(value)
        # Observed p3/p9 hosts serve the same Douyin cover asset. This limited
        # equivalence is for covers only; ordinary image hosts remain distinct.
        if re.fullmatch(r"p\d+-pc-sign\.douyinpic\.com", parsed.hostname or "") and parsed.port in (None, 80, 443):
            return "douyin-pc-cover:" + parsed.path
    except ValueError:
        pass
    return identity


def _record_image_identity(value: str, record: dict) -> str:
    identity = _image_identity(value)
    cover = record.get("cover_url")
    if cover and _cover_identity(value).startswith("douyin-pc-cover:") and _cover_identity(value) == _cover_identity(cover):
        return _cover_identity(value)
    return identity


def image_identity(reference: str, record: dict | None = None) -> str:
    """Public identity helper shared by change detection and notification filters."""
    if isinstance(reference,str) and reference.startswith("douyin-pc-cover:"):
        return reference
    return _record_image_identity(reference, record) if record is not None else _image_identity(reference)


def _published(value: Any) -> str:
    text = _text(value)
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_TZ)
    return parsed.astimezone(timezone.utc).isoformat()


def _image_hash_pairs(record: dict) -> dict[str, str]:
    values = record.get("image_file_hashes") or []
    if not isinstance(values, (list, tuple)):
        raise ValueError("image_file_hashes must be a list of image reference/hash pairs.")
    pairs = {}
    for value in values:
        if not isinstance(value, str) or "|" not in value:
            continue
        reference, digest = value.rsplit("|", 1)
        # Missing/broken files have an empty hash. They provide no new evidence
        # of changed image bytes and must not erase the last known real hash.
        if reference and re.fullmatch(r"[a-fA-F0-9]{64}", digest):
            pairs[_record_image_identity(reference, record)] = digest.lower()
    return pairs


def core_values(record: dict) -> dict:
    """Canonical notification identity; preserve original data separately."""
    return {
        "title": _title(record), "text": _text(record.get("text")),
        "url": _text(record.get("url")),
        "published_at": _published(record.get("published_at")),
        "images": _image_list(record, "images"),
        "manual_image_refs": _image_list(record, "manual_image_refs"),
        "cover_url": _cover_identity(record.get("cover_url")),
        "image_file_hashes": [reference + "|" + digest for reference, digest in sorted(_image_hash_pairs(record).items())],
    }


def content_hash(record: dict) -> str:
    return hashlib.sha256(_dump(core_values(record)).encode("utf-8")).hexdigest()


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _unique_indexes(db: sqlite3.Connection) -> list[tuple[str, tuple[str, ...], str]]:
    indexes = []
    for row in db.execute("PRAGMA index_list(deliveries)").fetchall():
        if row[2]:
            columns = tuple(item[2] for item in db.execute(f"PRAGMA index_info({_quote(row[1])})").fetchall())
            indexes.append((row[1], columns, row[3]))
    return indexes


def _migrate_deliveries(db: sqlite3.Connection) -> bool:
    row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='deliveries'").fetchone()
    if row is None:
        db.execute("""CREATE TABLE deliveries (
            client_id TEXT PRIMARY KEY, source TEXT NOT NULL, post_id TEXT NOT NULL,
            part INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            last_attempt TEXT, accepted_at TEXT, last_result TEXT,
            next_attempt REAL NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 1,
            UNIQUE(source,post_id,revision,part))""")
        return True
    columns = [item[1] for item in db.execute("PRAGMA table_info(deliveries)").fetchall()]
    indexes = _unique_indexes(db)
    old_constraints = [item for item in indexes if item[1] == ("source", "post_id", "part") and item[2] != "c"]
    changed = False
    if old_constraints:
        original_sql = row[0]
        # Preserve the original column definitions/checks/defaults and all data.
        def token(name: str) -> str:
            return rf'(?:{name}|"{name}"|`{name}`|\[{name}\])'
        old_unique = re.compile(
            rf'\bUNIQUE\s*\(\s*{token("source")}\s*,\s*{token("post_id")}\s*,\s*{token("part")}\s*\)', re.I
        )
        table_sql, replacements = old_unique.subn("UNIQUE(source,post_id,revision,part)", original_sql)
        if not replacements:
            raise RuntimeError("Cannot safely migrate the legacy deliveries unique constraint.")
        prefix = re.compile(r'^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:deliveries|"deliveries"|`deliveries`|\[deliveries\])\s*', re.I)
        table_sql, renamed = prefix.subn("CREATE TABLE deliveries__revision_migration ", table_sql, count=1)
        if not renamed:
            raise RuntimeError("Cannot safely identify the deliveries table definition.")
        if "revision" not in columns:
            start = table_sql.index("(") + 1
            table_sql = table_sql[:start] + "revision INTEGER NOT NULL DEFAULT 1," + table_sql[start:]
        old_explicit_indexes = {name for name, fields, origin in indexes if fields == ("source", "post_id", "part") and origin == "c"}
        ancillary = [item[1] for item in db.execute("""SELECT name,sql FROM sqlite_master
            WHERE tbl_name='deliveries' AND type IN ('index','trigger') AND sql IS NOT NULL""").fetchall()
            if item[0] not in old_explicit_indexes]
        db.execute(table_sql)
        names = ",".join(_quote(name) for name in columns)
        db.execute(f"INSERT INTO deliveries__revision_migration ({names}) SELECT {names} FROM deliveries")
        db.execute("DROP TABLE deliveries")
        db.execute("ALTER TABLE deliveries__revision_migration RENAME TO deliveries")
        for statement in ancillary:
            db.execute(statement)
        changed = True
    else:
        if "revision" not in columns:
            db.execute("ALTER TABLE deliveries ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
            changed = True
        for name, fields, origin in indexes:
            if fields == ("source", "post_id", "part") and origin == "c":
                db.execute(f"DROP INDEX {_quote(name)}")
                changed = True
    if not any(fields == ("source", "post_id", "revision", "part") for _, fields, _ in _unique_indexes(db)):
        db.execute("CREATE UNIQUE INDEX deliveries_revision_parts ON deliveries(source,post_id,revision,part)")
        changed = True
    return changed


def ensure_schema(db: sqlite3.Connection) -> dict:
    """Migrate the queue and seed existing posts as revision 1 without sending."""
    savepoint = "local_change_tracking_schema"
    db.execute(f"SAVEPOINT {savepoint}")
    try:
        db.execute("""CREATE TABLE IF NOT EXISTS posts (
            source TEXT NOT NULL,id TEXT NOT NULL,data TEXT NOT NULL,
            discovered_at TEXT NOT NULL,PRIMARY KEY(source,id))""")
        migrated = _migrate_deliveries(db)
        db.execute("""CREATE TABLE IF NOT EXISTS post_revisions (
            source TEXT NOT NULL,id TEXT NOT NULL,revision INTEGER NOT NULL,
            content_hash TEXT NOT NULL,data TEXT NOT NULL,observed_at TEXT NOT NULL,
            change_fields TEXT NOT NULL,PRIMARY KEY(source,id,revision))""")
        db.execute("""CREATE TABLE IF NOT EXISTS post_image_hash_baselines (
            source TEXT NOT NULL,id TEXT NOT NULL,image_ref TEXT NOT NULL,
            sha256 TEXT NOT NULL,observed_at TEXT NOT NULL,
            PRIMARY KEY(source,id,image_ref))""")
        initialized = 0
        for source, identifier, raw, observed_at in db.execute("""SELECT p.source,p.id,p.data,p.discovered_at FROM posts p
            WHERE NOT EXISTS (SELECT 1 FROM post_revisions r WHERE r.source=p.source AND r.id=p.id)""").fetchall():
            record = json.loads(raw)
            if not isinstance(record, dict):
                raise ValueError("Existing post data must be a JSON object.")
            db.execute("INSERT INTO post_revisions VALUES (?,?,?,?,?,?,?)",
                (source, identifier, 1, content_hash(record), raw, observed_at, "[]"))
            initialized += 1
        for source, identifier, raw, observed_at in db.execute("SELECT source,id,data,discovered_at FROM posts").fetchall():
            record = json.loads(raw)
            for reference, digest in _image_hash_pairs(record).items():
                db.execute("INSERT OR IGNORE INTO post_image_hash_baselines VALUES (?,?,?,?,?)",
                    (source, identifier, reference, digest, observed_at))
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
        return {"deliveries_migrated": migrated, "existing_posts_initialized": initialized}
    except Exception:
        db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise


def _display_values(record: dict, fields: list[str]) -> dict:
    return {field: _title(record) if field == "title" else record.get(field, [] if field in ("images", "manual_image_refs", "image_file_hashes") else "") for field in fields}


def _parts(make_parts: Callable, record: dict) -> list[tuple[str, str]]:
    parts = list(make_parts(record))
    for part in parts:
        if not isinstance(part, (list, tuple)) or len(part) != 2 or not all(isinstance(item, str) for item in part):
            raise ValueError("Message callback must return (kind, payload) string pairs.")
    return parts


def _client_id(source: str, identifier: str, revision: int, index: int) -> str:
    material = f"{source}:{identifier}:{index}" if revision == 1 else f"{source}:{identifier}:r{revision}:{index}"
    return "local-monitor-" + hashlib.sha256(material.encode()).hexdigest()[:40]


def sync_entries(db: sqlite3.Connection, entries: Iterable[dict], make_parts: Callable[[dict], Iterable[tuple[str, str]]]) -> dict:
    """Queue new/core-edited Markdown entries once, keeping all prior receipts.

    Noncore refreshes update stored metadata and only pending image URLs belonging
    to the current revision. The caller owns an existing outer transaction.
    """
    schema = ensure_schema(db)
    report = {"new": 0, "updated": 0, "unchanged": 0, "messages_queued": 0,
              "image_urls_refreshed": 0, "revisions": [], "schema": schema}
    records = {}
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("source") or not entry.get("id"):
            raise ValueError("Markdown entries must include a source and post ID.")
        record = dict(entry)
        record.pop("_revision", None)
        record.pop("_change", None)
        source, identifier = str(record["source"]), str(record["id"])
        record.update(source=source, id=identifier)
        key = source, identifier
        if key in records and content_hash(records[key]) != content_hash(record):
            raise ValueError("Multiple Markdown files disagree about one post's core content.")
        records[key] = record
    savepoint = "local_change_tracking_sync"
    db.execute(f"SAVEPOINT {savepoint}")
    try:
        for (source, identifier), record in records.items():
            raw = _dump(record)
            digest = content_hash(record)
            latest = db.execute("""SELECT revision,content_hash,data FROM post_revisions
                WHERE source=? AND id=? ORDER BY revision DESC LIMIT 1""", (source, identifier)).fetchone()
            old = json.loads(latest[2]) if latest else {}
            revision = int(latest[0]) if latest else 0
            known_hashes = dict(db.execute("SELECT image_ref,sha256 FROM post_image_hash_baselines WHERE source=? AND id=?",
                (source, identifier)).fetchall())
            actual_hashes = _image_hash_pairs(record)
            old_core, new_core = core_values(old), core_values(record)
            changed = list(_CORE_FIELDS) if latest is None else [field for field in _CORE_FIELDS
                if field != "image_file_hashes" and old_core[field] != new_core[field]]
            if latest is not None and any(reference in known_hashes and known_hashes[reference] != digest
                for reference, digest in actual_hashes.items()):
                changed.append("image_file_hashes")
            if latest is None or changed:
                revision += 1
                old_display = {**old, "image_file_hashes": [reference + "|" + digest for reference, digest in sorted(known_hashes.items())]}
                change = {"fields": changed, "before": _display_values(old_display, changed) if latest else {},
                          "after": _display_values(record, changed)}
                enriched = {**record, "_revision": revision, "_change": change}
                parts = _parts(make_parts, enriched)
                observed = _now()
                db.execute("""INSERT INTO posts VALUES (?,?,?,?) ON CONFLICT(source,id)
                    DO UPDATE SET data=excluded.data""", (source, identifier, raw, observed))
                db.execute("INSERT INTO post_revisions VALUES (?,?,?,?,?,?,?)",
                    (source, identifier, revision, digest, raw, observed, _dump(changed)))
                for index, (kind, payload) in enumerate(parts):
                    db.execute("""INSERT INTO deliveries
                        (client_id,source,post_id,revision,part,kind,payload) VALUES (?,?,?,?,?,?,?)""",
                        (_client_id(source, identifier, revision, index), source, identifier, revision, index, kind, payload))
                report["new" if latest is None else "updated"] += 1
                report["messages_queued"] += len(parts)
                report["revisions"].append({"source": source, "id": identifier, "revision": revision, "change_fields": changed})
            else:
                db.execute("UPDATE posts SET data=? WHERE source=? AND id=?", (raw, source, identifier))
                db.execute("UPDATE post_revisions SET data=?,content_hash=? WHERE source=? AND id=? AND revision=?",
                    (raw, digest, source, identifier, revision))
                pending = db.execute("""SELECT client_id,payload FROM deliveries WHERE source=? AND post_id=?
                    AND revision=? AND status='pending' AND kind='image'""", (source, identifier, revision)).fetchall()
                if pending:
                    enriched = {**record, "_revision": revision, "_change": {"fields": [], "before": {}, "after": {}}}
                    image_payloads = list(record.get("images") or [])
                    if record.get("cover_url"):
                        image_payloads.append(record["cover_url"])
                    image_payloads.extend(payload for kind, payload in _parts(make_parts, enriched) if kind == "image")
                    refreshed = {_record_image_identity(payload, record): payload for payload in image_payloads}
                    for client_id, payload in pending:
                        replacement = refreshed.get(_record_image_identity(payload, record))
                        if replacement is not None and replacement != payload:
                            db.execute("UPDATE deliveries SET payload=? WHERE client_id=? AND revision=? AND status='pending' AND kind='image'",
                                (replacement, client_id, revision))
                            report["image_urls_refreshed"] += 1
                report["unchanged"] += 1
            for reference, image_digest in actual_hashes.items():
                db.execute("""INSERT INTO post_image_hash_baselines VALUES (?,?,?,?,?)
                    ON CONFLICT(source,id,image_ref) DO UPDATE SET sha256=excluded.sha256,observed_at=excluded.observed_at""",
                    (source, identifier, reference, image_digest, _now()))
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
        return report
    except Exception:
        db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise
