"""Scrub local Grok delivery evidence and block verified current send failures.

This module sends nothing and never acknowledges/retries a delivery. Calling
inspect_evidence is intentionally mutating: it sanitizes evidence files and may
set runtime.grok_delivery_blocked, but does not modify queue/event statuses.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import Any
from platform_support import is_private_file, prepare_private_output


_CREDENTIAL_NAMES = {
    "token", "bottoken", "contexttoken", "accesstoken", "refreshtoken",
    "authorization", "proxyauthorization", "cookie", "cookies", "setcookie",
    "secret", "apikey", "apisecret", "password", "passwd", "credential",
    "credentials", "bearer", "auth", "sessiontoken", "sessionid",
    "privatekey", "secretkey", "aeskey", "encryptqueryparam", "uploadparam",
    "thumbuploadparam",
}
_RESULT_BRANCHES = ("tool_result", "wechat_send", "send_result", "result")


def _credential_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.lower())
    return (
        normalized in _CREDENTIAL_NAMES
        or normalized.endswith(("token", "password", "secret", "apikey"))
    )


def _redact(value: Any) -> tuple[Any, int]:
    if isinstance(value, dict):
        result = {}
        removed = 0
        for key, item in value.items():
            if _credential_key(key):
                removed += 1
                continue
            clean, count = _redact(item)
            result[key] = clean
            removed += count
        return result, removed
    if isinstance(value, list):
        result = []
        removed = 0
        for item in value:
            clean, count = _redact(item)
            result.append(clean)
            removed += count
        return result, removed
    # Tool responses/ACKs are sometimes serialized JSON inside a JSON field.
    # Preserve their original string representation unless a secret was removed.
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):
            return value, 0
        if isinstance(decoded, (dict, list)):
            clean, removed = _redact(decoded)
            if removed:
                return json.dumps(clean, ensure_ascii=False, separators=(",", ":")), removed
    return value, 0


def _snapshot(info: os.stat_result) -> tuple[int, int, int]:
    return info.st_ino, info.st_size, info.st_mtime_ns


def _atomic_private_write(path: Path, value: Any, original: os.stat_result) -> bool:
    """Preserve source mtime so sanitizing never makes stale evidence fresh."""
    fd, name = tempfile.mkstemp(prefix=".evidence-redact-", dir=path.parent)
    temporary = Path(name)
    try:
        prepare_private_output(temporary, fd=fd)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            fd = None
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Do not overwrite evidence which a sender replaced while we read it.
        current = path.lstat()
        if not stat.S_ISREG(current.st_mode) or _snapshot(current) != _snapshot(original):
            return False
        os.utime(temporary, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(temporary, path)
        return True
    finally:
        if fd is not None:
            os.close(fd)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _integer(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value):
        return int(value)
    return None


def _failure_in_result(value: Any) -> dict[str, Any] | None:
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):
            return None
        return _failure_in_result(decoded)
    if isinstance(value, list):
        for item in value:
            found = _failure_in_result(item)
            if found:
                return found
        return None
    if not isinstance(value, dict):
        return None
    ret = _integer(value.get("ret"))
    if ret is not None and ret != 0:
        return {"reason": "explicit_send_failure", "ret": ret}
    error = value.get("error")
    if isinstance(error, str) and re.search(r"\bret\s*=\s*-2\b", error, re.I) and re.search(r"\bprepare\s+failed\b", error, re.I):
        return {"reason": "prepare_failed", "ret": -2}
    # Nested tool wrappers are allowed; public message/payload text and ACK
    # branches are not evidence of a send result.
    for key in (*_RESULT_BRANCHES, "data", "response", "error"):
        if key in value:
            found = _failure_in_result(value[key])
            if found:
                return found
    return None


def _explicit_failure(evidence: dict[str, Any]) -> dict[str, Any] | None:
    # Some tools store their direct response at the evidence root.
    ret = _integer(evidence.get("ret"))
    if ret is not None and ret != 0:
        return {"reason": "explicit_send_failure", "ret": ret}
    for branch in _RESULT_BRANCHES:
        if branch in evidence:
            found = _failure_in_result(evidence[branch])
            if found:
                return found
    return None


def _pending_associations(db: sqlite3.Connection) -> dict[tuple[str, str], float]:
    rows = db.execute("""SELECT d.client_id, wi.event_id, we.last_attempt
        FROM deliveries d
        JOIN grok_webhook_items wi ON wi.client_id=d.client_id
        JOIN grok_webhook_events we ON we.event_id=wi.event_id
        WHERE d.status='pending'""").fetchall()
    associations = {}
    for client_id, event_id, attempted in rows:
        if not isinstance(client_id, str) or not isinstance(event_id, str) or isinstance(attempted, bool):
            continue
        try:
            attempted = float(attempted)
        except (ValueError, TypeError):
            continue
        if math.isfinite(attempted) and attempted > 0:
            associations[client_id, event_id] = attempted
    return associations


def inspect_evidence(db: sqlite3.Connection, evidence_dir: Path | str) -> dict[str, Any]:
    """Sanitize every JSON file, then block only fresh, matched send failures.

    Existing blocks are never cleared here. A SAVEPOINT keeps an outer caller
    transaction intact; if one exists the caller is responsible for committing.
    Successful/unknown evidence never changes accepted/pending or creates an ACK.
    """
    report: dict[str, Any] = {
        "files_inspected": 0, "files_sanitized": 0, "credential_fields_removed": 0,
        "files_deferred": [], "errors": [], "blockers": [], "block_written": False,
    }
    directory = Path(evidence_dir).expanduser()
    if not directory.exists():
        return report
    if not directory.is_dir() or directory.is_symlink():
        report["errors"].append({"reason": "evidence_directory_invalid"})
        return report
    candidates = []
    try:
        paths = sorted(directory.glob("*.json"))
    except OSError:
        report["errors"].append({"reason": "evidence_directory_unreadable"})
        return report
    for path in paths:
        try:
            original = path.lstat()
            if not stat.S_ISREG(original.st_mode):
                report["errors"].append({"file": path.name, "reason": "evidence_not_regular_file"})
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if _snapshot(path.lstat()) != _snapshot(original):
                report["files_deferred"].append(path.name)
                continue
            clean, removed = _redact(data)
            report["files_inspected"] += 1
            if removed or not is_private_file(path):
                if not _atomic_private_write(path, clean, original):
                    report["files_deferred"].append(path.name)
                    continue
                report["files_sanitized"] += 1
                report["credential_fields_removed"] += removed
            if isinstance(clean, dict):
                failure = _explicit_failure(clean)
                if failure:
                    candidates.append((path, original.st_mtime, clean, failure))
        except (OSError, ValueError, RecursionError):
            # Report neither raw data nor exception strings: both may contain secrets.
            report["errors"].append({"file": path.name, "reason": "evidence_unreadable_or_invalid"})
    if not candidates:
        return report
    savepoint = "local_evidence_health_block"
    try:
        db.execute(f"SAVEPOINT {savepoint}")
        associations = _pending_associations(db)
        for path, mtime, evidence, failure in candidates:
            client_id, event_id = evidence.get("client_id"), evidence.get("event_id")
            if not isinstance(client_id, str) or not isinstance(event_id, str):
                continue
            attempted = associations.get((client_id, event_id))
            if attempted is None or mtime < attempted:
                continue
            report["blockers"].append({
                **failure, "client_id": client_id, "event_id": event_id,
                "evidence_file": path.name, "evidence_mtime": mtime,
                "event_last_attempt": attempted,
            })
        if report["blockers"]:
            reason = json.dumps({
                "reason": "verified_grok_delivery_failure",
                "evidence": report["blockers"],
            }, ensure_ascii=False, separators=(",", ":"))
            db.execute("INSERT OR REPLACE INTO runtime (key,value) VALUES ('grok_delivery_blocked',?)", (reason,))
            report["block_written"] = True
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
    except sqlite3.Error:
        try:
            db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.execute(f"RELEASE SAVEPOINT {savepoint}")
        except sqlite3.Error:
            pass
        report["block_written"] = False
        report["errors"].append({"reason": "evidence_database_check_failed"})
    return report
