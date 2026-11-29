"""Platform probes for tests that depend on private temporary directories.

The installer refuses to continue when it cannot confirm that a private
directory really is private — correct behaviour, and it is exactly what these
tests exercise. POSIX ``mkdtemp`` creates an 0700 directory, so the tests can
build their fixtures there directly. A Windows temp directory inherits
``Administrators``/``Users`` ACEs instead, so those particular tests cannot
run as written and are skipped there rather than turned into false passes.
"""
from functools import lru_cache
import sys
import tempfile
from pathlib import Path

_MONITOR = Path(__file__).resolve().parents[1] / 'implementation' / 'monitor'
if str(_MONITOR) not in sys.path:
    sys.path.insert(0, str(_MONITOR))

import platform_support  # noqa: E402


@lru_cache(maxsize=1)
def tempdir_is_private() -> bool:
    """True when ``mkdtemp`` already returns a directory this OS calls private."""
    try:
        with tempfile.TemporaryDirectory(prefix='private-temp-probe-') as temporary:
            path = Path(temporary)
            if sys.platform == 'win32':
                return platform_support._windows_acl_is_private(path)
            return not bool(path.lstat().st_mode & 0o077)
    except (OSError, ValueError):
        return False


if __name__ == '__main__':
    print('temporary directories are private:', tempdir_is_private())
