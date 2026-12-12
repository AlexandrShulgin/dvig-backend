import json

from urllib.parse import parse_qs

from django.test import SimpleTestCase

import httpx

from services.drom.fitment_client import BASE_URL, DromFitmentError, fetch_variations, parse_variations


class DromFitmentClientTests(SimpleTestCase):
    def test_saves_each_pair_before_calculating(self):
        saved_pairs = []

        def handler(request):
            data = parse_qs(request.content.decode())
            if request.url.path == '/api/1.0/save/bulletin':
                change = json.loads(data['changeDescription'][0])
                self.assertEqual(change.get('id'), 1 if saved_pairs else None)
                self.assertEqual(data['APIOptions'], ['{"canUsePersistentSettings":true}'])
                self.assertEqual(request.headers['X-Utf-Fields'], 'changeDescription,APIOptions,client_type')
                fields = change['fields']
                saved_pairs.append((fields['manufacturer'], fields['autoPartsOemNumber']))
                fields.update(
                    autoPartsCompatibility={'enteredVariations': [], 'rejectedVariations': []}, subject='Запчасть'
                )
                return httpx.Response(
                    200,
                    json={
                        'id': 1,
                        'isDraft': True,
                        'isPublished': False,
                        'fields': [{'name': key, 'controlValue': value} for key, value in fields.items()],
                    },
                )
            self.assertEqual(request.url.path, '/auto-compatibility/calculate-for-bulletin')
            self.assertEqual(data, {'bulletinId': ['1']})
            return httpx.Response(200, json={'variations': [{'firm': 'Subaru', 'model': 'XV', 'generation': '2.0'}]})

        with httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(handler)) as client:
            draft_id, result = fetch_variations(
                client, draft_id=None, adding_uid='test', brand='SAT', article='ST-47-0037'
            )
            fetch_variations(client, draft_id=draft_id, adding_uid='test', brand='Another', article='SECOND')

        self.assertEqual(saved_pairs, [('SAT', 'ST-47-0037'), ('Another', 'SECOND')])
        self.assertEqual(result, [{'firm': 'Subaru', 'model': 'XV', 'generation': '2.0'}])

    def test_stops_on_throttling(self):
        def handler(request):
            self.assertEqual(request.url.path, '/api/1.0/save/bulletin')
            return httpx.Response(429, headers={'Retry-After': '30'})

        with (
            httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(handler)) as client,
            self.assertRaisesRegex(DromFitmentError, 'Retry-After: 30'),
        ):
            fetch_variations(client, draft_id=1, adding_uid='test', brand='SAT', article='ST-47-0037')

    def test_valid_empty_result_and_invalid_response(self):
        self.assertEqual(parse_variations({'variations': []}), [])
        with self.assertRaises(DromFitmentError):
            parse_variations({})
