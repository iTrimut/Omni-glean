"""Account-wide pauses with a synthetic transport and temporary, private state."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import douyin_access as access
import douyin_fetch as douyin
import secure_cookie_storage as storage


def response(status, data=None, headers=None, body=b'{}'):
    return SimpleNamespace(status_code=status, headers=headers or {}, content=body, json=lambda: data)


class DouyinAccessTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / 'state'
        self.state.mkdir(mode=0o700)
        storage.prepare_private_directory(self.state)
        self.cookie = self.state / 'douyin_cookie.txt'
        self.cookie.write_text('sessionid=synthetic', encoding='utf-8')
        for patcher in (patch.dict(os.environ, {'LOCAL_CONTENT_MONITOR_STATE_DIR': str(self.state)}),
                        patch.object(douyin, 'cookie_file_path', return_value=self.cookie)):
            patcher.start()
            self.addCleanup(patcher.stop)
        transport = patch.object(douyin, '_get_response')
        self.send = transport.start()
        self.addCleanup(transport.stop)

    def fetch(self, account):
        return douyin.fetch_page(target={'platform': 'douyin', 'account_id': account})

    def test_denial_stops_all_authors_and_survives_another_poll(self):
        for rejected in (response(401), response(403), response(302), response(200, body=b'<html>'),
                         response(200, {'status_code': 1, 'status_msg': '请完成安全验证'}),
                         response(200, {'status_code': 0, 'status_msg': '存在安全风险'}),
                         response(200, {'status_code': 0, 'data': {'verify_check_info': {'required': True}}})):
            with self.subTest(rejected=rejected):
                self.send.reset_mock()
                self.send.return_value = rejected
                for account in ('A', 'B', 'A'):
                    with self.assertRaises(access.DouyinVerificationRequired):
                        self.fetch(account)
                self.assertEqual(self.send.call_count, 1)
                # Only a new, explicitly confirmed login may release the pause.
                session = storage.prepare()
                try:
                    storage.commit(str(session), [{'name': 'sessionid', 'value': 'synthetic-approved',
                                                   'domain': '.douyin.com'}])
                finally:
                    storage.cleanup(str(session))
                self.assertFalse(access.AccessState.load(self.cookie).manual)

    def test_rate_limit_survives_relogin_and_expires_at_server_deadline(self):
        self.send.return_value = response(429, headers={'Retry-After': '1200'})
        with patch.object(access.time, 'time', return_value=1000):
            with self.assertRaises(access.DouyinRateLimited):
                self.fetch('A')
        session = storage.prepare()
        try:
            with self.assertRaises(access.DouyinVerificationRequired):
                self.fetch('B')
            storage.commit(str(session), [{'name':'sessionid', 'value':'synthetic-confirmed', 'domain':'.douyin.com'}])
        finally:
            storage.cleanup(str(session))
        with patch.object(access.time, 'time', return_value=2199):
            with self.assertRaises(access.DouyinRateLimited):
                self.fetch('B')
        self.assertEqual(self.send.call_count, 1)
        self.send.return_value = response(200, {'status_code': 0, 'aweme_list': [], 'has_more': 0})
        with patch.object(access.time, 'time', return_value=2200):
            self.assertTrue(self.fetch('B')['complete'])
        self.assertEqual(self.send.call_count, 2)

    def test_explicit_risk_and_rate_limit_are_both_preserved(self):
        for status in (200, 429, 503):
            with self.subTest(status=status):
                access.AccessState().save(self.cookie)
                self.send.return_value = response(status, {'status_code':429, 'status_msg':'访问受限'},
                                                  headers={'Retry-After':'600'})
                with patch.object(access.time, 'time', return_value=1000):
                    with self.assertRaises(access.DouyinVerificationRequired):
                        self.fetch('A')
                state = access.AccessState.load(self.cookie)
                self.assertEqual((state.manual, state.retry_at), ('verification_required', 1600))

    def test_failed_denial_write_leaves_other_authors_paused(self):
        original_save = access.AccessState.save
        def write_state(state, cookie):
            if state.manual == 'verification_required':
                raise OSError('volume is full')
            original_save(state, cookie)
        self.send.return_value = response(403)
        with patch.object(access.AccessState, 'save', write_state):
            with self.assertRaises(access.DouyinSessionUnavailable):
                self.fetch('A')
        with self.assertRaises(access.DouyinVerificationRequired):
            self.fetch('B')
        self.assertEqual(self.send.call_count, 1)

    def test_cancelled_or_superseded_login_keeps_pause_and_old_cookie(self):
        older = storage.prepare()
        newer = storage.prepare()
        try:
            with self.assertRaisesRegex(ValueError, 'superseded'):
                storage.commit(str(older), [{'name':'sessionid','value':'stale','domain':'.douyin.com'}])
        finally:
            storage.cleanup(str(older))
            storage.cleanup(str(newer))
        self.assertEqual(self.cookie.read_text(), 'sessionid=synthetic')
        with self.assertRaises(access.DouyinVerificationRequired):
            self.fetch('A')
        self.send.assert_not_called()

    def test_transient_errors_allow_later_attempt_and_do_not_disclose_responses(self):
        self.send.side_effect = (response(502), response(200, {'status_code': 'sensitive-value'}))
        for account in ('A', 'B'):
            with self.assertRaises(access.DouyinResponseError) as caught:
                self.fetch(account)
            self.assertNotIn('sensitive', str(caught.exception))
        self.assertEqual(self.send.call_count, 2)

    def test_retry_after_accepts_http_date_and_handles_missing_or_large_values(self):
        self.assertEqual(access.retry_deadline('Thu, 01 Jan 1970 01:00:00 GMT', 100), 3600)
        self.assertEqual(access.retry_deadline('bad header', 100), 1000)
        self.assertEqual(access.retry_deadline(None, 100), 1000)
        self.assertEqual(access.retry_deadline('9' * 100, 100), access.MAX_DEADLINE)

    def test_invalid_local_pause_state_blocks_before_transport(self):
        self.cookie.with_name(self.cookie.name + '.access.json').write_text('[]', encoding='utf-8')
        with self.assertRaises(access.DouyinSessionUnavailable):
            self.fetch('A')
        self.send.assert_not_called()
