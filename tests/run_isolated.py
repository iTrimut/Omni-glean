"""Run the packaged offline test suite in a temporary, isolated environment."""

from pathlib import Path
import os
import subprocess
import sys
import tempfile


MODULES = [
    'test_targets', 'test_author_status', 'test_multi_author_collectors', 'test_multi_monitor',
    'test_multi_pagination', 'test_douyin_login', 'test_secure_cookie_storage', 'test_maintain', 'test_maintain_xtuis', 'test_conflict_recovery',
    'test_douyin_signer_apache', 'test_today_policy', 'test_xtuis',
    'test_unknown_publication', 'test_single_archive', 'test_setup_web',
    'test_dashboard_policy', 'test_change_tracking', 'test_platform_support',
    'test_evidence_health', 'test_collector_portability', 'test_archive_md',
    'test_export_html',
]


def main():
    repo = Path(__file__).resolve().parent.parent
    monitor = repo / 'implementation' / 'monitor'
    with tempfile.TemporaryDirectory(prefix='multi-author-test-') as temporary:
        work = Path(temporary)
        home = work / 'home'
        tmp = work / 'tmp'
        home.mkdir()
        tmp.mkdir()
        environment = {
            'HOME': str(home), 'USERPROFILE': str(home),
            'APPDATA': str(home / 'AppData' / 'Roaming'),
            'LOCALAPPDATA': str(home / 'AppData' / 'Local'),
            'TEMP': str(tmp), 'TMP': str(tmp), 'TMPDIR': str(tmp),
            'PATH': os.environ.get('PATH', os.defpath),
            'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONUTF8': '1',
            'PIP_CONFIG_FILE': os.devnull, 'PIP_NO_INPUT': '1', 'PIP_NO_CACHE_DIR': '1',
        }
        # Windows process creation needs the operating system locations. These
        # variables do not carry user credentials or select a browser profile.
        for key in ('SystemRoot', 'WINDIR', 'COMSPEC', 'PATHEXT'):
            if key in os.environ:
                environment[key] = os.environ[key]
        virtualenv = work / 'venv'
        subprocess.run([sys.executable, '-I', '-m', 'venv', str(virtualenv)],
                       cwd=repo, env=environment, check=True)
        python = virtualenv / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        subprocess.run([str(python), '-m', 'pip', 'install', '-r', str(monitor / 'requirements.txt')],
                       cwd=repo, env=environment, check=True)
        subprocess.run([str(python), '-B', '-m', 'unittest', 'discover', '-s', 'tests',
                        '-p', 'test_*.py', '-q'], cwd=repo, env=environment, check=True)
        subprocess.run([str(python), '-B', '-m', 'unittest', '-q', *MODULES],
                       cwd=monitor, env=environment, check=True)


if __name__ == '__main__':
    main()
