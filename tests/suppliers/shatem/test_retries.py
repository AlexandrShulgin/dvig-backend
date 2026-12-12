from contextlib import nullcontext
from unittest.mock import patch

from django.test import SimpleTestCase

from httpx import Client, Response, ReadTimeout, MockTransport

from suppliers.shatem.client import ShateMClient, ShateMHTTPError


class ShateMRetryTests(SimpleTestCase):
    def setUp(self):
        sleep = patch('suppliers.shatem.client.sleep')
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    @patch('suppliers.shatem.client.supplier_rate_limit', side_effect=lambda *a, **kw: nullcontext())
    def test_batch_search_recovers_after_read_timeout(self, rate_limit):
        attempts = []

        def handler(request):
            attempts.append(request.content)
            if len(attempts) == 1:
                raise ReadTimeout('The read operation timed out', request=request)
            return Response(200, json=[])

        with Client(transport=MockTransport(handler)) as http:
            client = ShateMClient(access_token='token', client=http)
            self.assertEqual(client.search_articles_batch(keys=[{'articleCode': 'A', 'tradeMarkName': 'B'}]), [])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(rate_limit.call_count, 2)

    @patch('suppliers.shatem.client.supplier_rate_limit', side_effect=lambda *a, **kw: nullcontext())
    def test_timeout_retries_are_bounded(self, _rate_limit):
        calls = []

        def handler(request):
            calls.append(request)
            raise ReadTimeout('The read operation timed out', request=request)

        with Client(transport=MockTransport(handler)) as http:
            client = ShateMClient(access_token='token', client=http)
            with self.assertRaisesMessage(ShateMHTTPError, 'GET /api/v1/locations (3 attempts)'):
                client.get_locations()
        self.assertEqual(len(calls), 3)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [2, 4])

    @patch('suppliers.shatem.client.supplier_rate_limit', side_effect=lambda *a, **kw: nullcontext())
    def test_retries_only_transient_http_statuses(self, _rate_limit):
        for status in [429, 500, 502, 503, 504, 400, 404]:
            with self.subTest(status=status):
                calls = []

                def handler(request, calls=calls, status=status):
                    calls.append(request)
                    return Response(status if len(calls) == 1 else 200, json=[])

                with Client(transport=MockTransport(handler)) as http:
                    client = ShateMClient(access_token='token', client=http)
                    if status in {400, 404}:
                        with self.assertRaises(ShateMHTTPError):
                            client.get_locations()
                        self.assertEqual(len(calls), 1)
                    else:
                        self.assertEqual(client.get_locations(), [])
                        self.assertEqual(len(calls), 2)

    @patch('suppliers.shatem.client.supplier_rate_limit', side_effect=lambda *a, **kw: nullcontext())
    def test_cart_write_is_never_retried_after_timeout(self, _rate_limit):
        calls = []

        def handler(request):
            calls.append(request)
            raise ReadTimeout('The read operation timed out', request=request)

        with Client(transport=MockTransport(handler)) as http:
            client = ShateMClient(access_token='token', client=http)
            with self.assertRaises(ShateMHTTPError):
                client.add_cart_item(price_id='price', quantity=1)
        self.assertEqual(len(calls), 1)
