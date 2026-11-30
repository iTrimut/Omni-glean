"""CLI output remains usable on legacy consoles without changing their encoding."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
MONITOR = REPO / 'implementation' / 'monitor'


def invoke(script, *args, encoding='ascii'):
    env = dict(os.environ, PYTHONIOENCODING=encoding+':strict', PYTHONUTF8='0')
    return subprocess.run([sys.executable, '-B', str(script), *map(str, args)],
                          cwd=REPO, env=env, capture_output=True, text=True,
                          encoding=encoding, errors='strict', timeout=90)


class CliEncodingTests(unittest.TestCase):
    def test_published_cli_help_works_with_ascii_stdout_and_stderr(self):
        for script in (REPO/'tools/install.py', REPO/'tools/build_release.py',
                       MONITOR/'maintain.py', MONITOR/'targets.py',
                       MONITOR/'multi_monitor.py', MONITOR/'xtuis.py'):
            with self.subTest(script=script.name):
                result = invoke(script, '--help')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('usage:', result.stdout.lower())
                self.assertNotIn('UnicodeEncodeError', result.stderr)

    def test_target_json_survives_ascii_and_utf8_including_non_bmp_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)/'targets.json'
            config.write_text(json.dumps([{'platform':'douyin','account_id':'synthetic',
                                           'name':'示例😀'}], ensure_ascii=False), encoding='utf-8')
            for encoding in ('ascii','utf-8'):
                with self.subTest(encoding=encoding):
                    result = invoke(MONITOR/'targets.py', '--file', config, 'list', encoding=encoding)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)['targets'][0]['name'], '示例😀')
                    if encoding == 'utf-8':
                        self.assertIn('示例😀', result.stdout)

    def test_installed_author_status_json_is_valid_under_ascii(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            if os.name == 'nt':
                sys.path.insert(0, str(MONITOR))
                try:
                    from secure_cookie_storage import prepare_private_directory
                    prepare_private_directory(root)
                finally:
                    sys.path.remove(str(MONITOR))
            state = root/'state'; state.mkdir(mode=0o700)
            if os.name == 'nt':
                prepare_private_directory(state)
            for name in ('maintain.py','targets.py','platform_support.py','secure_cookie_storage.py','setup_support.py','douyin_access.py'):
                shutil.copy2(MONITOR/name, root/name)
            config = root/'targets.json'
            config.write_text(json.dumps([{'platform':'douyin','account_id':'synthetic','name':'示例😀'}],
                                         ensure_ascii=False), encoding='utf-8')
            if os.name != 'nt':
                config.chmod(0o600)
            result = invoke(root/'maintain.py', 'author-status', '--local-details')
            self.assertEqual(result.returncode, 0, result.stderr)
            obj = json.loads(result.stdout)
            self.assertEqual(obj['targets'][0]['name'], '示例😀')
            self.assertEqual(obj['targets'][0]['last_result'], 'pending')

    def test_build_reports_chinese_output_path_without_encoding_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'示例😀.zip'
            result = invoke(REPO/'tools/build_release.py', '--output', output)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(output.is_file())
            self.assertNotIn('UnicodeEncodeError', result.stderr)

    def test_real_failure_remains_nonzero_under_ascii(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/'exists.zip'
            output.write_bytes(b'synthetic-unchanged')
            result = invoke(REPO/'tools/build_release.py', '--output', output)
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr.strip())
            self.assertNotIn('UnicodeEncodeError', result.stderr)
            self.assertEqual(output.read_bytes(), b'synthetic-unchanged')


if __name__ == '__main__':
    unittest.main()
