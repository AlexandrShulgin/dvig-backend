import json

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from catalog.classification import ProductGroup, _response_schema, _parse_chunk_content, _process_batch_response


class ClassificationContractTests(SimpleTestCase):
    def setUp(self):
        self.groups = [
            ProductGroup('first', 'filter', {}, candidates=[SimpleNamespace(id=11)]),
            ProductGroup('second', 'brake', {}, candidates=[SimpleNamespace(id=22)]),
        ]

    def content(self, first_id):
        return json.dumps(
            {
                'results': [
                    {
                        'source_id': str(index),
                        'decision': 'match',
                        'certainty': 'high',
                        'part_type_id': part_type_id,
                        'reason': 'Matched',
                    }
                    for index, part_type_id in enumerate([first_id, 22])
                ]
            }
        )

    def test_schema_binds_candidate_ids_to_their_source(self):
        items = _response_schema(self.groups)['json_schema']['schema']['properties']['results']['items']
        for index, variant in enumerate(items['anyOf']):
            self.assertEqual(variant['properties']['source_id']['enum'], [str(index)])
            self.assertEqual(variant['properties']['part_type_id']['enum'], [11 if index == 0 else 22, None])

    @patch('catalog.classification.transaction.atomic')
    @patch('catalog.classification._record_failure')
    @patch('catalog.classification._save_predictions', return_value=1)
    def test_bad_candidate_does_not_discard_valid_neighbor(self, save, failure, atomic):
        row = {
            'response': {
                'status_code': 200,
                'body': {
                    'choices': [{'message': {'content': self.content(22)}}],
                    'usage': {'prompt_tokens': 10, 'completion_tokens': 5},
                },
            }
        }
        stats = _process_batch_response(row, self.groups, SimpleNamespace(pk=1, auto_apply=True, openai_batch_id='b'))
        self.assertEqual(stats, {'errors': 1, 'applied': 1, 'prompt_tokens': 10, 'completion_tokens': 5})
        self.assertEqual(save.call_args.args[0], self.groups[1])
        self.assertEqual(failure.call_args.args[0], self.groups[0])

    def test_non_integer_candidate_ids_are_rejected(self):
        self.groups[0].candidates = [SimpleNamespace(id=1)]
        for value in (True, 1.0, '1', None):
            with self.subTest(value=value):
                result = _parse_chunk_content(self.content(value), self.groups)['first']
                self.assertTrue(result.error)

    def test_duplicate_source_is_still_rejected(self):
        payload = json.loads(self.content(11))
        payload['results'][1]['source_id'] = '0'
        with self.assertRaisesMessage(ValueError, 'source_id'):
            _parse_chunk_content(json.dumps(payload), self.groups)
