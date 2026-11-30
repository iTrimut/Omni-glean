#!/usr/bin/env python3
"""Collect explicitly configured authors and optionally forward local results.

This runner never chooses a default author. It isolates collection cursors and
health by source account and keeps the existing post identity and push ledger.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

import archive_md
import monitor
import targets
from platform_support import acquire_file_lock, prepare_private_output, configure_console, console_json

ROOT = Path(__file__).resolve().parent
HISTORY_RECHECK_SECONDS = 24 * 60 * 60
TARGETS_FILE = Path(os.environ.get("LOCAL_MONITOR_TARGETS_FILE", str(ROOT / "targets.json")))


def ensure_target_schema(db: sqlite3.Connection) -> None:
    db.executescript('''
        CREATE TABLE IF NOT EXISTS monitor_target_posts (
            source TEXT NOT NULL, target_id TEXT NOT NULL, post_id TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'saved',
            PRIMARY KEY(source,target_id,post_id));
        CREATE TABLE IF NOT EXISTS monitor_target_health (
            source TEXT NOT NULL, target_id TEXT NOT NULL,
            last_attempt TEXT, last_success TEXT, count INTEGER,
            state TEXT NOT NULL, error_kind TEXT,
            PRIMARY KEY(source,target_id));
        CREATE TABLE IF NOT EXISTS monitor_active_targets (
            source TEXT NOT NULL, target_id TEXT NOT NULL,
            PRIMARY KEY(source,target_id));
        CREATE TABLE IF NOT EXISTS monitor_scan_progress (
            source TEXT NOT NULL, target_id TEXT NOT NULL,
            cursor TEXT, state TEXT NOT NULL, reason TEXT,
            PRIMARY KEY(source,target_id));
        CREATE TABLE IF NOT EXISTS monitor_scan_heads (
            source TEXT NOT NULL, target_id TEXT NOT NULL, cursor TEXT, last_full_scan REAL,
            PRIMARY KEY(source,target_id));
        CREATE TABLE IF NOT EXISTS monitor_scan_segments (
            id INTEGER PRIMARY KEY, source TEXT NOT NULL, target_id TEXT NOT NULL,
            cursor TEXT NOT NULL, stop_cursor TEXT);
        CREATE INDEX IF NOT EXISTS monitor_scan_segment_queue
            ON monitor_scan_segments(source,target_id,id);
        CREATE TABLE IF NOT EXISTS monitor_scan_seen_cursors (
            source TEXT NOT NULL, target_id TEXT NOT NULL, cursor TEXT NOT NULL,
            PRIMARY KEY(source,target_id,cursor));
    ''')
    columns = {row[1] for row in db.execute("PRAGMA table_info(monitor_target_posts)")}
    if 'state' not in columns:
        db.execute("ALTER TABLE monitor_target_posts ADD COLUMN state TEXT NOT NULL DEFAULT 'saved'")
    # Import an older installation's unfinished traversal once. Its seen cursors
    # still belong to this first segment. A legacy 'complete' row has no head
    # boundary proof, so its next verified head starts a conservative rescan.
    db.execute('''INSERT INTO monitor_scan_segments(source,target_id,cursor)
        SELECT p.source,p.target_id,p.cursor FROM monitor_scan_progress p
        WHERE p.cursor IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM monitor_scan_heads h WHERE h.source=p.source AND h.target_id=p.target_id)
        AND NOT EXISTS (SELECT 1 FROM monitor_scan_segments q
            WHERE q.source=p.source AND q.target_id=p.target_id)''')
    db.commit()


def set_active_targets(db: sqlite3.Connection, configured: list[dict]) -> None:
    """Replace the active account set atomically before collection or push."""
    ensure_target_schema(db)
    with db:
        db.execute("DELETE FROM monitor_active_targets")
        db.executemany("INSERT INTO monitor_active_targets(source,target_id) VALUES (?,?)",
                       [(item['platform'], item['account_id']) for item in configured])


def _snapshot_path(source: str, target_id: str) -> Path:
    digest = hashlib.sha256((source + "\0" + target_id).encode("utf-8")).hexdigest()
    return monitor.STATE / ("target_" + digest + "_latest.json")


def _write_snapshot(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tempname = tempfile.mkstemp(prefix=".target-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            prepare_private_output(Path(tempname), fd=handle.fileno())
            json.dump(records, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tempname, path)
    finally:
        try:
            os.unlink(tempname)
        except FileNotFoundError:
            pass


def _health(db: sqlite3.Connection, source: str, target_id: str, *,
            attempted: str, success: bool, count: int, state: str, error_kind: str | None) -> None:
    success_time = monitor.now() if success else None
    db.execute('''INSERT INTO monitor_target_health
        (source,target_id,last_attempt,last_success,count,state,error_kind)
        VALUES (?,?,?,?,?,?,?) ON CONFLICT(source,target_id) DO UPDATE SET
        last_attempt=excluded.last_attempt,
        last_success=COALESCE(excluded.last_success,monitor_target_health.last_success),
        count=excluded.count,state=excluded.state,error_kind=excluded.error_kind''',
        (source, target_id, attempted, success_time, count, state, error_kind))


_REASONS = frozenset(("invalid_has_more", "invalid_cursor", "empty_nonterminal_page",
                      "missing_end_evidence", "repeated_cursor", "empty_page_with_cursor",
                      "missing_has_more", "missing_or_invalid_cursor"))


def _validate_page(page: object, source: str, target_id: str) -> dict:
    """Validate a collector page without exposing its contents in errors."""
    if not isinstance(page, dict) or not isinstance(page.get("records"), list):
        raise ValueError("collector returned an invalid page")
    records, continuity, complete = page["records"], page.get("continuity"), page.get("complete")
    if continuity not in ("complete", "more", "unverified") or type(complete) is not bool:
        raise ValueError("collector returned invalid continuity")
    if complete != (continuity == "complete"):
        raise ValueError("collector returned inconsistent completion")
    next_cursor = page.get("next_cursor")
    if continuity == "more" and (not isinstance(next_cursor, str) or
                                  not next_cursor.isascii() or not next_cursor.isdigit() or
                                  len(next_cursor) > 32 or int(next_cursor) <= 0):
        raise ValueError("collector returned an invalid continuation")
    if continuity == "complete" and next_cursor is not None:
        raise ValueError("collector returned a cursor after completion")
    for record in records:
        if (not isinstance(record, dict) or record.get("source") != source or
            str(record.get("target_id") or "") != target_id or not record.get("id")):
            raise ValueError("collector returned an inconsistent target")
    reason = page.get("reason")
    return {"records": records, "continuity": continuity, "complete": complete,
            "next_cursor": next_cursor,
            "reason": reason if isinstance(reason, str) and reason in _REASONS else "unverified_page"}


def _first_segment(db, key):
    return db.execute('''SELECT id,cursor,stop_cursor FROM monitor_scan_segments
        WHERE source=? AND target_id=? ORDER BY id LIMIT 1''', key).fetchone()


def _checkpoint(db, key, page, requested_cursor, conflicts):
    """Register a changed head or advance one segment after its records are saved."""
    segment = _first_segment(db, key)
    continuation = page.get("next_cursor")
    reason = "ownership_conflict" if conflicts else (
        page["reason"] if page["continuity"] == "unverified" else None)
    if reason is None and requested_cursor is None:
        previous = db.execute('''SELECT cursor,last_full_scan FROM monitor_scan_heads
            WHERE source=? AND target_id=?''', key).fetchone()
        previous_cursor, last_full_scan = previous or (None, None)
        # Revisit older edits periodically, while an unchanged head normally
        # needs no extra requests. A new segment ends only at a cursor boundary
        # established by the preceding head, never at a familiar or pinned ID.
        recheck = not segment and last_full_scan is not None and (
            time.time() - last_full_scan >= HISTORY_RECHECK_SECONDS)
        if continuation and (continuation != previous_cursor or recheck):
            if not segment or segment[1] != continuation:
                db.execute('''INSERT INTO monitor_scan_segments(source,target_id,cursor,stop_cursor)
                    VALUES (?,?,?,?)''', (*key, continuation, None if recheck else previous_cursor))
            if not segment:
                db.execute("DELETE FROM monitor_scan_seen_cursors WHERE source=? AND target_id=?", key)
        if page["complete"]:
            last_full_scan = time.time()
        db.execute('''INSERT INTO monitor_scan_heads(source,target_id,cursor,last_full_scan)
            VALUES (?,?,?,?) ON CONFLICT(source,target_id) DO UPDATE SET
            cursor=excluded.cursor,last_full_scan=excluded.last_full_scan''',
            (*key, continuation, last_full_scan))
    elif reason is None:
        if not segment or segment[1] != requested_cursor:
            raise RuntimeError("The saved pagination checkpoint changed.")
        if continuation == requested_cursor or (continuation and db.execute(
                "SELECT 1 FROM monitor_scan_seen_cursors WHERE source=? AND target_id=? AND cursor=?",
                (*key, continuation)).fetchone()):
            reason = "repeated_cursor"
        elif page["complete"] or continuation == segment[2]:
            db.execute("DELETE FROM monitor_scan_segments WHERE id=?", (segment[0],))
            db.execute("DELETE FROM monitor_scan_seen_cursors WHERE source=? AND target_id=?", key)
            if page["complete"] and segment[2] is None:
                db.execute("UPDATE monitor_scan_heads SET last_full_scan=? WHERE source=? AND target_id=?",
                           (time.time(), *key))
        else:
            db.execute("UPDATE monitor_scan_segments SET cursor=? WHERE id=?", (continuation, segment[0]))
            db.execute("INSERT INTO monitor_scan_seen_cursors(source,target_id,cursor) VALUES (?,?,?)",
                       (*key, requested_cursor))
    pending = _first_segment(db, key)
    state = "unverified" if reason else "partial" if pending else "complete"
    db.execute('''INSERT INTO monitor_scan_progress(source,target_id,cursor,state,reason)
        VALUES (?,?,?,?,?) ON CONFLICT(source,target_id) DO UPDATE SET
        cursor=excluded.cursor,state=excluded.state,reason=excluded.reason''',
        (*key, pending[1] if pending else None, state, reason))
    return state


def _persist_page(db: sqlite3.Connection, target: dict, page: dict, *,
                  requested_cursor: str | None) -> dict:
    """Save one page; only advance its checkpoint in the saved-row transaction."""
    source, target_id, records = target["platform"], target["account_id"], page["records"]
    # A duplicate post ID with conflicting page data is not safe to archive.
    # Identical duplicates are handled once; the checkpoint remains unchanged
    # if any item cannot be attributed to this target with confidence.
    unique: dict[str, dict] = {}
    duplicate_conflicts: set[str] = set()
    for record in records:
        post_id = str(record["id"])
        if (post_id in unique and
            archive_md.core_fingerprint(unique[post_id]) != archive_md.core_fingerprint(record)):
            duplicate_conflicts.add(post_id)
        else:
            unique.setdefault(post_id, record)
    accepted = []
    conflict_count = len(duplicate_conflicts)
    # Reserve all safe owners before touching archive bytes. A failed write
    # retains a retryable reservation and cannot overwrite another author.
    with db:
        for post_id, record in unique.items():
            if post_id in duplicate_conflicts:
                continue
            owners = db.execute('''SELECT target_id FROM monitor_target_posts
                WHERE source=? AND post_id=?''', (source, post_id)).fetchall()
            if any(row[0] != target_id for row in owners):
                conflict_count += 1
                continue
            if not owners and db.execute('SELECT 1 FROM posts WHERE source=? AND id=?',
                                         (source, post_id)).fetchone():
                conflict_count += 1
                continue
            db.execute('''INSERT OR IGNORE INTO monitor_target_posts(source,target_id,post_id,state)
                VALUES (?,?,?,'reserved')''', (source, target_id, post_id))
            accepted.append(record)
    archived = {"created": 0, "updated": 0, "errors": []}
    if accepted:
        archived = archive_md.sync_source_records(accepted, monitor.ARCHIVE)
        if archived.get("errors"):
            raise RuntimeError("archive did not save all records")
        if requested_cursor is None:
            _write_snapshot(_snapshot_path(source, target_id), accepted)
    with db:
        monitor.register_trusted_publications(db, source, accepted)
        db.executemany('''UPDATE monitor_target_posts SET state='saved'
            WHERE source=? AND target_id=? AND post_id=?''',
            [(source, target_id, str(record["id"])) for record in accepted])
        state = _checkpoint(db, (source, target_id), page, requested_cursor, conflict_count)
    return {"created": archived.get("created", 0), "updated": archived.get("updated", 0),
            "history_state": state,
            "saved_count": len(accepted), "conflicts": conflict_count,
            "identity_basis": sorted({record.get("identity_basis") for record in accepted
                                      if isinstance(record.get("identity_basis"), str) and
                                      record.get("identity_basis") in {
                                          "request_bound", "response_user_code", "response_sec_uid",
                                          "response_sec_uid_and_uid"}})}


def collect_targets(db: sqlite3.Connection, configured: list[dict]) -> list[dict]:
    """Refresh each target's head, then save at most two resumable history pages."""
    ensure_target_schema(db)
    results = []
    requested_sources: set[str] = set()
    for target in configured:
        source, target_id = target["platform"], target["account_id"]
        attempted = monitor.now()
        try:
            collector = importlib.import_module(monitor.COLLECTORS[source])
            # No two requests to the same platform start in the same second.
            if source in requested_sources:
                time.sleep(1)
            requested_sources.add(source)
            head = _validate_page(collector.fetch_page(target=target, cursor=None), source, target_id)
            if not head["records"]:
                # The endpoint's empty response alone does not verify a user.
                with db:
                    _health(db, source, target_id, attempted=attempted, success=False,
                            count=0, state="empty_unverified", error_kind=None)
                results.append({"platform": source, "account_id": target_id,
                                "ok": False, "state": "empty_unverified", "count": 0})
                continue
            archived = _persist_page(db, target, head, requested_cursor=None)
            total = archived["saved_count"]
            created, updated = archived.get("created", 0), archived.get("updated", 0)
            bases = set(archived["identity_basis"])
            if archived["conflicts"]:
                # The safe subset is already saved, but this head does not
                # establish a complete current snapshot for initialization.
                with db:
                    _health(db, source, target_id, attempted=attempted, success=False,
                            count=total, state="unverified", error_kind="ownership_conflict")
                results.append({"platform": source, "account_id": target_id, "ok": False,
                                "state": "unverified", "count": total, "new": created,
                                "updated": updated, "history_state": "unverified",
                                "history_reason": "ownership_conflict",
                                "ownership_conflicts": archived["conflicts"],
                                "identity_basis": sorted(bases)})
                continue
            history_error = None
            history_conflicts = 0
            # An anomalous head cannot establish a trustworthy continuation;
            # keep the older cursor unchanged and retry on the next run.
            if head["continuity"] != "unverified":
                for _ in range(2):
                    progress = db.execute('''SELECT cursor,state FROM monitor_scan_progress
                        WHERE source=? AND target_id=?''', (source, target_id)).fetchone()
                    cursor = progress[0] if progress else None
                    if not cursor:
                        break
                    try:
                        time.sleep(1)
                        page = _validate_page(collector.fetch_page(target=target, cursor=cursor),
                                              source, target_id)
                        saved = _persist_page(db, target, page, requested_cursor=cursor)
                        total += saved["saved_count"]
                        created += saved.get("created", 0)
                        updated += saved.get("updated", 0)
                        bases.update(saved["identity_basis"])
                        history_conflicts += saved["conflicts"]
                        if saved["history_state"] != "partial":
                            break
                    except Exception as exc:
                        # The previous committed checkpoint and all earlier
                        # pages stay intact. Never reveal exception text.
                        history_error = type(exc).__name__
                        with db:
                            db.execute('''UPDATE monitor_scan_progress SET state='unverified',reason='page_failed'
                                WHERE source=? AND target_id=?''', (source, target_id))
                        break
            progress = db.execute('''SELECT state,reason FROM monitor_scan_progress
                WHERE source=? AND target_id=?''', (source, target_id)).fetchone()
            target_state = {"complete": "ok", "partial": "partial",
                            "unverified": "unverified"}[progress[0]]
            with db:
                _health(db, source, target_id, attempted=attempted, success=True,
                        count=total, state=target_state, error_kind=history_error)
            result = {"platform": source, "account_id": target_id, "ok": True,
                      "state": target_state, "count": total, "new": created, "updated": updated,
                      "history_state": progress[0], "history_reason": progress[1],
                      "identity_basis": sorted(b for b in bases if b in {
                          "request_bound", "response_user_code", "response_sec_uid",
                          "response_sec_uid_and_uid"})}
            if history_error:
                result["history_error_kind"] = history_error
            if history_conflicts:
                result["ownership_conflicts"] = history_conflicts
            results.append(result)
        except Exception as exc:
            # Exceptions may contain URLs or credentials. Expose the class only.
            kind = type(exc).__name__
            with db:
                _health(db, source, target_id, attempted=attempted, success=False,
                        count=0, state="error", error_kind=kind)
            results.append({"platform": source, "account_id": target_id, "ok": False,
                            "state": "error", "error_kind": kind})
    # Preserve the existing dashboard's platform summary without hiding a
    # partial target failure behind the success of another target.
    for source in sorted({target["platform"] for target in configured}):
        group = [item for item in results if item["platform"] == source]
        ok = bool(group) and all(item["ok"] for item in group)
        stamp = monitor.now()
        count = sum(item.get("count", 0) for item in group)
        with db:
            db.execute('''INSERT INTO source_health(source,last_attempt,last_success,count,error)
                VALUES (?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET
                last_attempt=excluded.last_attempt,
                last_success=COALESCE(excluded.last_success,source_health.last_success),
                count=excluded.count,error=excluded.error''',
                (source, stamp, stamp if ok else None, count,
                 "one_or_more_targets_need_attention" if not ok else
                 "one_or_more_target_histories_unverified" if any(
                     item.get("history_state") == "unverified" for item in group) else None))
    return results


