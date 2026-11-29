"""Write source records to a dated desktop Markdown archive and read them back.

Source hashes live in .archive/source_index.json, independently of editable MD.
An unchanged source never rewrites an existing document. Source updates preserve
the previous document in .history, including any edits the user made to it.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat as stat_module
import tempfile
import threading
import unicodedata
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import media_cache
from platform_support import acquire_file_lock

SCHEMA = "local-content-monitor.archive.v1"
TZ = ZoneInfo("Asia/Shanghai")
PLATFORMS = {"tonghuashun": "同花顺", "douyin": "抖音"}
TEXT_START = "<!-- archive:original:start -->"
TEXT_END = "<!-- archive:original:end -->"
IMAGE_PATTERN = re.compile(r'!\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+)(?:\s+"[^"\n]*")?)\s*\)')
LOGGER = logging.getLogger(__name__)
_FILE_HASH_CACHE: OrderedDict[str, tuple[tuple[int, ...], str]] = OrderedDict()
_FILE_HASH_LOCK = threading.Lock()
_FILE_HASH_CACHE_LIMIT = 256


class ArchiveError(RuntimeError):
    pass


def effective_title(record: dict) -> str:
    title = str(record.get("title") or "").strip()
    if title:
        return title
    for line in str(record.get("text") or "").splitlines():
        if line.strip():
            return line.strip()[:60]
    return "未命名内容"


def _published(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        raise ArchiveError("Record has an invalid publication time.") from None
    if result.tzinfo is None:
        raise ArchiveError("Record has an ambiguous publication time.")
    return result.astimezone(TZ)


def _published_or_unknown(value) -> str:
    """Never turn collection time or an ambiguous value into publication time."""
    try:
        return _published(value).isoformat()
    except ArchiveError:
        return ""


def canonical_cover_url(value: str) -> str:
    """Only the observed Douyin PC cover mirror family shares an identity."""
    identity = media_cache.canonical_image_url(value)
    try:
        parsed = urlsplit(identity)
        if (parsed.scheme == "https" and parsed.port in (None, 443)
                and re.fullmatch(r"p[0-9]+-pc-sign\.douyinpic\.com", parsed.hostname or "")):
            return urlunsplit(("https", "pc-sign.douyinpic.com", parsed.path, "", ""))
    except ValueError:
        pass
    return identity


def core_values(record: dict) -> dict:
    """Canonical source fields; transport/cache timestamps are deliberately absent."""
    image_urls = record.get("images", record.get("image_urls", [])) or []
    return {
        "source": str(record.get("source") or ""),
        "id": str(record.get("id") or ""),
        "author": str(record.get("author") or ""),
        "title": effective_title(record),
        "text": str(record.get("text") or ""),
        "url": str(record.get("url", record.get("source_url", "")) or ""),
        "published_at": _published_or_unknown(record.get("published_at")),
        "images": [media_cache.canonical_image_url(str(url)) for url in image_urls],
        "cover_url": canonical_cover_url(str(record.get("cover_url") or "")),
        "manual_image_refs": list(record.get("manual_image_refs") or []),
    }


def core_fingerprint(record: dict) -> str:
    return _values_fingerprint(core_values(record))


def _values_fingerprint(values: dict) -> str:
    encoded = json.dumps(values, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _legacy_cover_hash_matches(record: dict, prior_hash: str, prior_cover: str) -> bool:
    """Migrate this narrow hash rule without replacing existing editable MD.

    Reconstructing the old hash from current source fields and the previous
    cover proves every other source field is unchanged. A different asset path
    must still produce a normal archived source revision.
    """
    if not prior_cover or canonical_cover_url(prior_cover) != canonical_cover_url(str(record.get("cover_url") or "")):
        return False
    legacy = core_values(record)
    legacy["cover_url"] = media_cache.canonical_image_url(prior_cover)
    return _values_fingerprint(legacy) == prior_hash


def _safe_component(value: str, limit: int = 48) -> str:
    value = unicodedata.normalize("NFKC", str(value))
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", value)
    value = re.sub(r"\s+", "_", value).strip(" ._")
    return (value[:limit].rstrip(" ._") or "未命名内容")


def _root(root: Path) -> Path:
    root = Path(root).expanduser()
    if root.is_symlink():
        raise ArchiveError("The archive folder must not be a symbolic link.")
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def _inside(root: Path, relative: str) -> Path:
    candidate = root / relative
    if not candidate.resolve().is_relative_to(root):
        raise ArchiveError("Archive path escapes the requested folder.")
    return candidate


def _file_stat_key(value: os.stat_result) -> tuple[int, ...]:
    return (value.st_dev, value.st_ino, value.st_mtime_ns, value.st_ctime_ns, value.st_size)


def _real_image_digest(root: Path, relative: str) -> str:
    """Hash actual bounded, regular, non-symlink image files inside this root.

    A changed mtime triggers a fresh read, but only changed bytes change the
    returned digest. Failed/unstable reads are not cached and do not affect MD.
    """
    try:
        candidate = root / relative
        resolved = candidate.resolve(strict=True)
        if not resolved.is_relative_to(root):
            return ""
        probe = candidate
        while probe != root:
            if probe.is_symlink() or probe.parent == probe:
                return ""
            probe = probe.parent
        before = candidate.lstat()
        if not stat_module.S_ISREG(before.st_mode) or not 0 < before.st_size <= media_cache.MAX_IMAGE_BYTES:
            return ""
        key = _file_stat_key(before)
        cache_key = str(resolved)
        with _FILE_HASH_LOCK:
            previous = _FILE_HASH_CACHE.get(cache_key)
            if previous and previous[0] == key:
                _FILE_HASH_CACHE.move_to_end(cache_key)
                return previous[1]
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(candidate, flags)
        with os.fdopen(fd, "rb") as image:
            opened = os.fstat(image.fileno())
            if not stat_module.S_ISREG(opened.st_mode) or _file_stat_key(opened) != key:
                return ""
            digest = hashlib.sha256()
            total = 0
            while chunk := image.read(256 * 1024):
                total += len(chunk)
                if total > media_cache.MAX_IMAGE_BYTES:
                    return ""
                digest.update(chunk)
            if total != before.st_size or _file_stat_key(os.fstat(image.fileno())) != key:
                return ""
        if _file_stat_key(candidate.lstat()) != key:
            return ""
        result = digest.hexdigest()
        with _FILE_HASH_LOCK:
            _FILE_HASH_CACHE[cache_key] = (key, result)
            _FILE_HASH_CACHE.move_to_end(cache_key)
            while len(_FILE_HASH_CACHE) > _FILE_HASH_CACHE_LIMIT:
                _FILE_HASH_CACHE.popitem(last=False)
        return result
    except (OSError, RuntimeError, ValueError, TypeError):
        return ""


def _image_file_hashes(root: Path, images: list[dict]) -> list[str]:
    result = []
    for image in images:
        url = str(image.get("url") or "")
        relative = str(image.get("path") or "")
        identity = media_cache.canonical_image_url(url) if url else relative or str(image.get("reference") or "")
        if not identity:
            continue
        digest = _real_image_digest(root, relative) if relative else ""
        result.append(identity + "|" + digest)
    return result


def _atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".archive-write-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_text(path: Path) -> str:
    with path.open("r", encoding="utf-8", newline="") as handle:
        return handle.read()


def _load_index(root: Path) -> dict:
    path = _inside(root, ".archive/source_index.json")
    if not path.exists():
        return {"schema": 1, "records": {}}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ArchiveError("The archive source index cannot be read; documents were not replaced.") from None
    if not isinstance(value, dict) or not isinstance(value.get("records"), dict):
        raise ArchiveError("The archive source index has an invalid format.")
    return value


def _parse_document(text: str) -> tuple[dict, str]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip("\ufeff\r\n") != "---":
        raise ArchiveError("Document has no archive frontmatter.")
    end = next((index for index, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if end is None:
        raise ArchiveError("Document frontmatter is incomplete.")
    metadata = {}
    for line in lines[1:end]:
        match = re.fullmatch(r"([a-z_][a-z_0-9]*):\s*(.*?)\s*", line.rstrip("\r\n"))
        if not match:
            if line.strip():
                raise ArchiveError("Document frontmatter field is malformed.")
            continue
        key, value = match.groups()
        try:
            metadata[key] = json.loads(value)
        except ValueError:
            # Simple manually edited YAML strings are safe to read as text;
            # no YAML constructors, includes, or executable tags are evaluated.
            if value.startswith(("[", "{", '"', "'")):
                raise ArchiveError("Document frontmatter JSON value is malformed.") from None
            metadata[key] = value
    if (metadata.get("schema") != SCHEMA or metadata.get("source") not in PLATFORMS
            or not isinstance(metadata.get("id"), str) or not metadata["id"]):
        raise ArchiveError("Document is not a registered source archive.")
    return metadata, "".join(lines[end + 1:])


def _extract_original(body: str) -> str:
    start = body.find(TEXT_START)
    end = body.rfind(TEXT_END)
    if start >= 0 and end >= start + len(TEXT_START):
        value = body[start + len(TEXT_START):end]
        separator = "\r\n" if value.startswith("\r\n") else "\n"
        if value.startswith("\r\n"):
            value = value[2:]
        elif value.startswith("\n"):
            value = value[1:]
        if value.endswith(separator):
            value = value[:-len(separator)]
        return value
    original = re.search(r"(?m)^##\s+原文\s*$", body)
    if not original:
        raise ArchiveError("Document has no original-text section.")
    images = re.search(r"(?m)^##\s+配图\s*$", body[original.end():])
    section = body[original.end():]
    if images:
        section = section[:images.start()]
    return section.strip("\r\n")


def _image_section(body: str) -> str:
    # Search after the generated end marker, so headings inside the original
    # source text cannot masquerade as the archive's image section.
    search_at = body.rfind(TEXT_END)
    search_at = search_at + len(TEXT_END) if search_at >= 0 else 0
    match = re.search(r"(?m)^##\s+配图\s*$", body[search_at:])
    return body[search_at + match.end():] if match else ""


def _markdown_image(url: str, number: int) -> str:
    return f"![配图 {number}](<{url.replace('>', '%3E')}>)"


def _render(record: dict, fingerprint: str, cached: dict[str, dict], updated_at: str) -> str:
    urls = [str(url) for url in record.get("images") or []]
    paths = []
    for url in urls:
        row = cached.get(media_cache.canonical_image_url(url)) or {}
        paths.append(row.get("path") if row.get("status") == "downloaded" else None)
    metadata = {
        "schema": SCHEMA, "source": str(record["source"]), "id": str(record["id"]),
        "author": str(record.get("author") or "未知作者"), "title": effective_title(record),
        "published_at": _published_or_unknown(record.get("published_at")),
        "source_url": str(record.get("url") or ""), "image_urls": urls, "image_paths": paths,
        "content_hash": fingerprint, "updated_at": updated_at,
    }
    if record.get("cover_url"):
        metadata["cover_url"] = str(record["cover_url"])
    frontmatter = ["---"] + [f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in metadata.items()] + ["---"]
    title = metadata["title"].replace("\n", " ").replace("\r", " ")
    body = [f"# {title}", "", f"- 平台：{PLATFORMS[record['source']]}",
            f"- 作者：{metadata['author']}", f"- 发布时间：{metadata['published_at'] or '未知'}",
            f"- 原文链接：<{metadata['source_url']}>", "", "## 原文", "", TEXT_START,
            str(record.get("text") or ""), TEXT_END, "", "## 配图", ""]
    if not urls:
        body.append("原文没有配图。")
    for number, (url, relative) in enumerate(zip(urls, paths), 1):
        row = cached.get(media_cache.canonical_image_url(url)) or {}
        body.append(_markdown_image(relative or url, number))
        body.append(f"[原图 {number}](<{url.replace('>', '%3E')}>)")
        if not relative:
            body.append("> 本地配图尚未下载成功，将在后续抓取时重试。")
        body.append("")
    return "\n".join(frontmatter) + "\n\n" + "\n".join(body) + "\n"


def _file_name(record: dict) -> str:
    published = _published_or_unknown(record.get("published_at"))
    stamp = _published(published).strftime("%Y-%m-%d_%H-%M-%S") if published else "未知发布时间"
    source = str(record["source"])
    prefix = f"{stamp}_{PLATFORMS[source]}_"
    suffix = f"_{_safe_component(record['id'], 128)}.md"
    budget = 240 - len((prefix + suffix).encode("utf-8"))
    theme = _safe_component(effective_title(record)).encode("utf-8")[:max(4, budget)].decode("utf-8", errors="ignore")
    return prefix + theme + suffix


def sync_source_records(records: list[dict], archive_root: Path) -> dict:
    """Export sources while preserving MD edits whenever the source is unchanged."""
    root = _root(archive_root)
    _inside(root, ".archive").mkdir(parents=True, exist_ok=True)
    result = {"archive_root": str(root), "created": 0, "updated": 0, "unchanged": 0,
              "moved": 0, "errors": [], "image_downloaded": 0, "image_failed": 0}
    with _inside(root, ".archive/source.lock").open("a+") as lock:
        acquire_file_lock(lock)
        index = _load_index(root)
        source_records = {}
        for record in records:
            if (not isinstance(record, dict) or record.get("source") not in PLATFORMS
                    or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(record.get("id") or ""))):
                result["errors"].append("Ignored a source record with invalid source/ID.")
                continue
            source_records[f"{record['source']}:{record['id']}"] = record
        urls = [str(url) for record in source_records.values() for url in record.get("images") or []]
        try:
            cached = media_cache.cache_images(urls, root)
            result["image_downloaded"] = sum(row.get("status") == "downloaded" for row in cached.values())
            result["image_failed"] = sum(row.get("status") != "downloaded" for row in cached.values())
        except media_cache.MediaCacheError as exc:
            cached = {}
            result["image_failed"] = len(set(urls))
            result["errors"].append(str(exc))
        existing = {}
        for path in root.glob("*.md"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                metadata, _ = _parse_document(_read_text(path))
                key = f"{metadata['source']}:{metadata['id']}"
                if key not in existing or path.stat().st_mtime_ns > existing[key][0].stat().st_mtime_ns:
                    existing[key] = (path, metadata)
            except (ArchiveError, OSError, UnicodeError):
                continue
        for key, record in source_records.items():
            try:
                old = index["records"].get(key) or {}
                prior_path, metadata = existing.get(key, (None, {}))
                # A temporary API omission must not erase a previously known
                # source publication time. Never substitute observed time.
                previous_published = _published_or_unknown(metadata.get("published_at"))
                if not _published_or_unknown(record.get("published_at")) and previous_published:
                    record = {**record, "published_at": previous_published}
                fingerprint = core_fingerprint(record)
                prior_fingerprint = old.get("source_hash") or metadata.get("content_hash")
                prior_cover = str(old.get("cover_url") or metadata.get("cover_url") or "")
                # Refresh transport-only URLs in the sidecar, without changing
                # editable document bytes, names, or modification timestamps.
                entry = {"source_hash": fingerprint, "source": record["source"], "id": str(record["id"]),
                         "cover_url": str(record.get("cover_url") or "")}
                if prior_path is not None and (prior_fingerprint == fingerprint
                        or _legacy_cover_hash_matches(record, prior_fingerprint, prior_cover)):
                    entry["md_path"] = prior_path.name
                    index["records"][key] = entry
                    result["unchanged"] += 1
                    continue
                filename = _file_name(record)
                destination = _inside(root, filename)
                if destination.exists() and destination != prior_path:
                    raise ArchiveError("A different file already occupies the archive destination.")
                if prior_path is not None:
                    history_dir = _inside(root, f".history/{_safe_component(record['source'])}_{_safe_component(record['id'], 128)}")
                    history_dir.mkdir(parents=True, exist_ok=True)
                    previous_text = _read_text(prior_path)
                    history_name = datetime.now(TZ).strftime("%Y-%m-%d_%H-%M-%S_%f") + "_" + hashlib.sha256(previous_text.encode()).hexdigest()[:12] + ".md"
                    _atomic_text(history_dir / history_name, previous_text)
                updated_at = datetime.now(TZ).isoformat()
                _atomic_text(destination, _render(record, fingerprint, cached, updated_at))
                if prior_path is not None and prior_path != destination:
                    prior_path.unlink()
                    result["moved"] += 1
                entry["md_path"] = filename
                index["records"][key] = entry
                result["updated" if prior_path is not None else "created"] += 1
            except (ArchiveError, OSError, ValueError, TypeError) as exc:
                result["errors"].append(f"{key}: {type(exc).__name__}: {exc}")
        _atomic_text(_inside(root, ".archive/source_index.json"), json.dumps(index, ensure_ascii=False, indent=2) + "\n")
    result["entries"] = len(read_entries(root))
    return result


def _read_image_refs(metadata: dict, body: str, root: Path, cached: dict) -> tuple[list, list, list]:
    originals = metadata.get("image_urls") if isinstance(metadata.get("image_urls"), list) else []
    original_paths = metadata.get("image_paths") if isinstance(metadata.get("image_paths"), list) else []
    path_to_url = {str(path): str(url) for path, url in zip(original_paths, originals) if path}
    images, local_images, manual_refs = [], [], []
    for match in IMAGE_PATTERN.finditer(_image_section(body)):
        reference = match.group(1) or match.group(2) or ""
        parsed = urlsplit(reference)
        if not parsed.scheme:
            reference = unquote(reference)
        source_url = reference if parsed.scheme in ("http", "https") else path_to_url.get(reference)
        if source_url:
            identity = media_cache.canonical_image_url(source_url)
            row = cached.get(identity) or {}
            latest_url = row.get("url") or source_url
            images.append(latest_url)
            image = {"url": latest_url, "status": row.get("status", "not_cached")}
            for field in ("path", "absolute_path", "error", "bytes", "sha256"):
                if field in row:
                    image[field] = row[field]
            local_images.append(image)
            continue
        manual_refs.append(reference)
        try:
            if parsed.scheme or reference.startswith(("/", "\\")):
                raise ArchiveError("Local image reference is outside the archive.")
            path = _inside(root, reference)
            if not path.is_file() or path.is_symlink():
                raise ArchiveError("Local image file is missing.")
            local_images.append({"url": "", "path": str(path.relative_to(root)),
                                 "absolute_path": str(path), "status": "manual"})
        except (ArchiveError, OSError, ValueError):
            local_images.append({"url": "", "reference": reference, "status": "failed", "error": "manual_image_unavailable"})
    return images, local_images, manual_refs


def read_entries(archive_root: Path) -> list[dict]:
    """Read only registered flat MD files; ignore hidden history and arbitrary MD."""
    requested = Path(archive_root).expanduser()
    if not requested.exists() or requested.is_symlink():
        return []
    root = requested.resolve()
    try:
        cached = media_cache.cached_images(root)
    except (media_cache.MediaCacheError, OSError, ValueError):
        cached = {}
    try:
        index = _load_index(root)["records"]
    except ArchiveError:
        index = {}
    entries = {}
    for path in root.glob("*.md"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            if path.stat().st_size > 8 * 1024 * 1024:
                raise ArchiveError("Document exceeds the read limit.")
            metadata, body = _parse_document(_read_text(path))
            original = _extract_original(body)
            images, local_images, manual_refs = _read_image_refs(metadata, body, root, cached)
            key = f"{metadata['source']}:{metadata['id']}"
            cover = str(metadata.get("cover_url") or "")
            latest_cover = (index.get(key) or {}).get("cover_url")
            if latest_cover and canonical_cover_url(latest_cover) == canonical_cover_url(cover):
                cover = latest_cover
            stat = path.stat()
            entry = {
                "source": metadata["source"], "author": str(metadata.get("author") or ""),
                "id": metadata["id"], "title": effective_title({"title": metadata.get("title"), "text": original}),
                "text": original, "url": str(metadata.get("source_url") or ""),
                "published_at": _published_or_unknown(metadata.get("published_at")),
                "images": images, "local_images": local_images, "manual_image_refs": manual_refs,
                "image_file_hashes": _image_file_hashes(root, local_images),
                "cover_url": cover, "md_path": str(path),
                "updated_at": str(metadata.get("updated_at") or datetime.fromtimestamp(stat.st_mtime, TZ).isoformat()),
                "content_hash": str(metadata.get("content_hash") or ""),
                "md_mtime_ns": stat.st_mtime_ns,
                "md_modified_at": datetime.fromtimestamp(stat.st_mtime, TZ).isoformat(),
            }
            if key not in entries or entry["md_mtime_ns"] > entries[key]["md_mtime_ns"]:
                entries[key] = entry
        except (ArchiveError, OSError, ValueError, TypeError, UnicodeError):
            LOGGER.warning("Skipped an unreadable or unregistered archive document: %s", path.name)
    return sorted(entries.values(), key=lambda item: (item["published_at"], item["source"], item["id"]), reverse=True)
