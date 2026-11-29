"""Bounded, credential-free cache for images already named by source records."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import queue
import socket
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo
from platform_support import acquire_file_lock

MAX_IMAGE_BYTES = 20 * 1024 * 1024
IMAGE_TIMEOUT = 20
TRUSTED_IMAGE_DOMAINS = ("thsi.cn", "douyinpic.com", "byteimg.com", "ibyteimg.com")
TZ = ZoneInfo("Asia/Shanghai")


class MediaCacheError(RuntimeError):
    pass


def canonical_image_url(value: str) -> str:
    """Image identity excludes expiring query parameters and fragments."""
    try:
        parsed = urlsplit(str(value))
        host = (parsed.hostname or "").lower()
        if parsed.port and parsed.port not in (80, 443):
            host += f":{parsed.port}"
        return urlunsplit((parsed.scheme.lower(), host, parsed.path, "", ""))
    except ValueError:
        return str(value).split("?", 1)[0].split("#", 1)[0]


def _root(root: Path) -> Path:
    root = Path(root).expanduser()
    if root.is_symlink():
        raise MediaCacheError("archive_root_must_not_be_symlink")
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def _inside(root: Path, relative: str) -> Path:
    path = root / relative
    if not path.resolve().is_relative_to(root):
        raise MediaCacheError("cache_path_outside_archive")
    return path


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_manifest(archive_root: Path) -> dict:
    root = Path(archive_root).expanduser().resolve()
    path = _inside(root, ".archive/media_cache.json")
    if not path.exists():
        return {"schema": 1, "images": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MediaCacheError("media_manifest_unreadable") from exc
    if not isinstance(value, dict) or not isinstance(value.get("images"), dict):
        raise MediaCacheError("media_manifest_invalid")
    return value


def _validate_url(url: str, *, check_dns: bool = True, deadline: float | None = None) -> None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme != "https" or parsed.username or parsed.password
            or parsed.port not in (None, 443)
            or not any(host == suffix or host.endswith("." + suffix) for suffix in TRUSTED_IMAGE_DOMAINS)):
        raise MediaCacheError("untrusted_image_url")
    if check_dns:
        deadline = deadline or time.monotonic() + IMAGE_TIMEOUT
        resolved: queue.Queue = queue.Queue(maxsize=1)

        def resolve() -> None:
            try:
                resolved.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
            except OSError as exc:
                resolved.put(exc)

        threading.Thread(target=resolve, daemon=True).start()
        try:
            addresses = resolved.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise MediaCacheError("image_download_timeout") from None
        if isinstance(addresses, OSError):
            raise MediaCacheError("image_dns_failed") from None
        if not addresses or any(not ipaddress.ip_address(entry[4][0]).is_global for entry in addresses):
            raise MediaCacheError("image_dns_is_not_public")


def _image_extension(data: bytes, content_type: str) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return ".avif"
    if data.startswith(b"BM"):
        return ".bmp"
    raise MediaCacheError("download_was_not_a_supported_bitmap")


def _download_image(url: str) -> tuple[bytes, str]:
    """Each redirect is revalidated; no Cookie/Authorization/session is used."""
    try:
        from curl_cffi import requests
    except ImportError as exc:
        raise MediaCacheError("curl_cffi_required") from exc
    deadline = time.monotonic() + IMAGE_TIMEOUT
    current = url
    for _ in range(4):
        _validate_url(current, deadline=deadline)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MediaCacheError("image_download_timeout")
        body = bytearray()
        too_large = False

        def receive(chunk: bytes) -> int:
            nonlocal too_large
            if len(body) + len(chunk) > MAX_IMAGE_BYTES:
                too_large = True
                return 0
            body.extend(chunk)
            return len(chunk)

        try:
            response = requests.get(
                current,
                headers={"Accept": "image/*", "Accept-Encoding": "identity",
                         "User-Agent": "Mozilla/5.0 local-content-monitor/1.0"},
                timeout=remaining, allow_redirects=False, discard_cookies=True,
                accept_encoding="identity", content_callback=receive,
            )
        except Exception as exc:
            if too_large:
                raise MediaCacheError("image_exceeds_20mb") from None
            if time.monotonic() >= deadline:
                raise MediaCacheError("image_download_timeout") from None
            raise MediaCacheError("image_download_failed") from None
        if time.monotonic() > deadline:
            raise MediaCacheError("image_download_timeout")
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            if not location:
                raise MediaCacheError("image_redirect_has_no_destination")
            current = urljoin(current, location)
            continue
        if response.status_code != 200:
            raise MediaCacheError(f"image_http_{response.status_code}")
        if not body:
            raise MediaCacheError("image_response_was_empty")
        return bytes(body), _image_extension(bytes(body[:32]), response.headers.get("content-type", ""))
    raise MediaCacheError("image_redirect_limit")


def cache_images(urls: list[str], archive_root: Path) -> dict[str, dict]:
    """Cache trusted source image URLs; failed rows are retried on the next call.

    Keys are canonical URL identities. Only a verified bitmap written to disk
    receives status=downloaded. The returned paths are relative to the archive.
    """
    root = _root(archive_root)
    metadata = _inside(root, ".archive")
    metadata.mkdir(parents=True, exist_ok=True)
    lock_path = _inside(root, ".archive/media.lock")
    with lock_path.open("a+") as lock:
        acquire_file_lock(lock)
        manifest = read_manifest(root)
        rows = manifest["images"]
        selected = {}
        for url in dict.fromkeys(str(value) for value in urls if value):
            identity = canonical_image_url(url)
            key = hashlib.sha256(identity.encode()).hexdigest()
            previous = rows.get(key) if isinstance(rows.get(key), dict) else {}
            row = dict(previous)
            row.update({"url": url, "identity": identity})
            relative = row.get("path")
            existing = _inside(root, relative) if isinstance(relative, str) and relative else None
            if (row.get("status") == "downloaded" and existing is not None
                    and existing.is_file() and not existing.is_symlink()
                    and 0 < existing.stat().st_size <= MAX_IMAGE_BYTES):
                selected[identity] = row
                rows[key] = row
                continue
            row.update({"status": "failed", "attempts": int(row.get("attempts", 0)) + 1,
                        "last_attempt_at": datetime.now(TZ).isoformat()})
            try:
                _validate_url(url, check_dns=False)
                data, extension = _download_image(url)
                relative = f"配图/{key[:2]}/{key}{extension}"
                destination = _inside(root, relative)
                destination.parent.mkdir(parents=True, exist_ok=True)
                fd, temporary = tempfile.mkstemp(prefix=".image-", dir=destination.parent)
                try:
                    with os.fdopen(fd, "wb") as image_file:
                        image_file.write(data)
                        image_file.flush()
                        os.fsync(image_file.fileno())
                    os.replace(temporary, destination)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
                row.update({"status": "downloaded", "path": relative, "bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "downloaded_at": datetime.now(TZ).isoformat()})
                row.pop("error", None)
            except (MediaCacheError, OSError, ValueError) as exc:
                row["error"] = str(exc) if isinstance(exc, MediaCacheError) else "image_cache_write_failed"
            rows[key] = row
            selected[identity] = row
        _atomic_json(_inside(root, ".archive/media_cache.json"), manifest)
        return selected


def cached_images(archive_root: Path) -> dict[str, dict]:
    """Read cache metadata without downloading or changing anything."""
    root = Path(archive_root).expanduser().resolve()
    manifest = read_manifest(root)
    result = {}
    for row in manifest["images"].values():
        if not isinstance(row, dict) or not isinstance(row.get("identity"), str):
            continue
        row = dict(row)
        relative = row.get("path")
        if isinstance(relative, str) and relative:
            try:
                path = _inside(root, relative)
                row["absolute_path"] = str(path)
                if row.get("status") == "downloaded" and (not path.is_file() or path.is_symlink()):
                    row.update(status="failed", error="cached_image_missing")
            except MediaCacheError:
                row.update(status="failed", error="cache_path_outside_archive")
                row.pop("path", None)
        result[row["identity"]] = row
    return result
