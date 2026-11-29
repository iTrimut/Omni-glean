"""Isolated Windows pythonw helper-path check; no real task or subprocess."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("runner_helper_installer", REPO / "tools/install.py")
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)

HARNESS = r'''
import json,runpy,sys,types
fake_subprocess=types.ModuleType('subprocess')
def fake_run(command, **kwargs):
    print(json.dumps({'command_python':command[0], 'helper_python':kwargs['env']['LOCAL_MONITOR_PYTHON_PATH']}))
    return types.SimpleNamespace(returncode=0)
fake_subprocess.run=fake_run
sys.modules['subprocess']=fake_subprocess
fake_support=types.ModuleType('platform_support')
fake_support.is_private_file=lambda path: True
fake_support.prepare_private_output=lambda path,fd=None: None
sys.modules['platform_support']=fake_support
sys.platform=sys.argv[2]
sys.executable=sys.argv[3]
try: runpy.run_path(sys.argv[1],run_name='__main__')
except SystemExit as exc: raise SystemExit(exc.code)
'''


class RunnerHelperPythonTests(unittest.TestCase):
    def test_login_diagnostic_exposes_only_allowlisted_fields(self):
        raw = ('synthetic-secret should not appear\nYEREN_LOGIN_STATUS ' +
               json.dumps({'stage':'navigation','kind':'TimeoutError','cleanup_failed':False,
                           'detail':'synthetic-secret'}))
        result = install._sanitized_login_diagnostic(raw)
        self.assertEqual(result, ' (stage=navigation, kind=TimeoutError, cleanup_failed=false)')
        self.assertNotIn('synthetic-secret', result)
        forged = 'YEREN_LOGIN_STATUS ' + json.dumps({'stage':['synthetic-secret'],
                                                     'kind':'synthetic-secret'})
        self.assertEqual(install._sanitized_login_diagnostic(forged),
                         ' (stage=unknown, kind=Error, cleanup_failed=false)')
        self.assertEqual(install._sanitized_login_diagnostic('synthetic-secret'), '')

    def run_runner(self, platform, *, windowless, console_exists):
        with tempfile.TemporaryDirectory(prefix="runner-helper-") as tmp:
            root = Path(tmp)
            (root / "collector-settings.json").write_text(json.dumps({"archive_dir":str(root/"archive"), "channel":"none"}))
            (root / "state").mkdir()
            runner = root / "run_collector.py"
            runner.write_text(install.RUNNER, encoding="utf-8")
            interpreter = root / ("pythonw.exe" if windowless else "python")
            interpreter.touch()
            console = root / "python.exe"
            if console_exists:
                console.touch()
            env = {"HOME":tmp,"PATH":os.environ.get("PATH", "/usr/bin:/bin"),"PYTHONDONTWRITEBYTECODE":"1"}
            result = subprocess.run([sys.executable,"-B","-c",HARNESS,str(runner),platform,str(interpreter)],
                                    cwd=root,env=env,text=True,capture_output=True,timeout=10)
            return result, str(interpreter), str(console)

    def test_windows_pythonw_uses_sibling_python_for_stdio_helpers(self):
        result, interpreter, console = self.run_runner("win32",windowless=True,console_exists=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"command_python":interpreter,"helper_python":console})

    def test_windows_missing_console_python_fails_before_starting_collector(self):
        result, _, _ = self.run_runner("win32",windowless=True,console_exists=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("console Python is unavailable", result.stderr)

    def test_non_windows_keeps_running_interpreter(self):
        result, interpreter, _ = self.run_runner("darwin",windowless=False,console_exists=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"command_python":interpreter,"helper_python":interpreter})

    def test_broken_channel_runs_local_collection_but_never_loads_push(self):
        """Exercise the real installed launcher and collector without network."""
        for channel in ('synthetic-secret', None):
            with self.subTest(channel_present=channel is not None), tempfile.TemporaryDirectory(prefix='runner-channel-') as tmp:
                root=Path(tmp); target=root/'install'; archive=root/'archive'
                install.prepare_files(target,archive,[{'platform':'douyin','account_id':'synthetic'}],
                                      install.source_files(),channel='none',auto_refresh_ths=False)
                settings=target/'collector-settings.json'
                config=json.loads(settings.read_text(encoding='utf-8'))
                if channel is None: config.pop('channel')
                else: config['channel']=channel
                settings.write_text(json.dumps(config),encoding='utf-8')
                # The synthetic collector produces a real archive record;
                # importing the fake transport would indicate a safety failure.
                (target/'douyin_fetch.py').write_text('''\ndef fetch_page(*, target, cursor=None):\n    return {"records":[{"source":"douyin","target_id":"synthetic","id":"syntheticpost","author":"synthetic","text":"synthetic content","published_at":"2026-11-25T10:00:00+08:00","images":[]}],"continuity":"complete","complete":True,"next_cursor":None}\n''',encoding='utf-8')
                (target/'xtuis.py').write_text('raise RuntimeError("push must not load")\n',encoding='utf-8')
                env=dict(os.environ,HOME=str(root),PYTHONDONTWRITEBYTECODE='1')
                result=subprocess.run([sys.executable,'-B',str(target/'run_collector.py')],
                                      cwd=target,env=env,text=True,capture_output=True,timeout=30)
                self.assertEqual(result.returncode,1, result.stderr)
                report=json.loads((target/'state/logs/collector.log').read_text(encoding='utf-8'))
                self.assertTrue(report['targets'][0]['ok'])
                self.assertEqual(report['push'],{'state':'error','error_kind':'InvalidChannelConfiguration'})
                self.assertTrue(list(archive.glob('*.md')))
                self.assertNotIn('synthetic-secret', result.stdout+result.stderr+
                                 (target/'state/logs/collector.log').read_text(encoding='utf-8'))

    def test_unreadable_settings_do_not_guess_an_archive_or_reveal_contents(self):
        with tempfile.TemporaryDirectory(prefix='runner-settings-') as tmp:
            root=Path(tmp); target=root/'install'; archive=root/'archive'
            install.prepare_files(target,archive,[{'platform':'douyin','account_id':'synthetic'}],
                                  install.source_files(),channel='none',auto_refresh_ths=False)
            (target/'collector-settings.json').write_text('{"synthetic-secret":',encoding='utf-8')
            env=dict(os.environ,HOME=str(root),PYTHONDONTWRITEBYTECODE='1')
            result=subprocess.run([sys.executable,'-B',str(target/'run_collector.py')],
                                  cwd=target,env=env,text=True,capture_output=True,timeout=30)
            self.assertNotEqual(result.returncode,0)
            self.assertFalse(archive.exists())
            self.assertFalse((target/'state/logs/collector.log').exists())
            self.assertNotIn('synthetic-secret',result.stdout+result.stderr)


if __name__ == "__main__":
    unittest.main()
