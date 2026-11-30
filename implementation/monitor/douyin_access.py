"""Shared access restrictions for all authors using one local Douyin session."""
from __future__ import annotations

import json
import math
import re
import stat
import time
from dataclasses import asdict, dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path

from setup_support import private_write


class DouyinFetchError(RuntimeError):
    """A failed request cannot establish an empty or complete feed."""


class DouyinVerificationRequired(DouyinFetchError):
    pass


class DouyinRateLimited(DouyinFetchError):
    pass


class DouyinSessionUnavailable(DouyinFetchError):
    pass


class DouyinNetworkError(DouyinFetchError):
    pass


class DouyinResponseError(DouyinFetchError):
    pass


# Largest representable UTC date. A longer directive must never trigger an
# early retry simply because the local date parser cannot represent it.
MAX_DEADLINE = 253402300799


def retry_deadline(header: str | None, now: float) -> int:
    value = (header or '').strip()
    if re.fullmatch(r'[0-9]+', value):
        digits = value.lstrip('0')
        if len(digits) > 12:
            return MAX_DEADLINE
        return min(MAX_DEADLINE, math.ceil(now) + max(1, int(digits or '0')))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return min(MAX_DEADLINE, max(math.ceil(now) + 1, math.ceil(date.timestamp())))
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    return math.ceil(now) + 900


@dataclass(frozen=True)
class AccessState:
    # The current login directory name binds confirmation to the latest login
    # attempt. It is stored in private state and never included in diagnostics.
    manual: str = ''
    retry_at: int = 0

    @classmethod
    def load(cls, cookie: Path) -> AccessState:
        path = cookie.with_name(cookie.name + '.access.json')
        try:
            info = path.lstat()
        except FileNotFoundError:
            return cls()
        if (not stat.S_ISREG(info.st_mode) or
                getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
            raise ValueError('Unsafe Douyin access state.')
        with path.open(encoding='utf-8') as stream:
            raw = stream.read(1025)
        if len(raw) <= 1024:
            value = json.loads(raw)
            if isinstance(value, dict) and set(value) == {'manual', 'retry_at'}:
                manual, retry_at = value['manual'], value['retry_at']
                if (isinstance(manual, str) and
                        (manual in ('', 'verification_required', 'request_pending') or
                         re.fullmatch(r'\.douyin-login-[A-Za-z0-9_-]+', manual)) and
                        type(retry_at) is int and 0 <= retry_at <= MAX_DEADLINE):
                    return cls(manual, retry_at)
        raise ValueError('Invalid Douyin access state.')

    def save(self, cookie: Path) -> None:
        # Only writers holding the corresponding cookie lock call save().
        private_write(cookie.with_name(cookie.name + '.access.json'), json.dumps(asdict(self)))

    def check(self) -> None:
        if self.manual:
            raise DouyinVerificationRequired('Douyin collection paused pending user verification.')
        if self.retry_at > time.time():
            raise DouyinRateLimited('Douyin collection paused until its retry deadline.')
