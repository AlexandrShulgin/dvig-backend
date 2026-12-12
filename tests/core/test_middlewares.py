from types import SimpleNamespace
from zoneinfo import ZoneInfo
from unittest.mock import Mock

from django.conf import settings
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils import timezone
from django.utils.module_loading import import_string

from core.middlewares.timezone import UserTimezoneMiddleware


@override_settings(SESSION_ENGINE='django.contrib.sessions.backends.signed_cookies')
class UTMMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.captured_utm = None
        self.middleware = self.view
        for name in reversed(settings.MIDDLEWARE):
            if name in {'core.middlewares.UTMMiddleware', 'django.contrib.sessions.middleware.SessionMiddleware'}:
                self.middleware = import_string(name)(self.middleware)

    def view(self, request):
        self.captured_utm = request.session.get('utm')
        return HttpResponse('OK')

    def test_campaign_is_saved_with_configured_middleware_order(self):
        response = self.middleware(self.factory.get('/?utm_source=yandex&yclid=click-id'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.captured_utm, {'utm_source': 'yandex', 'yclid': 'click-id'})
        self.assertIn(settings.SESSION_COOKIE_NAME, response.cookies)

    def test_later_campaign_does_not_replace_first_campaign(self):
        response = self.middleware(self.factory.get('/?utm_source=first'))
        self.factory.cookies[settings.SESSION_COOKIE_NAME] = response.cookies[settings.SESSION_COOKIE_NAME].value

        self.middleware(self.factory.get('/?utm_source=second&utm_campaign=new'))

        self.assertEqual(self.captured_utm, {'utm_source': 'first'})

    def test_unrelated_or_empty_parameters_do_not_create_session(self):
        for query in ('', '?search=part', '?utm_source='):
            with self.subTest(query=query):
                response = self.middleware(self.factory.get(f'/{query}'))

                self.assertIsNone(self.captured_utm)
                self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)


@override_settings(TIME_ZONE='UTC')
class UserTimezoneMiddlewareTests(SimpleTestCase):
    @staticmethod
    def request_with_city(city_timezone):
        return SimpleNamespace(
            user=SimpleNamespace(is_authenticated=True, city=Mock(get_timezone=lambda: city_timezone))
        )

    def test_timezone_does_not_leak_to_following_requests(self):
        observed = []
        middleware = UserTimezoneMiddleware(
            lambda request: observed.append(timezone.get_current_timezone_name()) or HttpResponse('OK')
        )
        for request in (
            SimpleNamespace(),
            SimpleNamespace(user=SimpleNamespace(is_authenticated=False)),
            SimpleNamespace(user=SimpleNamespace(is_authenticated=True, city=None)),
            self.request_with_city(None),
            self.request_with_city('Invalid/Timezone'),
        ):
            with self.subTest(request=request), timezone.override('Europe/Moscow'):
                middleware(self.request_with_city(ZoneInfo('Asia/Yekaterinburg')))
                self.assertEqual(timezone.get_current_timezone_name(), 'Europe/Moscow')

                middleware(request)

                self.assertEqual(observed[-2:], ['Asia/Yekaterinburg', 'UTC'])
                self.assertEqual(timezone.get_current_timezone_name(), 'Europe/Moscow')

    def test_timezone_is_restored_when_view_raises(self):
        def failing_view(request):
            self.assertEqual(timezone.get_current_timezone_name(), 'Asia/Yekaterinburg')
            raise ValueError('View failed')

        middleware = UserTimezoneMiddleware(failing_view)
        with timezone.override('Europe/Moscow'):
            with self.assertRaisesMessage(ValueError, 'View failed'):
                middleware(self.request_with_city(ZoneInfo('Asia/Yekaterinburg')))

            self.assertEqual(timezone.get_current_timezone_name(), 'Europe/Moscow')
