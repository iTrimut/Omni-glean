#!/usr/bin/env python3
"""Fetch the configured author's latest Douyin posts on this Mac, without an LLM.

HTTP requests use the local cookie file and curl_cffi's Chrome TLS profile.
Signing uses the separately licensed Apache-2.0 adapter. This implementation
is offline-tested; acceptance by the live platform is not yet verified.
Cookie values and signed requests are never printed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from douyin_access import (AccessState, DouyinFetchError, DouyinNetworkError, DouyinRateLimited,
                           DouyinResponseError, DouyinSessionUnavailable, DouyinVerificationRequired,
                           retry_deadline)
from platform_support import douyin_cookie_lock
from pathlib import Path
from urllib.parse import urlencode, urlsplit

ROOT = Path(__file__).resolve().parent
API_URL = "https://www.douyin.com/aweme/v1/web/aweme/post/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)
SHANGHAI = timezone(timedelta(hours=8))
SCREEN_WIDTH, SCREEN_HEIGHT = 2560, 1440
BROWSER_PLATFORM = "MacIntel"  # Matches the simulated browser profile below.
# A pagination checkpoint applies to the whole response, not just the
# requested count. Retain every item within this defensive per-page bound.
MAX_PAGE_ITEMS = 200


def cookie_file_path() -> Path:
    """Use only an explicit path or this installation's private state."""
    explicit = os.environ.get("LOCAL_MONITOR_DOUYIN_COOKIE_FILE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    state = Path(os.environ.get("LOCAL_CONTENT_MONITOR_STATE_DIR", str(ROOT / "state"))).expanduser()
    local = state / "douyin_cookie.txt"
    return local


def _node_executable() -> str:
    explicit = os.environ.get("LOCAL_MONITOR_NODE_PATH", "").strip()
    if explicit:
        found = shutil.which(str(Path(explicit).expanduser()))
        if found:
            return found
        raise DouyinFetchError("LOCAL_MONITOR_NODE_PATH does not name an available Node.js executable")
    found = shutil.which("node") or shutil.which("node.exe")
    if found:
        return found
    for candidate in (Path("/opt/homebrew/bin/node"), Path("/usr/local/bin/node")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise DouyinFetchError("Node.js is unavailable; set LOCAL_MONITOR_NODE_PATH or add node to PATH")


def _signature(query: str) -> str:
    try:
        from douyin_signer_apache import sign_query
    except ImportError:
        raise DouyinFetchError("Douyin Apache signer is missing or unavailable") from None
    try:
        result = sign_query(query, USER_AGENT, screen_width=SCREEN_WIDTH,
                            screen_height=SCREEN_HEIGHT, browser_platform=BROWSER_PLATFORM)
    except Exception:
        # An exception might include query parameters; do not log it.
        raise DouyinFetchError("Douyin offline signer failed") from None
    if not isinstance(result, str) or not result.strip():
        raise DouyinFetchError("Douyin offline signer returned an invalid result")
    return result.strip()


def _target(target):
    """Validate explicit target identity before credentials or network access."""
    if not isinstance(target, dict) or target.get("platform") != "douyin":
        raise ValueError("An explicit Douyin target is required.")
    account = target.get("account_id")
    if not isinstance(account, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", account):
        raise ValueError("Invalid Douyin sec_uid.")
    uid = target.get("author_uid")
    if uid is not None and (not isinstance(uid, str) or not re.fullmatch(r"[0-9]{1,64}", uid)):
        raise ValueError("Invalid Douyin author_uid.")
    name = target.get("name") or ""
    if not isinstance(name, str) or len(name) > 128 or any(ord(c) < 32 for c in name):
        raise ValueError("Invalid target display name.")
    return {"platform": "douyin", "account_id": account, "author_uid": uid, "name": name}


def _params(limit: int, cookies: dict[str, str], max_cursor: str = "0", target=None) -> dict[str, str]:
    target = _target(target)
    params = {
        "sec_user_id": target["account_id"],
        "count": str(min(limit, 20)),
        "max_cursor": max_cursor,
        "locate_query": "false",
        "publish_video_strategy_type": "2",
        "device_platform": "webapp",
        "aid": "6383",
        "channel": "channel_pc_web",
        "version_code": "190600",
        "version_name": "19.6.0",
        "update_version_code": "170400",
        "pc_client_type": "1",
        "cookie_enabled": "true",
        "browser_language": "zh-CN",
        "browser_platform": BROWSER_PLATFORM,
        "browser_name": "Chrome",
        "browser_version": "136.0.0.0",
        "browser_online": "true",
        "engine_name": "Blink",
        "engine_version": "136.0.0.0",
        "os_name": "Mac OS",
        "os_version": "10.15.7",
        "cpu_core_num": "8",
        "device_memory": "8",
        "platform": "PC",
        "screen_width": str(SCREEN_WIDTH),
        "screen_height": str(SCREEN_HEIGHT),
        "effective_type": "4g",
        "round_trip_time": "50",
        "webid": str(int(time.time() * 1_000_000)) + "123",
    }
    if cookies.get("msToken"):
        params["msToken"] = cookies["msToken"]
    params["a_bogus"] = _signature(urlencode(params))
    return params


def _images(item: dict) -> list[str]:
    result = []
    for image in item.get("images") or []:
        candidates = image.get("url_list") or (image.get("display_image") or {}).get("url_list") or []
        if candidates and isinstance(candidates[0], str) and candidates[0].startswith("https://"):
            result.append(candidates[0])
    return result


def _normalize(payload: dict, limit: int, target=None) -> list[dict]:
    target = _target(target)
    if not isinstance(payload, dict) or payload.get("status_code") != 0:
        code = payload.get("status_code", "missing") if isinstance(payload, dict) else "missing"
        raise DouyinFetchError(f"Douyin API rejected request (status_code={code})")
    items = payload.get("aweme_list")
    if not isinstance(items, list):
        raise DouyinFetchError("Douyin API returned an invalid posts list")
    if not items and payload.get("has_more") in (1, True):
        raise DouyinFetchError("Douyin returned an inconsistent empty page with more results")
    posts = []
    for item in items[:limit]:
        if not isinstance(item, dict):
            raise DouyinFetchError("Douyin returned a malformed post")
        author = item.get("author") or {}
        if not isinstance(author, dict):
            raise DouyinFetchError("Douyin returned malformed author data")
        expected_sec_uid = target["account_id"]
        expected_uid = target["author_uid"]
        if author.get("sec_uid") != expected_sec_uid or (expected_uid is not None and str(author.get("uid")) != expected_uid):
            raise DouyinFetchError("Douyin returned an unexpected author; no posts accepted")
        pid = str(item.get("aweme_id") or "")
        timestamp = item.get("create_time")
        if not pid.isdigit():
            raise DouyinFetchError("Douyin post ID is missing")
        published_at = ""
        if type(timestamp) in (int, float) and timestamp > 0:
            try:
                published_at = datetime.fromtimestamp(timestamp, SHANGHAI).isoformat()
            except (OSError, OverflowError, ValueError):
                pass
        text = str(item.get("desc") or "").strip()
        images = _images(item)
        post = {
            "source": "douyin",
            "author": author.get("nickname") or target["name"] or target["account_id"],
            "author_id": str(author.get("uid")) if author.get("uid") is not None else "",
            "id": pid,
            "title": text.splitlines()[0] if text else "抖音作品",
            "text": text,
            "url": f"https://www.douyin.com/{'note' if images else 'video'}/{pid}",
            "published_at": published_at,
            "images": images,
            "verified_image_hosts": sorted({urlsplit(url).hostname for url in images if urlsplit(url).hostname}),
            "media_type": "images" if images else "video",
        }
        post["target_id"] = target["account_id"]
        post["identity_basis"] = ("response_sec_uid_and_uid" if expected_uid is not None
                                  else "response_sec_uid")
        cover = ((item.get("video") or {}).get("cover") or {}).get("url_list") or []
        if cover and isinstance(cover[0], str) and cover[0].startswith("https://"):
            post["cover_url"] = cover[0]
        posts.append(post)
    return posts


def _request_page(limit: int = 20, max_cursor: str = "0", target=None) -> dict:
    """Return a fresh API page; credentials and signed URLs never enter errors."""
    target = _target(target)
    cookie = cookie_file_path()
    try:
        # Serialize authorization checks and the request itself. A denial is
        # durable before another author, process or login can use the session.
        with douyin_cookie_lock(cookie):
            access = AccessState.load(cookie)
            if access.manual == "request_pending":
                # The lock just became ours, so the previous request exited
                # without recording a safe outcome.
                access = AccessState(manual="verification_required", retry_at=access.retry_at)
                access.save(cookie)
            access.check()
            try:
                raw = cookie.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeError):
                raise DouyinSessionUnavailable("Douyin cookie file is missing or unreadable") from None
            # A process loss or failed denial write must leave the session
            # paused. Older installations may not yet have an access file.
            AccessState(manual="request_pending").save(cookie)
            try:
                response = _get_response(limit, max_cursor, target, raw)
                payload = _response_payload(response, cookie)
            except (DouyinVerificationRequired, DouyinRateLimited):
                raise  # The specific restriction replaced the pending marker.
            except DouyinFetchError:
                AccessState().save(cookie)
                raise
            AccessState().save(cookie)
            return payload
    except (OSError, ValueError):
        raise DouyinSessionUnavailable("Douyin local session or access state is unavailable") from None


def _get_response(limit: int, max_cursor: str, target: dict, raw: str):
    if not raw or "\n" in raw or "\r" in raw:
        raise DouyinSessionUnavailable("Douyin cookie file must contain a single Cookie header")
    cookies = dict(part.strip().split("=", 1) for part in raw.split(";") if "=" in part)
    if not cookies.get("sessionid"):
        raise DouyinSessionUnavailable("Existing Douyin cookie file has no sessionid")
    try:
        from curl_cffi import requests
    except ImportError as exc:
        raise DouyinFetchError("Run with local-content-monitor/.venv/bin/python (curl_cffi required)") from exc
    headers = {
        "Cookie": raw,
        "User-Agent": USER_AGENT,
        "Referer": f"https://www.douyin.com/user/{target['account_id']}",
        "Accept": "application/json",
        "x-tt-argus": "1",
        "uifid": cookies.get("UIFID") or cookies.get("UIFID_TEMP", ""),
    }
    try:
        return requests.get(
            API_URL,
            params=_params(limit, cookies, max_cursor, target=target),
            headers=headers,
            impersonate="chrome136",
            timeout=25,
            allow_redirects=False,
        )
    except DouyinFetchError:
        raise
    except Exception:
        # A client exception can contain signed URLs or session data.  Suppress
        # exception chaining as well as the original message.
        raise DouyinNetworkError("Douyin HTTP request failed") from None


def _response_payload(response, cookie: Path) -> dict:
    headers = getattr(response, "headers", {})
    status = response.status_code
    retry_after = headers.get("Retry-After")
    limited = status == 429 or (status == 503 and bool(retry_after))
    if not limited and status not in (200, 401, 403) and not 300 <= status < 400:
        raise DouyinResponseError(f"Douyin HTTP {status}")

    denied = status in (401, 403) or 300 <= status < 400
    if status == 200:
        content_type = headers.get("Content-Type", "").lower()
        prefix = response.content[:256].lstrip().lower()
        denied = "text/html" in content_type or prefix.startswith((b"<!doctype html", b"<html"))
    payload = None
    if not denied and response.content:
        try:
            payload = response.json()
        except (ValueError, TypeError):
            pass  # HTTP restrictions still apply when their bodies are not JSON.
    if isinstance(payload, dict):
        data = payload.get("data")
        message = payload.get("status_msg")
        verification_markers = ("安全风险", "访问受限", "登录环境存在风险", "验证码", "完成验证",
                                "请先验证", "安全验证", "请先登录", "登录已过期", "captcha",
                                "verification required", "login required")
        denied = bool(payload.get("verify_check_info") or
                      (isinstance(data, dict) and data.get("verify_check_info")) or
                      (isinstance(message, str) and
                       any(marker in message.casefold() for marker in verification_markers)))
        limited = limited or payload.get("status_code") == 429
    if denied or limited:
        deadline = retry_deadline(retry_after, time.time()) if limited or retry_after else 0
        AccessState(manual="verification_required" if denied else "", retry_at=deadline).save(cookie)
        if denied:
            raise DouyinVerificationRequired("Douyin access requires manual review; collection paused.")
        raise DouyinRateLimited("Douyin collection paused until its retry deadline.")
    if not isinstance(payload, dict):
        raise DouyinResponseError("Empty or invalid Douyin JSON response")
    code = payload.get("status_code")
    if type(code) is not int or code != 0:
        raise DouyinResponseError("Douyin API rejected the request")
    return payload


def fetch_posts(limit: int = 20, target=None) -> list[dict]:
    """Fetch up to 20 recent posts; raise on auth/network/challenge/parse failure."""
    target = _target(target)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
        raise ValueError("Douyin latest-post limit must be between 1 and 20")
    payload = _request_page(limit, target=target)
    return _normalize(payload, limit, target=target)


def fetch_page(*, target, cursor=None) -> dict:
    """Return one validated page and a non-speculative continuation state."""
    target = _target(target)
    if cursor is not None and (not isinstance(cursor, str) or not re.fullmatch(r"[0-9]{1,32}", cursor)):
        raise ValueError("Invalid Douyin cursor.")
    current = str(int(cursor)) if cursor is not None else "0"
    payload = _request_page(20, current, target=target)
    if not isinstance(payload, dict) or payload.get("status_code") != 0:
        raise DouyinFetchError("Douyin API rejected or malformed the page")
    items = payload.get("aweme_list")
    if not isinstance(items, list):
        raise DouyinFetchError("Douyin API returned an invalid posts list")
    if len(items) > MAX_PAGE_ITEMS:
        # Refuse the page rather than silently skipping records while
        # accepting a cursor that may already be past them.
        raise DouyinFetchError("Douyin page exceeds the safe item limit; continuity is unverified")
    more = payload.get("has_more")
    if more is not None and (type(more) not in (bool, int) or more not in (0, 1)):
        records = _normalize(payload, len(items), target=target)
        return {"records": records, "next_cursor": None, "complete": False,
                "continuity": "unverified", "reason": "invalid_has_more"}
    if not items and more == 1:
        return {"records": [], "next_cursor": None, "complete": False,
                "continuity": "unverified", "reason": "empty_nonterminal_page"}
    records = _normalize(payload, len(items), target=target)
    if more == 0 and more is not None:
        return {"records": records, "next_cursor": None, "complete": True,
                "continuity": "complete", "reason": None}
    if more is None:
        return {"records": records, "next_cursor": None, "complete": False,
                "continuity": "unverified", "reason": "missing_has_more"}
    raw = payload.get("max_cursor")
    if ((type(raw) is int and raw > 0 and len(str(raw)) <= 32) or
        (isinstance(raw, str) and re.fullmatch(r"[0-9]{1,32}", raw) and int(raw) > 0)):
        next_cursor = str(int(raw))
    else:
        return {"records": records, "next_cursor": None, "complete": False,
                "continuity": "unverified", "reason": "missing_or_invalid_cursor"}
    if next_cursor == current:
        return {"records": records, "next_cursor": next_cursor, "complete": False,
                "continuity": "unverified", "reason": "repeated_cursor"}
    return {"records": records, "next_cursor": next_cursor, "complete": False,
            "continuity": "more", "reason": None}


def fetch_since(known_ids: set[str], max_pages: int = 10, target=None) -> list[dict]:
    """Legacy all-or-error full scan; use fetch_page for resumable scans.

    A known post may be pinned, so no known ID is used as a stopping boundary.
    """
    target = _target(target)
    if not isinstance(known_ids, set) or any(not isinstance(pid, str) for pid in known_ids):
        raise ValueError("Douyin known_ids must be a set of post ID strings")
    if not isinstance(max_pages, int) or isinstance(max_pages, bool) or not 1 <= max_pages <= 100:
        raise ValueError("Douyin max_pages must be between 1 and 100")
    result: list[dict] = []
    collected_ids: set[str] = set()
    cursors = set()
    cursor = None
    for page_index in range(max_pages):
        page = fetch_page(target=target, cursor=cursor)
        for post in page["records"]:
            if post["id"] not in collected_ids:
                result.append(post)
                collected_ids.add(post["id"])
        if page["complete"]:
            return result
        if page["continuity"] != "more" or page["next_cursor"] in cursors:
            raise DouyinFetchError("Douyin history continuity is unverified")
        cursor = page["next_cursor"]
        cursors.add(cursor)
        time.sleep(1)
    raise DouyinFetchError(f"Douyin history gap: {max_pages} page budget exhausted; continuity unverified")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-id", required=True, help="Explicit Douyin sec_uid.")
    parser.add_argument("--author-uid", help="Optional numeric UID for extra verification.")
    parser.add_argument("--name", default="", help="Optional display name; not used as identity.")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--output", type=Path, help="Save the successful public-post snapshot")
    args = parser.parse_args()
    try:
        target = {"platform": "douyin", "account_id": args.account_id,
                  "author_uid": args.author_uid, "name": args.name}
        posts = fetch_posts(args.limit, target=target)
    except (DouyinFetchError, ValueError) as exc:
        print(json.dumps({"ok": False, "source": "douyin", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    snapshot = {
        "ok": True,
        "source": "douyin",
        "fetched_at": datetime.now(SHANGHAI).isoformat(),
        "author": args.name,
        "author_sec_uid": args.account_id,
        "count": len(posts),
        "posts": posts,
    }
    serialized = json.dumps(snapshot, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(serialized + "\n", encoding="utf-8")
    print(serialized)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
