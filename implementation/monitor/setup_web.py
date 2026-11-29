#!/usr/bin/env python3
"""Temporarily configure the local Xtuis sender through a loopback-only form."""
from __future__ import annotations

import argparse
import html
import importlib.util
import json
import re
import secrets
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MAX_BODY = 8192
TOKEN = re.compile(r'[A-Za-z0-9_-]{4,160}\Z')


def load_writer(root: Path):
    support = root / 'setup_support.py'
    if not support.is_file():
        raise ValueError('本机监控的安全配置组件不存在。')
    sys.path.insert(0, str(root))
    spec = importlib.util.spec_from_file_location('_xtuis_setup_support', support)
    if spec is None or spec.loader is None:
        raise ValueError('本机监控的安全配置组件不可用。')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, 'private_write', None)):
        raise ValueError('本机监控缺少安全配置写入器。')

    def write(token: str):
        module.private_write(root / 'runtime' / 'xtuis.json', json.dumps({'token': token}, ensure_ascii=False))

    return write


class LoopbackServer(HTTPServer):
    allow_reuse_address = False

    def __init__(self, writer, timeout_seconds=600):
        super().__init__(('127.0.0.1', 0), Handler)
        self.writer = writer
        self.path_token = secrets.token_urlsafe(32)
        self.csrf = secrets.token_urlsafe(32)
        self.deadline = time.monotonic() + timeout_seconds
        self.saved = False
        self.timeout = 1

    @property
    def origin(self):
        return f'http://127.0.0.1:{self.server_port}'

    @property
    def url(self):
        return f'{self.origin}/{self.path_token}'

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(5)
        return request, address

    def handle_error(self, request, client_address):
        pass

    def serve_until_done(self):
        try:
            while not self.saved and time.monotonic() < self.deadline:
                self.handle_request()
        finally:
            self.server_close()


class Handler(BaseHTTPRequestHandler):
    server: LoopbackServer

    def log_message(self, *args):
        pass

    def _respond(self, status, content):
        data = content.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store, max-age=0')
        self.send_header('Pragma', 'no-cache')
        # Chromium sends Origin: null on form submissions under no-referrer.
        self.send_header('Referrer-Policy', 'origin')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _valid_request(self):
        return (self.headers.get_all('Host', []) == [f'127.0.0.1:{self.server.server_port}']
                and self.path == '/' + self.server.path_token and not self.server.saved
                and time.monotonic() < self.server.deadline)

    def do_GET(self):
        origin = self.headers.get('Origin')
        if not self._valid_request() or (origin is not None and origin != self.server.origin):
            self._respond(404, '页面不存在或已失效。')
            return
        csrf = html.escape(self.server.csrf, quote=True)
        path = html.escape(self.server.path_token, quote=True)
        self._respond(200, f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>虾推啥本机配置</title>
<style>body{{font:16px system-ui;max-width:40em;margin:3em auto;padding:0 1em;line-height:1.6}}label{{display:block;margin-top:1em}}input{{box-sizing:border-box;width:100%;padding:.7em}}button{{margin-top:1.5em;padding:.7em 1.5em}}</style></head><body>
<h1>虾推啥本机配置</h1><p>请填写公众号提供的 Token。输入内容只提交到本机监控程序，不显示在页面上；请不要粘贴到聊天中。</p>
<form method="post" action="/{path}" autocomplete="off"><input type="hidden" name="csrf" value="{csrf}">
<label>虾推啥 Token<input type="password" name="token" required autocomplete="off" spellcheck="false" maxlength="160"></label>
<button type="submit">保存到本机</button></form><p>保存后本页面自动失效。</p></body></html>''')

    def do_POST(self):
        if not self._valid_request() or self.headers.get_all('Origin', []) != [self.server.origin]:
            self._respond(403, '请求来源不允许或页面已失效。')
            return
        if (self.headers.get('Transfer-Encoding') is not None
                or self.headers.get_content_type() != 'application/x-www-form-urlencoded'):
            self._respond(400, '请求格式不正确。')
            return
        lengths = self.headers.get_all('Content-Length', [])
        if len(lengths) != 1 or not lengths[0].isdigit() or not 0 < int(lengths[0]) <= MAX_BODY:
            self._respond(413, '请求大小不正确。')
            return
        try:
            raw = self.rfile.read(int(lengths[0]))
            if len(raw) != int(lengths[0]):
                raise ValueError('incomplete request')
            fields = urllib.parse.parse_qs(raw.decode('utf-8'), keep_blank_values=True,
                                           strict_parsing=True, max_num_fields=2)
            if set(fields) != {'csrf', 'token'} or any(len(value) != 1 for value in fields.values()):
                raise ValueError('invalid fields')
            csrf, token = fields['csrf'][0], fields['token'][0]
            if not secrets.compare_digest(csrf, self.server.csrf) or not TOKEN.fullmatch(token):
                raise ValueError('invalid form')
        except (UnicodeError, ValueError, OSError):
            self._respond(400, '提交内容无效，请检查 Token 后重试。')
            return
        try:
            self.server.writer(token)
        except Exception:
            self._respond(500, '无法保存配置，请检查本机目录权限。')
            return
        self.server.saved = True
        self._respond(200, '<!doctype html><meta charset="utf-8"><title>已保存</title><h1>已保存到本机</h1><p>配置页面已关闭，可以返回 Codex。</p>')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--timeout', type=int, default=600)
    args = parser.parse_args()
    if not 30 <= args.timeout <= 3600:
        parser.error('--timeout 必须在 30 至 3600 秒之间。')
    try:
        server = LoopbackServer(load_writer(args.root.expanduser()), args.timeout)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(server.url, flush=True)
    try:
        server.serve_until_done()
    except KeyboardInterrupt:
        server.server_close()
        return 130
    print('配置已保存。' if server.saved else '配置页面已超时，未保存。', flush=True)
    return 0 if server.saved else 1


if __name__ == '__main__':
    raise SystemExit(main())
