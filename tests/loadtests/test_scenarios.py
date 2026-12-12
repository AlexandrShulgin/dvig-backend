import os
import json
import unittest

from types import SimpleNamespace
from unittest.mock import patch


with patch.dict(os.environ, {'LOCUST_SKIP_MONKEY_PATCH': '1', 'LOADTEST_ETA_CASES_FILE': ''}):
    from loadtests import locustfile


class LoadScenarioTests(unittest.TestCase):
    def test_brands_and_marks_are_separate_sitemap_sections(self):
        self.assertIn('brands', locustfile.SEO_SITEMAP_SECTIONS)
        self.assertIn('marks', locustfile.SEO_SITEMAP_SECTIONS)

    def test_slow_endpoint_fails_even_when_aggregate_is_fast(self):
        def stats(p95, count=100):
            return SimpleNamespace(
                num_requests=count,
                fail_ratio=0,
                method='POST',
                name='ETA',
                get_response_time_percentile=lambda percentile: p95,
            )

        environment = SimpleNamespace(
            stats=SimpleNamespace(total=stats(100), entries={'eta': stats(2000)}), process_exit_code=0
        )
        with patch.object(locustfile, 'MAX_ENDPOINT_P95_MS', 1000), patch.object(locustfile, 'logger'):
            locustfile.enforce_thresholds(environment)
        self.assertEqual(environment.process_exit_code, 1)

    def test_empty_run_fails(self):
        total = SimpleNamespace(num_requests=0, fail_ratio=0, get_response_time_percentile=lambda percentile: None)
        environment = SimpleNamespace(stats=SimpleNamespace(total=total, entries={}), process_exit_code=0)
        locustfile.enforce_thresholds(environment)
        self.assertEqual(environment.process_exit_code, 1)

    def test_eta_requires_explicit_data_and_expected_result(self):
        valid = {
            'name': 'known',
            'payload': {'city_id': 1, 'items': [{'stock_item_id': 1, 'quantity': 2}]},
            'expected_known': True,
        }
        for payload in ([], [valid, valid], [{'name': 'missing payload'}], [{**valid, 'expected_known': 'yes'}]):
            with (
                patch.object(locustfile.Path, 'read_text', return_value=json.dumps(payload)),
                self.subTest(payload=payload),
                self.assertRaises(ValueError),
            ):
                locustfile._load_estimate_cases('cases.json')
        with patch.object(locustfile.Path, 'read_text', return_value=json.dumps([valid])):
            self.assertEqual(locustfile._load_estimate_cases('cases.json'), [valid])

    def test_unknown_eta_cannot_pass_a_known_route_case(self):
        response = SimpleNamespace(status_code=200)
        response.json = lambda: {
            'ready_at': None,
            'estimate_min': None,
            'estimate_max': None,
            'is_estimate': True,
            'missing_reasons': ['carrier:route'],
        }
        from unittest.mock import MagicMock

        response.failure = MagicMock()
        context = MagicMock()
        context.__enter__.return_value = response
        user = SimpleNamespace(client=SimpleNamespace(post=MagicMock(return_value=context)))
        with patch.object(locustfile, 'ESTIMATE_CASES', [{'name': 'known', 'payload': {}, 'expected_known': True}]):
            locustfile.DeliveryEstimateUser.estimate_delivery(user)
        response.failure.assert_called_once()
