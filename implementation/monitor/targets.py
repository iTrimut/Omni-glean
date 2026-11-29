"""Validate explicitly configured account targets without network requests.

Account IDs are stable source identifiers, not nicknames.  URL parsing is
convenience only; resolving shortened links requires a separate explicit step.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_DOUYIN_ID = re.compile(r"[A-Za-z0-9_-]{1,256}\Z")
_UID = re.compile(r"[0-9]{1,64}\Z")
_PLATFORMS = frozenset(("douyin", "tonghuashun"))
_HOSTS = {
    "douyin": frozenset(("douyin.com", "www.douyin.com")),
    "tonghuashun": frozenset(("t.10jqka.com.cn",)),
}


def _account_id(platform: str, raw: str) -> str:
    value = raw.strip()
    if "://" in value:
        try:
            parts = urlsplit(value)
            host = (parts.hostname or "").lower()
            if parts.scheme != "https" or host not in _HOSTS[platform] or parts.username or parts.password:
                raise ValueError("URL host must be the selected platform's official site")
            if parts.port not in (None, 443):
                raise ValueError("unsupported URL port")
            if platform == "douyin":
                match = re.fullmatch(r"/user/([A-Za-z0-9_-]{1,256})/?", parts.path)
                if not match:
                    raise ValueError("use a full Douyin profile URL or sec_uid")
                value = match.group(1)
            else:
                values = parse_qs(parts.query).get("user_code", [])
                if len(values) != 1:
                    raise ValueError("Tonghuashun URL must include one user_code")
                value = values[0]
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid account URL") from exc
    pattern = _DOUYIN_ID if platform == "douyin" else _ID
    if not pattern.fullmatch(value):
        raise ValueError("invalid stable account ID")
    return value


def normalize_target(item: object) -> dict:
    if not isinstance(item, dict):
        raise ValueError("each target must be an object")
    unknown = set(item) - {"platform", "account_id", "name", "author_uid"}
    if unknown:
        raise ValueError("unrecognized target fields")
    platform = item.get("platform")
    raw = item.get("account_id")
    if platform not in _PLATFORMS or not isinstance(raw, str):
        raise ValueError("target requires platform and account_id")
    name = item.get("name", "")
    uid = item.get("author_uid", "")
    if not isinstance(name, str) or len(name) > 120 or any(ord(c) < 32 for c in name):
        raise ValueError("invalid target display name")
    if not isinstance(uid, str) or (uid and (platform != "douyin" or not _UID.fullmatch(uid))):
        raise ValueError("invalid author_uid")
    result = {"platform": platform, "account_id": _account_id(platform, raw)}
    if name.strip():
        result["name"] = name.strip()
    if uid:
        result["author_uid"] = uid
    return result


def normalize_targets(data: object, *, allow_empty: bool = False) -> list[dict]:
    if not isinstance(data, list) or (not data and not allow_empty):
        raise ValueError("configure at least one target")
    result = [normalize_target(item) for item in data]
    ids = [(target["platform"], target["account_id"]) for target in result]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate target")
    return result


def load_targets(path: Path, *, allow_empty: bool = False) -> list[dict]:
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256_000:
        raise ValueError("target configuration is unavailable")
    try:
        return normalize_targets(json.loads(path.read_text(encoding="utf-8")), allow_empty=allow_empty)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid target configuration") from exc


def _read_for_management(path: Path) -> list[dict]:
    if not path.exists() and not path.is_symlink():
        return []
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256_000:
        raise ValueError("target configuration is unavailable")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid target configuration") from exc
    return [] if value == [] else normalize_targets(value)


@contextmanager
def configuration_lock(path: Path):
    """Serialize readers that may send with target-list modifications."""
    from platform_support import acquire_file_lock
    path = Path(path)
    if not path.parent.is_dir() or path.is_symlink():
        raise ValueError("target configuration directory is unavailable")
    lock_path = path.with_name(path.name + ".lock")
    if lock_path.is_symlink():
        raise ValueError("invalid target lock")
    with lock_path.open("a+") as lock:
        acquire_file_lock(lock)
        yield


def update_targets(path: Path, action: str, item: dict) -> list[dict]:
    """Atomically add/remove a target; synchronize with in-flight sends."""
    from platform_support import prepare_private_output
    path = Path(path)
    normalized = normalize_target(item)
    with configuration_lock(path):
        current = _read_for_management(path)
        key = normalized["platform"], normalized["account_id"]
        matching = [value for value in current if (value["platform"], value["account_id"]) == key]
        if action == "add":
            if matching:
                raise ValueError("target already configured")
            result = current + [normalized]
        elif action == "remove":
            if not matching:
                raise ValueError("target not configured")
            result = [value for value in current if (value["platform"], value["account_id"]) != key]
        else:
            raise ValueError("unknown target action")
        fd, tmp = tempfile.mkstemp(prefix=".targets-", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                prepare_private_output(Path(tmp), fd=handle.fileno())
                json.dump(result, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
        return result


def main() -> int:
    from platform_support import configure_console, console_json
    configure_console()
    parser = argparse.ArgumentParser(description="Manage configured author targets locally.")
    parser.add_argument("--file", type=Path,
                        default=Path(os.environ.get("LOCAL_MONITOR_TARGETS_FILE", Path(__file__).resolve().parent / "targets.json")))
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    for action in ("add", "remove"):
        command = commands.add_parser(action)
        command.add_argument("--platform", choices=sorted(_PLATFORMS), required=True)
        command.add_argument("--account-id", required=True, help="Stable ID or supported full profile URL.")
        if action == "add":
            command.add_argument("--name", default="")
            command.add_argument("--author-uid", default="")
    args = parser.parse_args()
    try:
        if args.action == "list":
            result = _read_for_management(args.file)
        else:
            item = {"platform": args.platform, "account_id": args.account_id}
            if args.action == "add":
                item.update(name=args.name, author_uid=args.author_uid)
            result = update_targets(args.file, args.action, item)
    except (OSError, ValueError, PermissionError):
        print(json.dumps({"ok": False, "error": "invalid_or_unavailable_target_configuration"}))
        return 1
    print(console_json({"ok": True, "targets": result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
