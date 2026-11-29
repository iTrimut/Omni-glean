#!/usr/bin/env python3
"""Fetch a configured Tonghuashun author using a local cookie file."""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
ENDPOINT = "https://t.10jqka.com.cn/user_center/open/api/content/v2/get_by_uid"
TZ = ZoneInfo("Asia/Shanghai")


class FetchError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def cookie_file_path() -> Path:
    """Use only an explicit path or this installation's private state."""
    explicit = os.environ.get("LOCAL_MONITOR_THS_COOKIE_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    state = Path(os.environ.get("LOCAL_CONTENT_MONITOR_STATE_DIR", str(ROOT / "state"))).expanduser()
    local = state / "ths_cookie.txt"
    return local


def _node_executable() -> str:
    explicit = os.environ.get("LOCAL_MONITOR_NODE_PATH", "").strip()
    if explicit:
        expanded = str(Path(explicit).expanduser())
        found = shutil.which(expanded)
        if found:
            return found
        raise FetchError("LOCAL_MONITOR_NODE_PATH does not name an available Node.js executable.")
    found = shutil.which("node") or shutil.which("node.exe")
    if found:
        return found
    for candidate in (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise FetchError("Node.js is unavailable; set LOCAL_MONITOR_NODE_PATH or add node to PATH.")


def _renew_anonymous_cookie(target=None) -> None:
    target = _target(target)
    user_code = target["account_id"]
    script = ROOT / "refresh_ths_cookie.cjs"
    try:
        subprocess.run([_node_executable(), str(script)], check=True,
                       input=json.dumps({"user_code": user_code}), text=True,
                       timeout=50, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        raise FetchError("Tonghuashun anonymous browser renewal failed; manual verification may be required.") from None


def plain(value: str) -> str:
    value = re.sub(r"(?i)<(?:br|/p|/div)\s*/?>", "\n", value or "")
    return html.unescape(re.sub(r"<[^>]+>", "", value)).strip()


def _target(target):
    """Validate target configuration before touching credentials or network."""
    if not isinstance(target, dict) or target.get("platform") != "tonghuashun":
        raise ValueError("An explicit Tonghuashun target is required.")
    account = target.get("account_id")
    if not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", account):
        raise ValueError("Invalid Tonghuashun user_code.")
    name = target.get("name") or ""
    if not isinstance(name, str) or len(name) > 128 or any(ord(c) < 32 for c in name):
        raise ValueError("Invalid target display name.")
    return {"platform": "tonghuashun", "account_id": account, "name": name}


def normalize_feed(feed: dict, target=None) -> list[dict]:
    target = _target(target)
    if not isinstance(feed, dict) or feed.get("status_code") != 0:
        code = feed.get("status_code") if isinstance(feed, dict) else None
        raise FetchError(f"Tonghuashun rejected the request (status_code={code}).")
    data = feed.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("contents"), list):
        raise FetchError("Tonghuashun returned an unexpected feed structure.")
    # The observed get_by_uid response does not reliably echo user_code.
    # If an explicit identity is present, reject conflicts; otherwise record
    # that identity is bound only to the API request, not independently proved.
    shared_code = data.get("user_code")
    if shared_code is not None and str(shared_code) != target["account_id"]:
        raise FetchError("Tonghuashun returned a mismatched author identity.")
    records = []
    for entry in data["contents"]:
        if not isinstance(entry, dict):
            raise FetchError("Tonghuashun returned a malformed post.")
        info = entry.get("info") or {}
        if not isinstance(info, dict):
            raise FetchError("Tonghuashun returned malformed post metadata.")
        author = entry.get("author")
        author_code = author.get("user_code") if isinstance(author, dict) else None
        evidence = [v for v in (shared_code, info.get("user_code"), author_code) if v is not None]
        if any(str(v) != target["account_id"] for v in evidence):
            raise FetchError("Tonghuashun returned a mismatched author identity.")
        if not info.get("id"):
            raise FetchError("Tonghuashun feed contains a post without ID.")
        published_at = ""
        try:
            value = info.get("ctime")
            if not isinstance(value, bool) and value is not None and int(value) > 0:
                published_at = datetime.fromtimestamp(int(value) / 1000, TZ).isoformat()
        except (TypeError, ValueError, OSError, OverflowError):
            pass
        title = plain(info.get("title") or "")
        body = plain((entry.get("abstract") or {}).get("content") or "")
        if title and title not in body:
            body = f"{title}\n{body}".strip()
        url = info.get("jump_url") or info.get("pc_jump_url") or ""
        if not body and not url:
            raise FetchError("Tonghuashun returned a post without readable content.")
        record = {
            "source": "tonghuashun", "author": target["name"] or target["account_id"], "id": str(info["id"]),
            "title": title, "text": body, "url": url,
            "published_at": published_at,
            "images": (entry.get("image") or {}).get("urls") or [],
            "content_type": info.get("type"),
            "text_kind": "feed_content", "fetched_at": datetime.now(TZ).isoformat(),
        }
        record.update(target_id=target["account_id"], author_id=target["account_id"],
                      identity_basis="response_user_code" if evidence else "request_bound")
        records.append(record)
    return sorted(records, key=lambda item: (item["published_at"], item["id"]))


def _fetch_page(end_time=None, *, renewed=False, target=None) -> dict:
    target = _target(target)
    user_code = target["account_id"]
    auto_refresh = os.environ.get("LOCAL_MONITOR_THS_BROWSER_REFRESH") == "1"
    cookie_file = cookie_file_path()
    try:
        cookie = cookie_file.read_text(encoding="utf-8").strip()
    except OSError:
        if auto_refresh and not renewed:
            _renew_anonymous_cookie(target=target)
            return _fetch_page(end_time, renewed=True, target=target)
        raise FetchError("The existing local Tonghuashun cookie file is unavailable.") from None
    if not cookie or "\r" in cookie or "\n" in cookie:
        if auto_refresh and not renewed:
            _renew_anonymous_cookie(target=target)
            return _fetch_page(end_time, renewed=True, target=target)
        raise FetchError("The existing local Tonghuashun cookie is empty or malformed.")
    params = {"user_code": user_code}
    if end_time is not None:
        params["end_time"] = end_time
    request = urllib.request.Request(ENDPOINT,
        data=json.dumps(params).encode(),
        headers={
            "Cookie": cookie, "Content-Type": "application/json", "Accept": "application/json",
            "Origin": "https://t.10jqka.com.cn",
            "Referer": f"https://t.10jqka.com.cn/lgt/user_page/?user_code={user_code}",
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
        }, method="POST")
    try:
        opener = urllib.request.build_opener(NoRedirect())
        with opener.open(request, timeout=20) as response:
            raw = response.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            raise FetchError("Tonghuashun feed is larger than the configured limit.")
        feed = json.loads(raw)
    except urllib.error.HTTPError as exc:
        # HTTPError is also a response object. Close its body before retrying
        # or reporting failure so repeated authentication errors release sockets.
        try:
            exc.close()
        except OSError:
            pass
        if auto_refresh and not renewed and exc.code in (401,403):
            _renew_anonymous_cookie(target=target)
            return _fetch_page(end_time,renewed=True,target=target)
        raise FetchError(f"Tonghuashun HTTP {exc.code}; local browser/session may need refreshing.") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        raise FetchError("Tonghuashun request failed or returned invalid JSON.") from None
    # Validate business result and structure even if the caller only needs cursor.
    normalize_feed(feed, target=target)
    return feed


def fetch_posts(limit: int = 20, target=None) -> list[dict]:
    target = _target(target)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("Tonghuashun limit must be a positive integer.")
    feed = _fetch_page(target=target)
    return normalize_feed(feed, target=target)[-limit:]


def fetch_page(*, target, cursor=None) -> dict:
    """Return one validated page and an honest continuation state.

    A caller can persist ``records`` even when ``continuity`` is unverified.
    An already-known or pinned post is never treated as an end boundary.
    """
    target = _target(target)
    if cursor is not None and (not isinstance(cursor, str) or not re.fullmatch(r"[0-9]{1,32}", cursor)):
        raise ValueError("Invalid Tonghuashun cursor.")
    if cursor is not None:
        cursor = str(int(cursor))
    feed = _fetch_page(cursor, target=target)
    records = normalize_feed(feed, target=target)
    data = feed["data"]
    more = data.get("has_more")
    if more is not None and (type(more) not in (bool, int) or more not in (0, 1)):
        return {"records": records, "next_cursor": None, "complete": False,
                "continuity": "unverified", "reason": "invalid_has_more"}
    raw = data.get("end_time")
    if raw is None or raw == "" or raw == 0 or raw == "0":
        next_cursor = None
    elif ((type(raw) is int and raw > 0 and len(str(raw)) <= 32) or
          (isinstance(raw, str) and re.fullmatch(r"[0-9]{1,32}", raw) and int(raw) > 0)):
        next_cursor = str(int(raw))
    else:
        return {"records": records, "next_cursor": None, "complete": False,
                "continuity": "unverified", "reason": "invalid_cursor"}
    if more == 0 and more is not None:
        return {"records": records, "next_cursor": None, "complete": True,
                "continuity": "complete", "reason": None}
    if not records and more == 1:
        return {"records": records, "next_cursor": next_cursor, "complete": False,
                "continuity": "unverified", "reason": "empty_nonterminal_page"}
    if next_cursor is None:
        return {"records": records, "next_cursor": None, "complete": False,
                "continuity": "unverified", "reason": "missing_end_evidence"}
    if cursor is not None and next_cursor == cursor:
        return {"records": records, "next_cursor": next_cursor, "complete": False,
                "continuity": "unverified", "reason": "repeated_cursor"}
    if not records:
        return {"records": records, "next_cursor": next_cursor, "complete": False,
                "continuity": "unverified", "reason": "empty_page_with_cursor"}
    return {"records": records, "next_cursor": next_cursor, "complete": False,
            "continuity": "more", "reason": None}


def fetch_since(known_ids: set[str], max_pages: int = 10, target=None) -> list[dict]:
    target = _target(target)
    if not isinstance(known_ids, set) or any(not isinstance(pid, str) for pid in known_ids):
        raise ValueError("Tonghuashun known_ids must be a set of post ID strings.")
    if not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= 100:
        raise ValueError("Tonghuashun max_pages must be between 1 and 100.")
    # Legacy all-or-error wrapper. The multi-target runner should use fetch_page
    # and persist each page before requesting the next one.
    collected, seen = {}, set()
    cursor = None
    for page in range(max_pages):
        result = fetch_page(target=target, cursor=cursor)
        collected.update({post["id"]: post for post in result["records"]})
        if result["complete"]:
            return sorted(collected.values(), key=lambda post: (post["published_at"],post["id"]))
        if result["continuity"] != "more" or result["next_cursor"] in seen:
            raise FetchError("Tonghuashun history continuity is unverified.")
        cursor = result["next_cursor"]
        seen.add(cursor)
        time.sleep(1)
    else:
        raise FetchError(f"Tonghuashun catch-up exceeded {max_pages} pages; a collection gap needs review.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-id", required=True, help="Explicit Tonghuashun user_code.")
    parser.add_argument("--name", default="", help="Optional display name; not used as identity.")
    parser.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    target = {"platform": "tonghuashun", "account_id": args.account_id, "name": args.name}
    print(json.dumps(fetch_posts(args.limit, target=target), ensure_ascii=False, indent=2))
