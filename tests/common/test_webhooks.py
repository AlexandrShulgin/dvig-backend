from django.test import RequestFactory, SimpleTestCase

from common.webhooks import has_webhook_secret, WebhookPayloadError, parse_webhook_payload


class WebhookPayloadTests(SimpleTestCase):
    def test_json_object_is_accepted(self):
        request = RequestFactory().post('/', b'{"id": 1}', content_type='application/json')
        self.assertEqual(parse_webhook_payload(request), {'id': 1})

    def test_invalid_json_and_non_objects_are_rejected(self):
        for body in (b'{', b'[]', b'null', b'"text"', b'\xff'):
            with self.subTest(body=body):
                request = RequestFactory().post('/', body, content_type='application/json')
                with self.assertRaises(WebhookPayloadError):
                    parse_webhook_payload(request)

    def test_size_limit_is_enforced(self):
        request = RequestFactory().post('/', b'{"id": 1}', content_type='application/json')
        with self.assertRaises(WebhookPayloadError):
            parse_webhook_payload(request, max_bytes=2)

    def test_empty_or_missing_secrets_never_match(self):
        request = RequestFactory().post('/')
        self.assertFalse(has_webhook_secret(request, header='X-Secret', expected=''))
        self.assertFalse(has_webhook_secret(request, header='X-Secret', expected='secret'))
