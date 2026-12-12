import sqlite3

from unittest import TestCase

import httpx

from hishel import SqliteStorage

from suppliers.common.cache import SupplierCacheTransport


class SupplierCacheTransportTests(TestCase):
    def test_caches_only_200_and_separates_post_bodies(self):
        calls = []

        def respond(request):
            calls.append(request.content)
            return httpx.Response(500 if request.content == b'error' else 200, content=request.content)

        storage = SqliteStorage(connection=sqlite3.connect(':memory:', check_same_thread=False), default_ttl=60)
        with httpx.Client(transport=SupplierCacheTransport(httpx.MockTransport(respond), storage=storage)) as client:
            for body in (b'a', b'a', b'b', b'error', b'error'):
                self.assertEqual(client.post('https://example.com', content=body).content, body)

        self.assertEqual(calls, [b'a', b'b', b'error', b'error'])
