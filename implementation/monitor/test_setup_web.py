import http.client
import json
import shutil
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

from setup_web import LoopbackServer, MAX_BODY, load_writer
from platform_support import is_private_file


class SetupWebTests(unittest.TestCase):
    def setUp(self):
        self.saved = []
        self.server = LoopbackServer(self.saved.append, 30)
        self.thread = threading.Thread(target=self.server.serve_until_done, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.deadline = 0
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())

    def request(self, method, path=None, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        conn.request(method, path or '/' + self.server.path_token, body=body, headers=headers or {})
        response = conn.getresponse()
        result = response.status, dict(response.getheaders()), response.read().decode('utf-8')
        conn.close()
        return result

    def body(self, csrf=None):
        return urllib.parse.urlencode({'csrf': self.server.csrf if csrf is None else csrf,
                                       'token': 'synthetic-token'})

    def headers(self, origin=None):
        return {'Origin': origin or self.server.origin, 'Content-Type': 'application/x-www-form-urlencoded'}

    def test_form_and_successful_submission(self):
        status, headers, body = self.request('GET')
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store, max-age=0')
        self.assertEqual(headers['Referrer-Policy'], 'origin')
        self.assertIn('type="password"', body)
        status, _, body = self.request('POST', body=self.body(), headers=self.headers())
        self.assertEqual(status, 200)
        self.assertNotIn('synthetic-token', body)
        self.assertEqual(self.saved, ['synthetic-token'])
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())

    def test_rejects_cross_site_bad_host_csrf_and_large_body(self):
        self.assertEqual(self.request('POST', body=self.body(), headers=self.headers('https://attacker.example'))[0], 403)
        self.assertEqual(self.request('POST', body=self.body(), headers=self.headers('null'))[0], 403)
        self.assertEqual(self.request('POST', body=self.body('wrong'), headers=self.headers())[0], 400)
        self.assertEqual(self.request('POST', body=self.body(), headers={'Host': 'attacker.example', **self.headers()})[0], 403)
        self.assertEqual(self.request('POST', body='a' * (MAX_BODY + 1), headers=self.headers())[0], 413)
        self.assertEqual(self.request('POST', body=self.body(), headers={'Content-Type': 'application/x-www-form-urlencoded'})[0], 403)
        self.assertEqual(self.request('GET', path='/wrong')[0], 404)
        self.assertEqual(self.request('POST', body=self.body() + '&token=other', headers=self.headers())[0], 400)
        self.assertEqual(self.saved, [])

    def test_write_failure_does_not_disclose_or_stop(self):
        def fail(token):
            raise RuntimeError(token)
        self.server.writer = fail
        status, _, body = self.request('POST', body=self.body(), headers=self.headers())
        self.assertEqual(status, 500)
        self.assertNotIn('synthetic-token', body)
        self.assertTrue(self.thread.is_alive())

    def test_writer_uses_private_permissions_in_temporary_directory(self):
        source = Path(__file__).resolve().parent
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('setup_support.py', 'platform_support.py'):
                shutil.copyfile(source / name, root / name)
            load_writer(root)('synthetic-token')
            target = root / 'runtime/xtuis.json'
            self.assertEqual(json.loads(target.read_text()), {'token': 'synthetic-token'})
            self.assertTrue(is_private_file(target))


if __name__ == '__main__':
    unittest.main()
