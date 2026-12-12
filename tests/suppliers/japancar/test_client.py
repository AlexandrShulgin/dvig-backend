from unittest import TestCase
from unittest.mock import Mock, patch

import httpx

from suppliers.japancar.client import APIClient


class JapanCarRetryTests(TestCase):
    def make_client(self, results):
        client = APIClient.__new__(APIClient)
        client.base_url = 'https://api.japancar.ru/'
        transport = Mock()
        transport.get.side_effect = results
        client.client = transport
        client.recreate_session = Mock(side_effect=lambda: setattr(client, 'client', transport))
        return client, transport

    @patch('suppliers.japancar.client.sleep')
    def test_network_failure_is_bounded_for_all_request_types(self, sleep):
        for method, target in (
            ('request_json', 'partsauto/search'),
            ('request_text', 'https://autojapan.japancar.ru/card'),
            ('request_bytes', 'https://data.jc9.ru/photo.jpg'),
        ):
            with self.subTest(method=method):
                client, transport = self.make_client([httpx.ConnectTimeout('timeout')] * 3)
                with self.assertRaises(httpx.ConnectTimeout):
                    getattr(client, method)(target)
                self.assertEqual(transport.get.call_count, 3)

    @patch('suppliers.japancar.client.sleep')
    def test_503_is_bounded_and_other_http_errors_are_not_retried(self, sleep):
        for status, attempts in ((503, 3), (403, 1)):
            with self.subTest(status=status):
                response = httpx.Response(status, request=httpx.Request('GET', 'https://api.japancar.ru/'))
                client, transport = self.make_client([response] * 3)
                with self.assertRaises(httpx.HTTPStatusError):
                    client.request_json('partsauto/search')
                self.assertEqual(transport.get.call_count, attempts)

    @patch('suppliers.japancar.client.sleep')
    def test_transient_failure_can_recover(self, sleep):
        response = httpx.Response(200, json={'data': []}, request=httpx.Request('GET', 'https://api.japancar.ru/'))
        client, transport = self.make_client([httpx.ConnectError('offline'), response])
        self.assertEqual(client.request_json('partsauto/search'), {'data': []})
        self.assertEqual(transport.get.call_count, 2)
