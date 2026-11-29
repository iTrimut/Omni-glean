#!/usr/bin/env python3
"""Build a reproducible, explicit source-available release ZIP.

This tool never copies an installation, archive, credentials or live state.
It does not run tests or publish anything. Run the isolated tests and conduct
the privacy/licensing review separately before sharing an artifact.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import re
import stat
import sys
import zipfile

REPO = Path(__file__).absolute().parent.parent
TOP = 'multi-author-monitor'
CORE = (
    '.gitignore', '.github/workflows/release-checks.yml',
    'LICENSE', 'README.md', 'SKILL.md', 'THIRD_PARTY_NOTICES.md',
    'LICENSES/Apache-2.0.txt', 'LICENSES/Evil0ctal-NOTICE.txt', 'LICENSES/SCOPE.md',
    'agents/openai.yaml', 'references/quickstart.md', 'tools/install.py',
    'tools/build_release.py', 'tools/windows_smoke.py', 'tests/run_isolated.py', 'tests/test_installer.py',
    'tests/private_acl.py',
    'tests/test_runner_helper_python.py', 'tests/test_build_release.py', 'tests/test_resume_install.py',
    'tests/test_cli_encoding.py', 'tests/test_windows_smoke.py',
)
_FORBIDDEN_DIRS = frozenset(('state', 'runtime', 'vendor', 'node_modules', '.venv',
                             '__pycache__', 'local-yeren-monitor', '.git'))
_FORBIDDEN_NAMES = frozenset(('targets.json', 'collector-settings.json', 'install-settings.json'))
_FORBIDDEN_SUFFIXES = ('.sqlite', '.sqlite3', '.db', '.log', '.pem', '.key', '.p12', '.pfx')


def _checked_file(repo: Path, path: Path) -> tuple[str, Path]:
    """Accept only regular, non-symlink paths inside the release source tree."""
    repo = Path(os.path.abspath(repo))
    path = Path(os.path.abspath(path))
    try:
        relative = path.relative_to(repo)
    except ValueError:
        raise ValueError('A selected file is outside the source tree.') from None
    if not relative.parts or any(part.casefold() in _FORBIDDEN_DIRS for part in relative.parts[:-1]):
        raise ValueError('A selected file is in a prohibited directory.')
    name = relative.name.lower()
    if (name in _FORBIDDEN_NAMES or name.startswith('.env') or name.endswith(_FORBIDDEN_SUFFIXES)
        or name.endswith('_latest.json') or ('cookie' in name and name.endswith(('.txt', '.json')))):
        raise ValueError('A selected file has a prohibited private-data name.')
    posix = relative.as_posix()
    if any(ch in posix for ch in ('\n', '\r', '\\')):
        raise ValueError('A selected path cannot be represented safely in the manifest.')
    # Check the root and every ancestor, rather than following a symlink that
    # happens to point back inside the repository.
    current = repo
    if repo.is_symlink() or not repo.is_dir():
        raise ValueError('The source root is unavailable or is a symbolic link.')
    for component in relative.parts:
        current = current / component
        try:
            info = current.lstat()
        except OSError:
            raise ValueError('A required source file is unavailable.') from None
        if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400):
            raise ValueError('Symbolic links and reparse points are not permitted.')
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('A selected source is not a regular file.')
    return posix, path


def _module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError('A required release module is unavailable.')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def selected_files(repo: Path = REPO) -> dict[str, Path]:
    """Use the installer's actual code list and the isolated runner's tests."""
    repo = Path(os.path.abspath(repo))
    # The repository itself must be a real directory.  Its *ancestors* may
    # contain a legitimate system path alias (macOS /var -> /private/var).
    # Normalize only after checking the root, so code returned by install.py
    # and the checked root use the same spelling without accepting a symlinked
    # repository or symlinks within its selected files.
    try:
        root_info = repo.lstat()
    except OSError:
        raise ValueError('The source root is unavailable.') from None
    if (stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode) or
        getattr(root_info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)):
        raise ValueError('The source root is unavailable or is a symbolic link.')
    repo = repo.resolve(strict=True)
    for name in ('tools/install.py', 'tests/run_isolated.py'):
        _checked_file(repo, repo / name)
    installer = _module('_release_installer', repo / 'tools/install.py')
    tests = _module('_release_tests', repo / 'tests/run_isolated.py')
    modules = getattr(tests, 'MODULES', None)
    if (not isinstance(modules, list) or not modules or
        any(not isinstance(value, str) or not re.fullmatch(r'test_[a-z0-9_]+', value) for value in modules) or
        len(set(modules)) != len(modules)):
        raise ValueError('The isolated test module list is invalid.')
    inputs = [repo / name for name in CORE]
    inputs.extend(Path(path) for path in installer.source_files())
    inputs.extend(repo / 'implementation' / 'monitor' / (name + '.py') for name in modules)
    files: dict[str, Path] = {}
    for path in inputs:
        name, checked = _checked_file(repo, path)
        if name in files:
            raise ValueError('The release selection contains a duplicate path.')
        files[name] = checked
    return files


def archive_bytes(repo: Path = REPO) -> tuple[bytes, int]:
    files = selected_files(repo)
    # Read once so the manifest and ZIP always describe the same bytes.
    payload = {name: path.read_bytes() for name, path in files.items()}
    manifest = ''.join(f'{hashlib.sha256(payload[name]).hexdigest()}  {name}\n'
                       for name in sorted(payload)).encode('utf-8')
    payload['SHA256SUMS'] = manifest
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name in sorted(payload):
            item = zipfile.ZipInfo(f'{TOP}/{name}', date_time=(1980, 1, 1, 0, 0, 0))
            item.create_system = 3
            item.external_attr = 0o100644 << 16
            item.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(item, payload[name], compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return output.getvalue(), len(files)


def main(argv=None) -> int:
    # Preserve the console encoding and escape unsupported characters instead
    # of failing after an otherwise successful package build.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, 'reconfigure', None)
        if callable(reconfigure):
            try:
                reconfigure(errors='backslashreplace')
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True,
                        help='New ZIP path; existing files are never overwritten.')
    args = parser.parse_args(argv)
    try:
        data, count = archive_bytes()
        # Exclusive creation also rejects an existing link to another file.
        with args.output.open('xb') as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        print(f'文件数：{count}（另含 SHA256SUMS）')
        print(f'SHA-256：{hashlib.sha256(data).hexdigest()}')
        print(f'压缩包：{args.output}')
        return 0
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        print(f'构建失败：{type(exc).__name__}；未覆盖已有文件。', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