def _run_configured(db: sqlite3.Connection, args: argparse.Namespace) -> int:
    try:
        configured = targets.load_targets(args.targets, allow_empty=True)
    except ValueError:
        print(json.dumps({"ok": False, "error": "invalid_or_missing_target_configuration"}))
        return 2
    ensure_target_schema(db)
    set_active_targets(db, configured)
    local = monitor.sync_markdown(db)
    results = [] if args.scan_only else collect_targets(db, configured)
    if results:
        local = monitor.sync_markdown(db)
    if getattr(args, 'push_config_error', False):
        # A corrupt push selection must never stop local collection or enable
        # a transport by accident. Report it independently after collection.
        push = {'state': 'error', 'error_kind': 'InvalidChannelConfiguration'}
    elif args.xtuis and configured:
        try:
            # Local collection and archive synchronization happen before any
            # optional push configuration or network operation.
            import xtuis
            config = xtuis.credentials()
            xtuis._schema(db)
            needs_initialization = not db.execute(
                "SELECT 1 FROM xtuis_policy_state WHERE id=1").fetchone()
            if needs_initialization:
                xtuis.initialize_policy(db, allowed_posts=xtuis.local_visible(db, monitor.ARCHIVE))
            push = xtuis.run(db, config, archive_root=monitor.ARCHIVE)
        except Exception as exc:
            # Exception text may contain credentials or request URLs.
            push = {'state': 'error', 'error_kind': type(exc).__name__}
    else:
        push = {"state": "paused_no_targets" if args.xtuis else "disabled"}
    report = {"at": monitor.now(), "targets": results,
              "archive_files": local.get("files", 0), "push": push}
    with db:
        db.execute("INSERT OR REPLACE INTO runtime VALUES ('last_multi_run',?)",
                   (json.dumps(report, ensure_ascii=False),))
    print(console_json(report))
    return 1 if push.get('state') == 'error' or any(not result["ok"] or result.get("history_state") == "unverified"
                    for result in results) else 0


