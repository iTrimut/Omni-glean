"""Offline portability checks: no browser launch, installation, or real cookies."""
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import douyin_fetch
import ths_fetch

ROOT = Path(__file__).resolve().parent
NODE = shutil.which("node") or shutil.which("node.exe")
FEED = {"status_code": 0, "data": {"contents": [{"info": {
    "id": "123", "ctime": 1794185705000, "jump_url": "https://t.10jqka.com.cn/post/123"},
    "abstract": {"content": "原文不变"}, "image": {"urls": []}}]}}
TARGET = {"platform":"tonghuashun", "account_id":"synthetic-target"}


def response():
    result = io.BytesIO(json.dumps(FEED).encode())
    return result


class PythonPortabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.patches = [patch.dict(os.environ, {}, clear=True)]
        for module in (ths_fetch, douyin_fetch):
            self.patches.append(patch.object(module, "ROOT", self.root))
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def _write(self, path, text="v=synthetic-test-value"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_both_collectors_choose_explicit_then_runtime_only(self):
        for module, name, variable in [(ths_fetch, "ths", "LOCAL_MONITOR_THS_COOKIE_FILE"),
                                       (douyin_fetch, "douyin", "LOCAL_MONITOR_DOUYIN_COOKIE_FILE")]:
            runtime = self.root / "state" / f"{name}_cookie.txt"
            self.assertEqual(module.cookie_file_path(), runtime)
            self._write(runtime)
            self.assertEqual(module.cookie_file_path(), runtime)
            explicit = self.root / f"explicit-{name}.txt"
            with patch.dict(os.environ, {variable: str(explicit)}):
                self.assertEqual(module.cookie_file_path(), explicit)

    def test_custom_state_directory_matches_runtime_layout(self):
        state = self.root / "a new installation"
        with patch.dict(os.environ, {"LOCAL_CONTENT_MONITOR_STATE_DIR": str(state)}):
            self.assertEqual(ths_fetch.cookie_file_path(), state / "ths_cookie.txt")
            self.assertEqual(douyin_fetch.cookie_file_path(), state / "douyin_cookie.txt")

    def test_missing_ths_cookie_initializes_once_before_first_http_request(self):
        opener = SimpleNamespace(open=lambda *args, **kwargs: response())
        with patch.dict(os.environ, {"LOCAL_MONITOR_THS_BROWSER_REFRESH": "1"}), patch.object(ths_fetch, "_renew_anonymous_cookie", side_effect=lambda **kw: self._write(self.root / "state/ths_cookie.txt")) as renew, patch.object(ths_fetch.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(ths_fetch.fetch_posts(target=TARGET)[0]["text"], "原文不变")
            renew.assert_called_once()

    def test_missing_explicit_cookie_initializes_at_the_configured_path(self):
        explicit = self.root / "private/custom-ths.txt"
        opener = SimpleNamespace(open=lambda *args, **kwargs: response())
        with patch.dict(os.environ, {"LOCAL_MONITOR_THS_BROWSER_REFRESH": "1", "LOCAL_MONITOR_THS_COOKIE_FILE": str(explicit)}), patch.object(ths_fetch, "_renew_anonymous_cookie", side_effect=lambda **kw: self._write(explicit)) as renew, patch.object(ths_fetch.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(ths_fetch.fetch_posts(target=TARGET)[0]["id"], "123")
            renew.assert_called_once()
        self.assertFalse((self.root / "state/ths_cookie.txt").exists())

    def test_missing_cookie_without_opt_in_never_launches_a_browser(self):
        with patch.object(ths_fetch, "_renew_anonymous_cookie") as renew, patch.object(ths_fetch.urllib.request, "build_opener") as network:
            with self.assertRaises(ths_fetch.FetchError):
                ths_fetch.fetch_posts(target=TARGET)
            renew.assert_not_called()
            network.assert_not_called()

    def test_initialization_that_does_not_create_a_cookie_does_not_loop(self):
        with patch.dict(os.environ, {"LOCAL_MONITOR_THS_BROWSER_REFRESH": "1"}), patch.object(ths_fetch, "_renew_anonymous_cookie") as renew:
            with self.assertRaises(ths_fetch.FetchError):
                ths_fetch.fetch_posts(target=TARGET)
            renew.assert_called_once()

    def test_http_auth_failure_renews_once_and_preserves_pagination_payload(self):
        self._write(self.root / "state/ths_cookie.txt")
        calls = []
        errors = []

        def open_request(request, **kwargs):
            calls.append(json.loads(request.data))
            if len(calls) == 1:
                error = urllib.error.HTTPError(ths_fetch.ENDPOINT, 403, "Forbidden", {}, io.BytesIO(b''))
                errors.append(error)
                raise error
            return response()

        opener = SimpleNamespace(open=open_request)
        with patch.dict(os.environ, {"LOCAL_MONITOR_THS_BROWSER_REFRESH": "1"}), patch.object(ths_fetch, "_renew_anonymous_cookie") as renew, patch.object(ths_fetch.urllib.request, "build_opener", return_value=opener):
            self.assertEqual(ths_fetch._fetch_page(123, target=TARGET)["status_code"], 0)
            renew.assert_called_once()
        self.assertEqual(calls, [{"user_code": TARGET["account_id"], "end_time": 123}] * 2)
        self.assertTrue(errors[0].closed)

    def test_http_failure_without_retry_closes_response(self):
        self._write(self.root / "state/ths_cookie.txt")
        error = urllib.error.HTTPError(ths_fetch.ENDPOINT, 500, "Error", {}, io.BytesIO(b''))
        def fail(*_args, **_kwargs):
            raise error
        with patch.object(ths_fetch.urllib.request, "build_opener", return_value=SimpleNamespace(open=fail)):
            with self.assertRaises(ths_fetch.FetchError):
                ths_fetch._fetch_page(0, target=TARGET)
        self.assertTrue(error.closed)

    def test_node_path_override_and_windows_path_discovery(self):
        for module in (ths_fetch, douyin_fetch):
            with patch.dict(os.environ, {"LOCAL_MONITOR_NODE_PATH": "custom-node"}), patch.object(module.shutil, "which", return_value="C:\\Node\\node.exe"):
                self.assertEqual(module._node_executable(), "C:\\Node\\node.exe")
            with patch.object(module.shutil, "which", side_effect=lambda name: "C:\\Node\\node.exe" if name == "node.exe" else None):
                self.assertEqual(module._node_executable(), "C:\\Node\\node.exe")

    def test_renewal_uses_resolved_node_and_captures_output(self):
        with patch.object(ths_fetch, "_node_executable", return_value="custom-node"), patch.object(ths_fetch.subprocess, "run") as run:
            ths_fetch._renew_anonymous_cookie(target=TARGET)
        self.assertEqual(run.call_args.args[0], ["custom-node", str(self.root / "refresh_ths_cookie.cjs")])
        self.assertTrue(run.call_args.kwargs["capture_output"])


@unittest.skipUnless(NODE, "Node is needed to test the portable JS path helpers")
class JavaScriptPortabilityTests(unittest.TestCase):
    def js(self, code, payload):
        wrapper = "const h=require(process.argv[1]); const input=JSON.parse(process.argv[2]); " + code
        result = subprocess.run([NODE, "-e", wrapper, str(ROOT / "refresh_ths_cookie.cjs"), json.dumps(payload)], capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    @unittest.skipIf(os.name == 'nt', 'Darwin paths require the native POSIX path implementation.')
    def test_mac_user_applications_browser_is_discovered(self):
        target = "/Users/new/Applications/Chromium.app/Contents/MacOS/Chromium"
        result = self.js("process.stdout.write(JSON.stringify(h.findChromeExecutable({env:{},platform:'darwin',home:'/Users/new',isExecutable:p=>p===input.target})));", {"target": target})
        self.assertEqual(result, target)

    def test_windows_chrome_and_edge_common_locations(self):
        bases = {"ProgramFiles": "C:\\Program Files", "ProgramFiles(x86)": "C:\\Program Files (x86)", "LOCALAPPDATA": "C:\\Users\\new\\AppData\\Local"}
        for target in ["C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
                       "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
                       "C:\\Users\\new\\AppData\\Local\\Google\\Chrome\\Application\\chrome.exe"]:
            result = self.js("process.stdout.write(JSON.stringify(h.findChromeExecutable({env:input.env,platform:'win32',home:'C:\\\\Users\\\\new',isExecutable:p=>p===input.target})));", {"env": bases, "target": target})
            self.assertEqual(result, target)

    def test_explicit_chrome_path_overrides_discovery_and_invalid_path_fails(self):
        target = "C:\\Custom Browser\\chrome.exe"
        result = self.js("process.stdout.write(JSON.stringify(h.findChromeExecutable({env:{LOCAL_MONITOR_CHROME_PATH:input.target},platform:'win32',isExecutable:p=>p===input.target})));", {"target": target})
        self.assertEqual(result, target)
        result = self.js("try{h.findChromeExecutable({env:{LOCAL_MONITOR_CHROME_PATH:input.target},platform:'win32',isExecutable:()=>false});}catch(e){process.stdout.write(JSON.stringify({failed:true,message:e.message}));}", {"target": target})
        self.assertTrue(result["failed"])
        result = self.js("process.stdout.write(JSON.stringify(h.findChromeExecutable({env:{LOCAL_MONITOR_CHROME_PATH:'~\\\\Custom\\\\chrome.exe'},platform:'win32',home:'C:\\\\Users\\\\new',isExecutable:()=>true})));", {})
        self.assertEqual(result, "C:\\Users\\new\\Custom\\chrome.exe")

    def test_javascript_cookie_path_honors_explicit_and_state_environment(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            result = self.js("process.stdout.write(JSON.stringify([h.cookieFilePath({env:{LOCAL_MONITOR_THS_COOKIE_FILE:'~/private/ths.txt'},home:input.home}),h.cookieFilePath({env:{LOCAL_CONTENT_MONITOR_STATE_DIR:input.state}})]));", {"home":str(home), "state":str(home / "state")})
            self.assertEqual(result, [str(home / "private" / "ths.txt"), str(home / "state" / "ths_cookie.txt")])

    def test_project_puppeteer_required_and_pin_is_enforced(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            project, home = base / "project", base / "home"
            local = project / "node_modules/puppeteer-core/package.json"
            legacy = home / ".local/share/ths_probe/cdp/node_modules/puppeteer-core/package.json"
            for item in (local, legacy):
                item.parent.mkdir(parents=True)
                item.write_text(json.dumps({"version": "23.11.1"}))
            code = "process.stdout.write(JSON.stringify(h.loadPuppeteer({projectDir:input.project,home:input.home,requireModule:p=>p})));"
            payload = {"project": str(project), "home": str(home)}
            self.assertEqual(self.js(code, payload), str(local.parent))
            local.unlink()
            result = self.js("try{h.loadPuppeteer({projectDir:input.project,home:input.home,requireModule:p=>p});}catch(e){process.stdout.write(JSON.stringify({failed:true}));}", payload)
            self.assertTrue(result["failed"])
            local.write_text(json.dumps({"version": "99.0.0"}))
            result = self.js("try{h.loadPuppeteer({projectDir:input.project,home:input.home,requireModule:p=>p});}catch(e){process.stdout.write(JSON.stringify({failed:true}));}", payload)
            self.assertTrue(result["failed"])

    def test_manifest_and_lock_pin_the_project_dependency_without_local_paths(self):
        manifest = json.loads((ROOT / "package.json").read_text())
        lock = json.loads((ROOT / "package-lock.json").read_text())
        self.assertEqual(manifest["dependencies"], {"puppeteer-core": "23.11.1"})
        self.assertEqual(lock["packages"][""]["dependencies"], manifest["dependencies"])
        self.assertEqual(lock["packages"]["node_modules/puppeteer-core"]["version"], "23.11.1")
        self.assertTrue(all(not value.get("resolved") or value["resolved"].startswith("https://registry.npmjs.org/") for value in lock["packages"].values()))


if __name__ == "__main__":
    unittest.main()
