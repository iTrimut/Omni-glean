"""Isolated signer tests; no platform accounts or external requests."""
import random
import socket
import unittest
from unittest.mock import patch
from dtk.signing.native.abogus import decode, structure_error, browser_info_from_screen
from dtk.signing.native.sm3 import sm3_to_array
from douyin_signer_apache import sign_query


class ApacheSignerTests(unittest.TestCase):
    def setUp(self):
        self.query = 'device_platform=webapp&aid=6383&screen_width=2560&screen_height=1440'
        self.ua = 'Mozilla/5.0 synthetic browser Chrome/136.0.0.0'
        self.clock = 1760000000123

    def sign(self, **kwargs):
        return sign_query(kwargs.pop('query',self.query), kwargs.pop('user_agent',self.ua),
                          now_ms=self.clock, rng=random.Random(7), **kwargs)

    def test_deterministic_signature_and_structure(self):
        first=self.sign()
        self.assertEqual(first,self.sign())
        self.assertTrue(first)
        self.assertIsNone(structure_error(first))
        self.assertEqual(decode(first)['browser_info'],browser_info_from_screen(2560,1440,'MacIntel'))

    def test_query_and_user_agent_affect_signature(self):
        normal=self.sign()
        self.assertNotEqual(normal,self.sign(query=self.query+'&test=1'))
        self.assertNotEqual(normal,self.sign(user_agent=self.ua+' edited'))

    def test_browser_geometry_affects_signature(self):
        a=self.sign()
        b=self.sign(screen_width=1920,screen_height=1080,browser_platform='Win32')
        self.assertNotEqual(a,b)
        self.assertEqual(decode(b)['browser_info'],browser_info_from_screen(1920,1080,'Win32'))

    def test_sm3_published_abc_vector(self):
        self.assertEqual(bytes(sm3_to_array('abc')).hex(),
          '66c7f0f462eeedd9d1f2d46bdc10e4e24167c4875cf2f7a2297da02b8f4ba8e0')

    def test_rejects_invalid_inputs(self):
        for kwargs in ({'screen_width':0},{'screen_height':True},{'browser_platform':''}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):self.sign(**kwargs)
        with self.assertRaises(ValueError):sign_query(self.query,'')

    def test_default_clock_and_randomness(self):
        result=sign_query(self.query,self.ua)
        self.assertIsNone(structure_error(result))

    def test_no_network(self):
        with patch.object(socket,'socket',side_effect=AssertionError('network forbidden')):
            self.assertTrue(self.sign())

if __name__=='__main__':
    unittest.main()
