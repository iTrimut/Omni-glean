"""Synthetic identity and pagination checks; no real account/network access."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import douyin_fetch as douyin
import ths_fetch as ths


def ths_feed(account=None, records=None, **extra):
    data = {"contents": records if records is not None else []}
    if account is not None:
        data["user_code"] = account
    data.update(extra)
    return {"status_code": 0, "data": data}


def ths_post(pid, code=None):
    info = {"id": pid, "ctime": 1794185705000, "jump_url": "https://example.invalid/post"}
    if code is not None:
        info["user_code"] = code
    return {"info": info, "abstract": {"content": "synthetic"}, "image": {"urls": []}}


def dy_feed(sec_uid, uid="42", name="Source name", pid="1"):
    return {"status_code": 0, "aweme_list": [{"aweme_id": pid,
        "author": {"sec_uid": sec_uid, "uid": uid, "nickname": name},
        "create_time": 1794185705, "desc": "synthetic"}], "has_more": 0}


class TonghuashunMultiAuthorTests(unittest.TestCase):
    def test_target_identity_and_original_fields_are_preserved(self):
        for account, name in (("userA", "作者甲"), ("userB", "作者乙")):
            with self.subTest(account=account):
                target = {"platform": "tonghuashun", "account_id": account, "name": name}
                row = ths.normalize_feed(ths_feed(account, [ths_post("post1")]), target)[0]
                self.assertEqual((row["source"], row["target_id"], row["author_id"]),
                                 ("tonghuashun", account, account))
                self.assertEqual(row["identity_basis"], "response_user_code")
                self.assertEqual(row["author"], name)
                self.assertEqual(row["text"], "synthetic")
                self.assertIn("+08:00", row["published_at"])

    def test_target_does_not_accept_conflicting_returned_identity(self):
        target = {"platform": "tonghuashun", "account_id": "userA", "name": "same name"}
        for feed in (ths_feed("userB", [ths_post("1")]),
                     ths_feed("userA", [ths_post("1", "userB")])):
            with self.subTest(feed=feed), self.assertRaises(ths.FetchError):
                ths.normalize_feed(feed, target)

    def test_unverified_response_is_explicitly_request_bound(self):
        target = {"platform": "tonghuashun", "account_id": "userA"}
        row = ths.normalize_feed(ths_feed(None, [ths_post("1")]), target)[0]
        self.assertEqual(row["target_id"], "userA")
        self.assertEqual(row["identity_basis"], "request_bound")

    def test_empty_author_is_empty_success_without_claiming_identity(self):
        target = {"platform": "tonghuashun", "account_id": "userA"}
        self.assertEqual(ths.normalize_feed(ths_feed(), target), [])
        with patch.object(ths, "_fetch_page", return_value=ths_feed(has_more=0)) as fetch:
            self.assertEqual(ths.fetch_since(set(), target=target), [])
        self.assertEqual(fetch.call_args.kwargs["target"]["account_id"], "userA")

    def test_pagination_is_target_specific_and_stops_at_known_post(self):
        target = {"platform": "tonghuashun", "account_id": "userA"}
        # A known item on page one may be pinned; page two still has new data.
        pages = [ths_feed("userA", [ths_post("1"), ths_post("3")], end_time="123"),
                 ths_feed("userA", [ths_post("2")], has_more=0)]
        with patch.object(ths, "_fetch_page", side_effect=pages) as fetch, patch.object(ths.time, "sleep"):
            rows = ths.fetch_since({"1"}, target=target)
        self.assertEqual([r["id"] for r in rows], ["1", "2", "3"])
        self.assertEqual([c.kwargs["target"]["account_id"] for c in fetch.call_args_list], ["userA", "userA"])

    def test_single_page_keeps_records_when_continuity_unverified(self):
        target = {"platform": "tonghuashun", "account_id": "userA"}
        post = ths_post("1")
        post["info"].pop("ctime")
        with patch.object(ths, "_fetch_page", return_value=ths_feed("userA", [post])):
            page = ths.fetch_page(target=target)
        self.assertEqual(page["records"][0]["published_at"], "")
        self.assertFalse(page["complete"])
        self.assertEqual(page["continuity"], "unverified")
        self.assertEqual(page["reason"], "missing_end_evidence")

    def test_cursor_repetition_and_empty_nonterminal_page_are_unverified(self):
        target = {"platform": "tonghuashun", "account_id": "userA"}
        with patch.object(ths, "_fetch_page", return_value=ths_feed("userA", [ths_post("1")], end_time="123")):
            self.assertEqual(ths.fetch_page(target=target, cursor="00123")["reason"], "repeated_cursor")
        with patch.object(ths, "_fetch_page", return_value=ths_feed("userA", [], has_more=1, end_time="123")):
            self.assertEqual(ths.fetch_page(target=target)["reason"], "empty_nonterminal_page")

    def test_page_budget_exhaustion_is_not_a_successful_complete_scan(self):
        target = {"platform": "tonghuashun", "account_id": "userA"}
        with patch.object(ths, "_fetch_page", return_value=ths_feed("userA", [ths_post("1")], end_time="123")), \
             patch.object(ths.time, "sleep"):
            with self.assertRaises(ths.FetchError):
                ths.fetch_since(set(), max_pages=1, target=target)

    def test_request_uses_explicit_account_without_reading_real_cookie(self):
        target = {"platform": "tonghuashun", "account_id": "userB"}
        response = ths_feed("userB", [ths_post("1")])
        with tempfile.TemporaryDirectory() as tmp:
            cookie = Path(tmp) / "cookie.txt"
            cookie.write_text("session=synthetic", encoding="utf-8")
            opener = Mock()
            opener.open.return_value = io.BytesIO(json.dumps(response).encode())
            with patch.object(ths, "cookie_file_path", return_value=cookie), \
                 patch.object(ths.urllib.request, "build_opener", return_value=opener):
                result = ths.fetch_posts(target=target)
            request = opener.open.call_args.args[0]
            self.assertEqual(json.loads(request.data)["user_code"], "userB")
            self.assertEqual(result[0]["target_id"], "userB")

    def test_bad_target_fails_before_credential_or_network_access(self):
        for target in (None, {"platform": "douyin", "account_id": "x"},
                       {"platform": "tonghuashun", "account_id": "../../bad"},
                       {"platform": "tonghuashun", "account_id": ""}):
            with self.subTest(target=target), patch.object(ths, "cookie_file_path") as cookie, \
                 patch.object(ths.urllib.request, "build_opener") as network:
                with self.assertRaises(ValueError):
                    ths.fetch_posts(target=target)
                cookie.assert_not_called()
                network.assert_not_called()

    def test_cookie_renewal_receives_explicit_target(self):
        target = {"platform": "tonghuashun", "account_id": "userB"}
        response = ths_feed(None, [ths_post("1")])
        with tempfile.TemporaryDirectory() as tmp:
            cookie = Path(tmp) / "cookie.txt"
            opener = Mock()
            opener.open.return_value = io.BytesIO(json.dumps(response).encode())
            def renew(*, target):
                self.assertEqual(target["account_id"], "userB")
                cookie.write_text("session=synthetic", encoding="utf-8")
            with patch.dict(os.environ, {"LOCAL_MONITOR_THS_BROWSER_REFRESH": "1"}), \
                 patch.object(ths, "cookie_file_path", return_value=cookie), \
                 patch.object(ths, "_renew_anonymous_cookie", side_effect=renew) as called, \
                 patch.object(ths.urllib.request, "build_opener", return_value=opener):
                rows = ths.fetch_posts(target=target)
            self.assertEqual(rows[0]["target_id"], "userB")
            self.assertEqual(rows[0]["identity_basis"], "request_bound")
            self.assertEqual(called.call_args.kwargs["target"]["account_id"], "userB")

    def test_renewal_supplies_only_validated_user_code_on_stdin(self):
        target = {"platform": "tonghuashun", "account_id": "userB"}
        with patch.object(ths, "_node_executable", return_value="synthetic-node"), \
             patch.object(ths.subprocess, "run") as run:
            ths._renew_anonymous_cookie(target=target)
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), {"user_code": "userB"})
        self.assertTrue(run.call_args.kwargs["capture_output"])
        with patch.object(ths.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                ths._renew_anonymous_cookie(target={"platform": "tonghuashun", "account_id": "../bad"})
            run.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_browser_helpers_reject_other_hosts_targets_and_malformed_ids(self):
        script = Path(__file__).resolve().parent / "refresh_ths_cookie.cjs"
        code = '''const h=require(process.argv[1]);
        const u='https://t.10jqka.com.cn/user_center/open/api/content/v2/get_by_uid';
        const match=(url,method,body,id)=>h.matchesAuthorRequest(url,method,body,id);
        let rejected=false; try { h.authorPageUrl('https://evil.invalid/'); } catch (_) { rejected=true; }
        process.stdout.write(JSON.stringify({url:h.authorPageUrl('targetB'), rejected,
          good:match(u,'POST',JSON.stringify({user_code:'targetB'}),'targetB'),
          other:match(u,'POST',JSON.stringify({user_code:'targetA'}),'targetB'),
          host:match('https://evil.invalid/content/v2/get_by_uid','POST',JSON.stringify({user_code:'targetB'}),'targetB'),
          get:match(u,'GET',JSON.stringify({user_code:'targetB'}),'targetB')}));'''
        result = subprocess.run([shutil.which("node"), "-e", code, str(script)],
                                check=True, capture_output=True, text=True, timeout=10)
        data = json.loads(result.stdout)
        self.assertEqual(data, {"url": "https://t.10jqka.com.cn/lgt/user_page/?user_code=targetB#/",
                                "rejected": True, "good": True, "other": False,
                                "host": False, "get": False})


class DouyinMultiAuthorTests(unittest.TestCase):
    def test_pagination_keeps_all_valid_items_when_response_exceeds_requested_count(self):
        target = {"platform": "douyin", "account_id": "secA"}
        payload = dy_feed("secA")
        payload["aweme_list"] = [dy_feed("secA", pid=str(i))["aweme_list"][0] for i in range(1, 22)]
        payload.update(has_more=1, max_cursor="123")
        with patch.object(douyin, "_request_page", return_value=payload):
            page = douyin.fetch_page(target=target)
            self.assertEqual(len(page["records"]), 21)
            self.assertEqual(page["records"][-1]["id"], "21")
            self.assertEqual((page["continuity"], page["next_cursor"]), ("more", "123"))
            # The legacy latest-only helper still honors its caller's limit.
            self.assertEqual(len(douyin.fetch_posts(limit=5, target=target)), 5)
        # Identity checks cover items after the originally requested count.
        payload["aweme_list"][-1]["author"]["sec_uid"] = "other"
        with patch.object(douyin, "_request_page", return_value=payload):
            with self.assertRaises(douyin.DouyinFetchError):
                douyin.fetch_page(target=target)

    def test_page_above_safe_item_bound_is_rejected(self):
        target = {"platform": "douyin", "account_id": "secA"}
        item = dy_feed("secA")["aweme_list"][0]
        payload = {"status_code": 0, "aweme_list": [item] * (douyin.MAX_PAGE_ITEMS + 1),
                   "has_more": 0}
        with patch.object(douyin, "_request_page", return_value=payload):
            with self.assertRaisesRegex(douyin.DouyinFetchError, "continuity is unverified"):
                douyin.fetch_page(target=target)

    def test_offline_apache_signer_uses_same_browser_profile_as_request(self):
        target = {"platform": "douyin", "account_id": "secA"}
        with patch("douyin_signer_apache.sign_query", return_value="synthetic-signature") as signer:
            params = douyin._params(20, {}, target=target)
        self.assertEqual(params["a_bogus"], "synthetic-signature")
        kwargs = signer.call_args.kwargs
        self.assertEqual(str(kwargs["screen_width"]), params["screen_width"])
        self.assertEqual(str(kwargs["screen_height"]), params["screen_height"])
        self.assertEqual(kwargs["browser_platform"], params["browser_platform"])
        self.assertEqual(signer.call_args.args[1], douyin.USER_AGENT)

    def test_signer_exception_does_not_leak_query_or_error(self):
        with patch("douyin_signer_apache.sign_query", side_effect=RuntimeError("synthetic-sensitive")):
            with self.assertRaises(douyin.DouyinFetchError) as caught:
                douyin._signature("synthetic-sensitive")
        self.assertNotIn("synthetic-sensitive", str(caught.exception))

    def test_stable_sec_uid_is_authority_not_display_name(self):
        target = {"platform": "douyin", "account_id": "secA", "name": "Old name"}
        row = douyin._normalize(dy_feed("secA", name="New name"), 20, target)[0]
        self.assertEqual((row["target_id"], row["author_id"], row["author"]),
                         ("secA", "42", "New name"))
        self.assertEqual(row["identity_basis"], "response_sec_uid")
        with self.assertRaises(douyin.DouyinFetchError):
            douyin._normalize(dy_feed("secB", name="Old name"), 20, target)

    def test_optional_uid_is_also_verified(self):
        target = {"platform": "douyin", "account_id": "secA", "author_uid": "42"}
        row = douyin._normalize(dy_feed("secA", uid="42"), 20, target)[0]
        self.assertEqual(row["identity_basis"], "response_sec_uid_and_uid")
        with self.assertRaises(douyin.DouyinFetchError):
            douyin._normalize(dy_feed("secA", uid="99"), 20, target)

    def test_successful_empty_page_does_not_prove_account_exists(self):
        target = {"platform": "douyin", "account_id": "secA"}
        empty = {"status_code": 0, "aweme_list": [], "has_more": 0}
        self.assertEqual(douyin._normalize(empty, 20, target), [])
        with patch.object(douyin, "_request_page", return_value=empty):
            self.assertEqual(douyin.fetch_posts(target=target), [])
            self.assertEqual(douyin.fetch_since({"old"}, target=target), [])
        with self.assertRaises(douyin.DouyinFetchError):
            douyin._normalize({"status_code": 1, "aweme_list": []}, 20, target)
        with self.assertRaises(douyin.DouyinFetchError):
            douyin._normalize({"status_code": 0, "aweme_list": [], "has_more": 1}, 20, target)

    def test_request_uses_target_without_real_credentials_or_network(self):
        target = {"platform": "douyin", "account_id": "secB", "author_uid": "42"}
        response = types.SimpleNamespace(status_code=200, content=b"synthetic",
                                         json=lambda: dy_feed("secB"))
        get = Mock(return_value=response)
        fake_module = types.ModuleType("curl_cffi")
        fake_module.requests = types.SimpleNamespace(get=get)
        with tempfile.TemporaryDirectory() as tmp:
            cookie = Path(tmp) / "cookie.txt"
            cookie.write_text("sessionid=synthetic", encoding="utf-8")
            with patch.object(douyin, "cookie_file_path", return_value=cookie), \
                 patch.dict(sys.modules, {"curl_cffi": fake_module}), \
                 patch.object(douyin, "_signature", return_value="synthetic"):
                result = douyin.fetch_posts(target=target)
        self.assertEqual(get.call_args.kwargs["params"]["sec_user_id"], "secB")
        self.assertTrue(get.call_args.kwargs["headers"]["Referer"].endswith("/secB"))
        self.assertEqual(result[0]["target_id"], "secB")

    def test_network_exception_trace_does_not_reveal_sensitive_url(self):
        target = {"platform": "douyin", "account_id": "secB"}
        fake_module = types.ModuleType("curl_cffi")
        fake_module.requests = types.SimpleNamespace(get=Mock(side_effect=RuntimeError("synthetic-sensitive-url")))
        with tempfile.TemporaryDirectory() as tmp:
            cookie = Path(tmp) / "cookie.txt"
            cookie.write_text("sessionid=synthetic", encoding="utf-8")
            with patch.object(douyin, "cookie_file_path", return_value=cookie), \
                 patch.dict(sys.modules, {"curl_cffi": fake_module}), \
                 patch.object(douyin, "_signature", return_value="synthetic"):
                try:
                    douyin.fetch_posts(target=target)
                except douyin.DouyinFetchError:
                    rendered = traceback.format_exc()
                else:
                    self.fail("Expected request error")
        self.assertIn("Douyin HTTP request failed", rendered)
        self.assertNotIn("synthetic-sensitive-url", rendered)

    def test_pagination_preserves_target_and_separate_known_ids(self):
        target = {"platform": "douyin", "account_id": "secA"}
        # A known first-page item may be pinned and must not stop pagination.
        first = dy_feed("secA", pid="1")
        first["aweme_list"].extend(dy_feed("secA", pid="3")["aweme_list"])
        first.update(has_more=1, max_cursor="123")
        second = dy_feed("secA", pid="2")
        with patch.object(douyin, "_request_page", side_effect=[first, second]) as fetch, \
             patch.object(douyin.time, "sleep"):
            rows = douyin.fetch_since({"1"}, target=target)
        self.assertEqual([row["id"] for row in rows], ["1", "3", "2"])
        self.assertEqual([c.kwargs["target"]["account_id"] for c in fetch.call_args_list], ["secA", "secA"])
        self.assertEqual(fetch.call_args_list[1].args[1], "123")

    def test_page_preserves_records_if_cursor_missing_or_repeated(self):
        target = {"platform": "douyin", "account_id": "secA"}
        payload = dy_feed("secA", pid="3")
        payload.update(has_more=1)
        with patch.object(douyin, "_request_page", return_value=payload):
            page = douyin.fetch_page(target=target)
        self.assertEqual(page["records"][0]["id"], "3")
        self.assertEqual(page["continuity"], "unverified")
        self.assertEqual(page["reason"], "missing_or_invalid_cursor")
        payload["max_cursor"] = "123"
        with patch.object(douyin, "_request_page", return_value=payload):
            self.assertEqual(douyin.fetch_page(target=target, cursor="00123")["reason"], "repeated_cursor")

    def test_empty_nonterminal_and_unknown_time(self):
        target = {"platform": "douyin", "account_id": "secA"}
        with patch.object(douyin, "_request_page", return_value={"status_code":0,"aweme_list":[],"has_more":1}):
            self.assertEqual(douyin.fetch_page(target=target)["reason"], "empty_nonterminal_page")
        payload = dy_feed("secA")
        payload["aweme_list"][0].pop("create_time")
        with patch.object(douyin, "_request_page", return_value=payload):
            page = douyin.fetch_page(target=target)
        self.assertTrue(page["complete"])
        self.assertEqual(page["records"][0]["published_at"], "")

    def test_page_budget_exhaustion_is_not_a_successful_complete_scan(self):
        target = {"platform": "douyin", "account_id": "secA"}
        payload = dy_feed("secA")
        payload.update(has_more=1, max_cursor="123")
        with patch.object(douyin, "_request_page", return_value=payload), patch.object(douyin.time, "sleep"):
            with self.assertRaises(douyin.DouyinFetchError):
                douyin.fetch_since(set(), max_pages=1, target=target)

    def test_invalid_identity_rejected_before_cookie_or_network(self):
        for target in (None, {"platform": "tonghuashun", "account_id": "a"},
                       {"platform": "douyin", "account_id": "../bad"},
                       {"platform": "douyin", "account_id": "secA", "author_uid": "not-numeric"}):
            with self.subTest(target=target), patch.object(douyin, "cookie_file_path") as cookie, \
                 patch.object(douyin, "_request_page") as request:
                with self.assertRaises(ValueError):
                    douyin.fetch_posts(target=target)
                cookie.assert_not_called()
                request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