def main() -> int:
    configure_console()
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", type=Path, default=TARGETS_FILE)
    parser.add_argument("--scan-only", action="store_true", help="Read existing local archive; do not fetch.")
    parser.add_argument("--xtuis", action="store_true", help="Forward eligible local posts via configured Xtuis.")
    parser.add_argument("--installed-settings", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args()
    if args.scan_only and args.xtuis:
        parser.error("--scan-only cannot initialize or send push notifications")
    db = monitor.connect()
    try:
        with (monitor.STATE / "run.lock").open("a") as lock:
            try:
                acquire_file_lock(lock, blocking=False)
            except BlockingIOError:
                print(json.dumps({"ok": True, "skipped": "another_run_active"}))
                return 0
            # Read the channel only while holding the same lock used for send
            # and maintenance. A durable gate makes interrupted configuration
            # changes fail closed after a crash.
            args.push_config_error = False
            try:
                if args.installed_settings:
                    settings = args.installed_settings
                    if (settings.is_symlink() or settings.resolve() != (ROOT / 'collector-settings.json').resolve()):
                        raise ValueError('invalid installation settings')
                    config = json.loads(settings.read_text(encoding='utf-8'))
                    if not isinstance(config, dict) or config.get('channel') not in ('none', 'xtuis'):
                        raise ValueError('invalid installation channel')
                    args.xtuis = config['channel'] == 'xtuis'
                if (monitor.STATE / 'push-disabled').exists() or (monitor.STATE / 'push-disabled').is_symlink():
                    args.xtuis = False
            except (OSError, ValueError, RuntimeError):
                # Preserve local collection even if only the push selection is
                # unreadable. Never send while the channel cannot be verified.
                args.xtuis = False
                args.push_config_error = True
            if args.scan_only and args.xtuis:
                print(json.dumps({'ok': False, 'error': 'scan_only_cannot_send'}))
                return 2
            # The same target-list lock is held by add/remove commands. It
            # remains held through forwarding, independent of the state path.
            try:
                with targets.configuration_lock(args.targets):
                    return _run_configured(db, args)
            except (OSError, ValueError):
                print(json.dumps({"ok": False, "error": "target_or_runtime_unavailable"}))
                return 2
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
