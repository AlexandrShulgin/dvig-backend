import logging

import json

from socket import gaierror
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from django.db import transaction, IntegrityError
from django.conf import settings
from django.core import mail
from django.http import Http404, HttpResponse
from django.test import TestCase, RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.contrib.admin import AdminSite
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.contrib.gis.geos import Point
from django.contrib.auth.models import AnonymousUser
from django.contrib.sites.models import Site
from django.contrib.sessions.models import Session
from django.contrib.sessions.middleware import SessionMiddleware
from django.contrib.messages.storage.fallback import FallbackStorage

from channels_redis.core import RedisChannelLayer

from core.admin import UserAdmin, PassportInline, UserOrderInline
from core.views import (
    debug_index,
    _run_dev_check,
    debug_db_audit,
    debug_db_reset_stats,
    debug_db_vacuum_full,
    debug_websocket_console,
    STATS_RESET_CONFIRMATION,
    VACUUM_FULL_CONFIRMATION,
)
from geo.models import City, Region, Country, District
from core.checks import check_yandex_maps_settings
from core.models import USER_ID_MIN, filter_by_email, normalize_email
from project.api import APIError, exception_handler, get_api_throttles
from project.urls import server_error, allow_from_internal_only
from pickup.models import PickupPoint
from seller.models import Seller
from project.adapters import (
    AccountAdapter,
    SocialAccountAdapter,
    _download_avatar_content,
    extract_email_from_sociallogin,
    extract_phone_from_sociallogin,
    extract_gender_from_sociallogin,
    extract_birthday_from_sociallogin,
    extract_avatar_url_from_sociallogin,
)
from project.backends import CustomUserBackend
from project.settings import RequestContextFilter
from project.storages import StaticManifestS3Storage
from project.throttling import ServiceAuthRateThrottle, ServiceScopedAnonRateThrottle
from project.error_reporting import SkipRequestErrorsWithoutTraceback
from core.middlewares.last_activity import LastActivityMiddleware
from core.templatetags.admin_socialaccount import safe_provider_login_url

from allauth.core import context
from allauth.account.models import EmailAddress
from allauth.usersessions.admin import UserSession
from allauth.socialaccount.models import SocialApp, SocialAccount
from allauth.socialaccount.providers.vk.provider import VKProvider
from allauth.socialaccount.providers.yandex.provider import YandexProvider


User = get_user_model()


class UserAdminInlineTests(SimpleTestCase):
    def test_user_admin_shows_customer_orders_readonly(self):
        self.assertIn(UserOrderInline, UserAdmin.inlines)
        self.assertEqual(UserOrderInline.fk_name, 'customer')
        self.assertEqual(UserOrderInline.fields, UserOrderInline.readonly_fields)


class UserPassportAdminTests(TestCase):
    def test_passport_inline_requires_document_permissions(self):
        user_admin = UserAdmin(User, AdminSite())
        request = RequestFactory().get('/')
        request.user = User.objects.create_user(username='passport-staff', is_staff=True)
        self.assertFalse(any(isinstance(inline, PassportInline) for inline in user_admin.get_inline_instances(request)))

        request.user.is_superuser = True
        self.assertTrue(any(isinstance(inline, PassportInline) for inline in user_admin.get_inline_instances(request)))

    def test_superuser_can_save_passport_when_adding_user(self):
        admin_user = User.objects.create_superuser(username='passport-admin')
        country, _ = Country.objects.get_or_create(iso_code='RU', defaults={'name': 'Россия'})
        self.client.force_login(admin_user)
        url = reverse('admin:core_user_add')
        response = self.client.get(url, secure=True)
        self.assertEqual(response.status_code, 200)

        data = {
            'username': 'passport-holder',
            'last_name': 'Иванов',
            'first_name': 'Иван',
            'phone': '+79991113451',
            'usable_password': 'false',
        }
        for inline in response.context['inline_admin_formsets']:
            for name, field in inline.formset.management_form.initial.items():
                data[inline.formset.add_prefix(name)] = field

        data.update(
            {
                'passports-TOTAL_FORMS': '1',
                'passports-0-issuing_country': country.pk,
                'passports-0-last_name': 'Иванов',
                'passports-0-first_name': 'Иван',
                'passports-0-birth_date': '1990-01-01',
                'passports-0-series': '0123',
                'passports-0-number': '12345',
                'passports-0-issued_on': '2015-01-01',
                'passports-0-issued_by': 'Орган выдачи',
                'passports-0-department_code': '123-456',
            }
        )
        response = self.client.post(url, data, secure=True)
        self.assertContains(response, 'Укажите номер из шести цифр.')
        self.assertFalse(User.objects.filter(username='passport-holder').exists())

        data['passports-0-number'] = '012345'
        response = self.client.post(url, data, secure=True)
        self.assertEqual(response.status_code, 302)
        passport = User.objects.get(username='passport-holder').passports.get()
        self.assertEqual((passport.series, passport.number), ('0123', '012345'))

        with patch('core.models.timezone.localdate', return_value=date(2025, 12, 31)):
            self.assertEqual(passport.age, 35)
        with patch('core.models.timezone.localdate', return_value=date(2026, 1, 1)):
            self.assertEqual(passport.age, 36)

        data['username'] = 'second-passport-holder'
        data['phone'] = '+79991113452'
        response = self.client.post(url, data, secure=True)
        self.assertContains(response, 'Паспорт с такой серией и номером уже добавлен.')
        self.assertFalse(User.objects.filter(username='second-passport-holder').exists())


class CSRFTests(TestCase):
    def test_system_csrf_sets_csrf_cookie(self):
        """Проверяет, что CSRF endpoint выставляет cookie и возвращает token в JSON."""

        response = self.client.get('/api/system/csrf', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn('csrftoken', response.cookies)
        self.assertIn('csrfToken', response.json())


class InternalOnlyViewTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @staticmethod
    def protected_view(_request):
        return HttpResponse('OK')

    @override_settings(METRICS_TRUSTED_PROXIES=['8.8.8.8'], METRICS_ALLOWED_CIDRS=['10.0.0.0/8'])
    def test_internal_only_view_allows_client_behind_trusted_proxy(self):
        # Запрос пришёл через доверенный прокси (REMOTE_ADDR), реальный клиент в X-Forwarded-For
        # принадлежит разрешённой сети — доступ разрешён.
        request = self.factory.get('/prometheus/metrics', HTTP_X_FORWARDED_FOR='10.0.0.10', REMOTE_ADDR='8.8.8.8')

        response = allow_from_internal_only(self.protected_view)(request)

        self.assertEqual(response.status_code, 200)

    @override_settings(METRICS_TRUSTED_PROXIES=['127.0.0.1'], METRICS_ALLOWED_CIDRS=['10.0.0.0/8'])
    def test_internal_only_view_ignores_spoofed_forwarded_for_header(self):
        # Клиент подключается напрямую (REMOTE_ADDR не доверенный) и подделывает X-Forwarded-For
        # на внутренний IP — реальным считается REMOTE_ADDR, спуф игнорируется.
        request = self.factory.get('/prometheus/metrics', HTTP_X_FORWARDED_FOR='10.0.0.10', REMOTE_ADDR='8.8.8.8')

        response = allow_from_internal_only(self.protected_view)(request)

        self.assertEqual(response.status_code, 403)

    @override_settings(METRICS_TRUSTED_PROXIES=['127.0.0.1'], METRICS_ALLOWED_CIDRS=['10.0.0.0/8'])
    def test_internal_only_view_forbids_foreign_client(self):
        # Прямой запрос с внешнего IP, не входящего в разрешённые сети — доступ запрещён.
        request = self.factory.get('/prometheus/metrics', REMOTE_ADDR='8.8.8.8')

        response = allow_from_internal_only(self.protected_view)(request)

        self.assertEqual(response.status_code, 403)


class CoreChecksTests(SimpleTestCase):
    def test_channel_layer_read_timeout_exceeds_blocking_pop_timeout(self):
        host = settings.CHANNEL_LAYERS['default']['CONFIG']['hosts'][0]

        self.assertTrue(host['socket_timeout'] is None or host['socket_timeout'] > RedisChannelLayer.brpop_timeout)

    @override_settings(LOAD_TEST_MODE=True)
    def test_load_test_mode_disables_global_api_throttles(self):
        self.assertEqual(get_api_throttles(), [])

    @override_settings(TESTING=False, LOAD_TEST_MODE=False)
    @patch('project.throttling.getaddrinfo', return_value=[(0, 0, 0, '', ('172.18.0.12', 0))])
    def test_only_direct_frontend_requests_are_exempt_from_api_throttling(self, resolve_frontend):
        throttles = [*get_api_throttles(), ServiceScopedAnonRateThrottle('5/m'), ServiceAuthRateThrottle('10/m')]

        def cache_keys(*, peer='172.18.0.12', client='dvig-frontend', host='django-web:8000'):
            request = RequestFactory().get(
                '/api/catalog/categories',
                HTTP_HOST=host,
                HTTP_X_DVIG_CLIENT=client,
                HTTP_X_FORWARDED_FOR='172.18.0.12',
                REMOTE_ADDR=peer,
            )
            request.user = AnonymousUser()
            return [throttle.get_cache_key(request) for throttle in throttles]

        self.assertEqual(cache_keys(), [None] * len(throttles))
        resolve_frontend.assert_called_once()
        normal_keys = cache_keys(client='twa')
        self.assertTrue(all(normal_keys))
        self.assertEqual(cache_keys(peer='172.18.0.2'), normal_keys)
        self.assertEqual(cache_keys(host='example.test'), normal_keys)

        resolve_frontend.side_effect = gaierror
        self.assertEqual(cache_keys(), normal_keys)

    def test_static_manifest_is_isolated_by_environment(self):
        self.assertEqual(StaticManifestS3Storage.manifest_name, f'staticfiles-{settings.ENVIRONMENT}.json')

    @override_settings(YANDEX_MAPS_USE=False, YANDEX_MAPS_API_KEY='')
    def test_yandex_maps_key_not_required_when_disabled(self):
        self.assertEqual(check_yandex_maps_settings(), [])

    @override_settings(YANDEX_MAPS_USE=True, YANDEX_MAPS_API_KEY='')
    def test_yandex_maps_key_required_when_enabled(self):
        errors = check_yandex_maps_settings()

        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].id, 'dvig.E003')

    def test_errors_are_emailed_to_developer_in_production(self):
        self.assertEqual(settings.ADMINS, [f'developer@{settings.DOMAIN}'])
        self.assertFalse(settings.CELERY_WORKER_HIJACK_ROOT_LOGGER)
        self.assertEqual(settings.LOGGING['handlers']['mail_admins']['class'], 'django.utils.log.AdminEmailHandler')
        self.assertEqual(settings.LOGGING['handlers']['mail_admins']['level'], 'ERROR')
        self.assertIn('mail_admins', settings.LOGGING['root']['handlers'])
        for logger_name in ('django', 'django.server', 'django.request', 'celery', 'celery.task', 'suppliers'):
            self.assertIn('mail_admins', settings.LOGGING['loggers'][logger_name]['handlers'])

    def test_errors_are_sent_to_telegram_in_production(self):
        self.assertEqual(
            settings.LOGGING['handlers']['telegram_errors']['class'],
            'project.error_reporting.TelegramErrorHandler',
        )
        self.assertIn('telegram_errors', settings.LOGGING['root']['handlers'])
        for logger_name in ('django', 'django.server', 'django.request', 'celery', 'celery.task', 'suppliers'):
            self.assertIn('telegram_errors', settings.LOGGING['loggers'][logger_name]['handlers'])

    @override_settings(DEBUG=False)
    def test_error_log_sends_traceback_to_telegram(self):
        with patch('utils.telegram.send_to_error') as send_to_error:
            try:
                raise ValueError('Telegram <traceback> test')
            except ValueError:
                logging.getLogger('core.error_telegram_test').exception('System error')

        message = send_to_error.call_args.args[0]
        self.assertIn('Traceback (most recent call last)', message)
        self.assertIn('ValueError: Telegram <traceback> test', message)
        rich_html = send_to_error.call_args.kwargs['rich_html']
        summary, stack = rich_html.split('<details>')
        self.assertIn('System error', summary)
        self.assertIn('ValueError: Telegram &lt;traceback&gt; test', summary)
        self.assertNotIn('Traceback (most recent call last)', summary)
        self.assertIn('<summary>Стек вызовов</summary><pre>Traceback', stack)

    @override_settings(DEBUG=False)
    def test_error_log_without_traceback_sends_summary_only(self):
        with patch('utils.telegram.send_to_error') as send_to_error:
            logging.getLogger('core.error_telegram_test').error('Request failed: %s', 'A & B')

        rich_html = send_to_error.call_args.kwargs['rich_html']
        self.assertIn('<p>Request failed: A &amp; B</p>', rich_html)
        self.assertNotIn('<details>', rich_html)

    @override_settings(DEBUG=False, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_error_log_sends_email_to_developer(self):
        logging.getLogger('core.error_email_test').error('Проверка отправки системной ошибки')

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [f'developer@{settings.DOMAIN}'])
        self.assertIn('Проверка отправки системной ошибки', mail.outbox[0].body)


class CoreMiddlewareTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @staticmethod
    def make_user(username='middleware-user') -> User:
        return User.objects.create_user(
            username=username,
            email=f'{username}@example.com',
            phone='+79990001001',
            first_name='Иван',
            last_name='Иванов',
        )

    def test_last_activity_updates_stale_value(self):
        user = self.make_user()
        current_time = timezone.now()
        old_activity = current_time - timedelta(minutes=10)
        User.objects.filter(pk=user.pk).update(last_activity=old_activity)

        request = self.factory.get('/api/user/me')
        request.user = user
        middleware = LastActivityMiddleware(lambda _request: HttpResponse('OK'))

        with patch('core.middlewares.last_activity.timezone.now', return_value=current_time):
            middleware(request)

        user.refresh_from_db()
        self.assertEqual(user.last_activity, current_time)

    def test_last_activity_skips_recent_value(self):
        user = self.make_user(username='recent-activity-user')
        current_time = timezone.now()
        recent_activity = current_time - timedelta(minutes=1)
        User.objects.filter(pk=user.pk).update(last_activity=recent_activity)

        request = self.factory.get('/api/user/me')
        request.user = user
        middleware = LastActivityMiddleware(lambda _request: HttpResponse('OK'))

        with patch('core.middlewares.last_activity.timezone.now', return_value=current_time):
            middleware(request)

        user.refresh_from_db()
        self.assertEqual(user.last_activity, recent_activity)

    def test_request_context_filter_adds_user_id_and_request_id(self):
        user = self.make_user(username='request-log-user')
        request = self.factory.get('/api/test')
        request.user = user
        request.request_id = 'request-id'
        request.client_ip = '127.0.0.1'
        record = logging.LogRecord('django.request', logging.WARNING, __file__, 1, 'Not found', (), None)
        record.request = request

        RequestContextFilter().filter(record)

        self.assertEqual(record.user_id, user.pk)
        self.assertEqual(record.request_id, 'request-id')
        self.assertEqual(record.client_ip, '127.0.0.1')

    def test_request_metadata_middlewares_are_first(self):
        self.assertEqual(
            settings.MIDDLEWARE[:2],
            [
                'core.middlewares.RequestIDMiddleware',
                'core.middlewares.ClientIPMiddleware',
            ],
        )

    def test_server_error_renders_request_metadata(self):
        request = self.factory.get('/broken')
        request.user = AnonymousUser()
        request.request_id = 'request-id'
        request.client_ip = '127.0.0.1'

        response = server_error(request)
        content = response.content.decode()

        self.assertEqual(response.status_code, 500)
        self.assertIn('request-id', content)
        self.assertIn('127.0.0.1', content)
        self.assertLess(content.index('127.0.0.1'), content.index('request-id'))


class APIExceptionHandlerTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def make_request(self):
        request = self.factory.get('/api/test')
        request.request_id = 'request-id'
        request.client_ip = '127.0.0.1'
        request.user = AnonymousUser()
        return request

    def test_api_error_logs_warning_without_traceback_for_client_errors(self):
        request = self.make_request()

        with self.assertLogs('api', level='WARNING') as logs:
            response = exception_handler(request, APIError('Bad request', status_code=400))

        self.assertEqual(response.status_code, 400)
        payload = json.loads(response.content)
        self.assertEqual(
            payload,
            {
                'error': {'code': 'bad_request', 'message': 'Bad request', 'details': None},
                'request_id': 'request-id',
            },
        )
        self.assertNotIn('traceback', response.content.decode())
        self.assertTrue(any('APIError: Bad request' in message for message in logs.output))
        self.assertFalse(any('Traceback' in message for message in logs.output))

    @override_settings(
        DEBUG=False,
        SENTRY_DSN='',
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    )
    def test_server_error_email_contains_traceback_without_settings(self):
        request = self.make_request()

        try:
            raise ValueError('Broken API response')
        except ValueError as exc:
            response = exception_handler(request, exc)

        self.assertEqual(response.status_code, 500)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('Traceback (most recent call last)', mail.outbox[0].body)
        self.assertIn("raise ValueError('Broken API response')", mail.outbox[0].body)
        self.assertNotIn('Settings:', mail.outbox[0].body)
        self.assertNotIn('Installed Applications:', mail.outbox[0].body)

    def test_request_error_without_exception_does_not_send_duplicate_email(self):
        record = logging.LogRecord('django.request', logging.ERROR, __file__, 1, 'Internal Server Error', (), None)

        self.assertFalse(SkipRequestErrorsWithoutTraceback().filter(record))


class UserModelTests(TestCase):
    def test_normalize_email_preserves_gmail_dots(self):
        self.assertEqual(normalize_email(' E.M.A.I.L@Gmail.COM '), 'e.m.a.i.l@gmail.com')
        self.assertEqual(normalize_email('em.ail@example.com'), 'em.ail@example.com')
        self.assertIsNone(normalize_email(None))

    def test_user_save_stops_after_successful_insert(self):
        user = User.objects.create_user(
            username='single-save-user',
            email='single-save-user@example.com',
            phone='+79990002000',
            first_name='Иван',
            last_name='Иванов',
        )

        self.assertTrue(User.objects.filter(pk=user.pk).exists())
        self.assertEqual(User.objects.filter(username='single-save-user').count(), 1)

    def test_user_normalizes_login_fields_on_save(self):
        user = User.objects.create_user(
            username='  MixedCaseUser  ',
            email='  MixedCase@Example.COM  ',
            phone='+79990002001',
            first_name='Иван',
            last_name='Иванов',
        )

        self.assertEqual(user.username, 'mixedcaseuser')
        self.assertEqual(user.email, 'mixedcase@example.com')

        gmail_user = User.objects.create_user(
            username='gmail-normalized',
            email=' E.M.A.I.L@Gmail.COM ',
            phone='+79990002009',
            first_name='Петр',
            last_name='Петров',
        )
        self.assertEqual(gmail_user.email, 'e.m.a.i.l@gmail.com')
        self.assertEqual(filter_by_email(User.objects, 'email@gmail.com').get(), gmail_user)

    def test_user_id_username_must_match_user_id(self):
        user = User(
            id=USER_ID_MIN,
            username=f'user{USER_ID_MIN + 1}',
            phone='+79990002016',
            first_name='Иван',
            last_name='Иванов',
        )
        user.set_unusable_password()

        with self.assertRaisesMessage(ValidationError, 'Данное имя пользователя недоступно'):
            user.full_clean()

        user.username = f'{USER_ID_MIN}user'
        user.full_clean()

    def test_user_retries_generated_id_collision(self):
        User.objects.create_user(
            id=USER_ID_MIN,
            username='existing-user',
            email='existing-generated-id@example.com',
            phone='+79990002002',
            first_name='Иван',
            last_name='Иванов',
        )
        user = User(
            id=USER_ID_MIN,
            username='',
            email='retry-generated-id@example.com',
            phone='+79990002003',
            first_name='Петр',
            last_name='Петров',
        )

        with patch('core.models.generate_user_id', return_value=USER_ID_MIN + 1):
            user.save()

        self.assertEqual(user.id, USER_ID_MIN + 1)
        self.assertEqual(user.username, '79990002003')

    def test_admin_add_form_creates_passwordless_user_from_phone_username(self):
        request = RequestFactory().get('/admin/core/user/add/')
        request.user = User(is_staff=True, is_superuser=True)
        form_class = UserAdmin(User, AdminSite()).get_form(request)

        form = form_class(
            data={
                'last_name': 'Петров',
                'first_name': 'Петр',
                'middle_name': '',
                'username': '',
                'phone': '+79990002010',
                'email': '',
                'city': '',
                'gender': '',
                'usable_password': 'false',
                'password1': '',
                'password2': '',
            }
        )
        self.assertTrue(form.is_valid(), form.errors.as_json())
        user = form.save()

        self.assertEqual(user.username, '79990002010')
        self.assertFalse(user.has_usable_password())

        form = form_class(
            data={
                'last_name': 'Сидоров',
                'first_name': 'Сидор',
                'middle_name': '',
                'username': '7-999-000-20-11',
                'phone': '+79990002011',
                'email': '',
                'city': '',
                'gender': '',
                'usable_password': 'false',
                'password1': '',
                'password2': '',
            }
        )
        self.assertTrue(form.is_valid(), form.errors.as_json())
        user = form.save()

        self.assertEqual(user.username, '79990002011')

    def test_user_login_fields_are_unique_case_insensitively_in_database(self):
        User.objects.create_user(
            username='caseuser',
            email='case@example.com',
            phone='+79990002004',
            first_name='Иван',
            last_name='Иванов',
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.bulk_create(
                [
                    User(
                        username='other-caseuser',
                        email='CASE@example.com',
                        phone='+79990002005',
                        first_name='Петр',
                        last_name='Петров',
                    )
                ]
            )

        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.bulk_create(
                [
                    User(
                        username='CASEUSER',
                        email='case-username@example.com',
                        phone='+79990002006',
                        first_name='Сергей',
                        last_name='Сергеев',
                    )
                ]
            )

    def test_gmail_aliases_are_unique_in_database(self):
        User.objects.create_user(
            username='gmail-user',
            email='email@gmail.com',
            phone='+79990002007',
            first_name='Иван',
            last_name='Иванов',
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.bulk_create(
                [
                    User(
                        username='gmail-alias',
                        email='e.m.a.i.l@gmail.com',
                        phone='+79990002008',
                        first_name='Петр',
                        last_name='Петров',
                    )
                ]
            )

    def test_gmail_alias_validation_preserves_original_email(self):
        User.objects.create_user(
            username='gmail-validation',
            email='e.mail@gmail.com',
            phone='+79990002013',
            first_name='Иван',
            last_name='Иванов',
        )
        alias = User(
            username='gmail-validation-alias',
            email='em.ail@gmail.com',
            phone='+79990002014',
            first_name='Петр',
            last_name='Петров',
        )

        with self.assertRaisesMessage(ValidationError, 'Пользователь с таким EMail уже существует'):
            alias.full_clean()

        self.assertEqual(alias.email, 'em.ail@gmail.com')

    def test_check_unique_rejects_gmail_alias(self):
        User.objects.create_user(
            username='gmail-check',
            email='email@gmail.com',
            phone='+79990002012',
            first_name='Иван',
            last_name='Иванов',
        )

        response = self.client.post(
            '/api/user/check-unique',
            data=json.dumps({'email': 'e.m.a.i.l@gmail.com'}),
            content_type='application/json',
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['email_available'])

    def test_account_adapter_rejects_gmail_alias_as_occupied(self):
        User.objects.create_user(
            username='gmail-account-adapter',
            email='e.mail@gmail.com',
            phone='+79990002015',
            first_name='Иван',
            last_name='Иванов',
        )

        with self.assertRaisesMessage(ValidationError, 'Пользователь с таким EMail уже существует'):
            AccountAdapter().clean_email('em.ail@gmail.com')


class UserAdminActionsTests(TestCase):
    def setUp(self):
        self.site = AdminSite()
        self.admin = UserAdmin(User, self.site)
        self.superuser = User.objects.create_superuser(
            username='admin-actions',
            email='admin-actions@example.com',
            phone='+79990002100',
            first_name='Admin',
            last_name='Actions',
            password='admin-pass',
        )

    def make_request(self, path='/admin/core/user/'):
        request = RequestFactory().post(path)
        request.user = self.superuser
        SessionMiddleware(lambda req: None).process_request(request)
        request._messages = FallbackStorage(request)
        return request

    def test_reset_passwords_action_sets_generated_password_and_enables_password_login(self):
        user = User.objects.create_user(
            username='reset-user',
            email='reset-user@example.com',
            phone='+79990002101',
            first_name='Reset',
            last_name='User',
        )
        user.set_unusable_password()
        user.save(update_fields=['password'])

        with patch('core.admin.generate_password', return_value='NewPass123!') as password_generator:
            self.admin.reset_passwords_for_selected_users(
                self.make_request(),
                User.objects.filter(pk=user.pk),
            )

        user.refresh_from_db()
        self.assertTrue(user.has_usable_password())
        self.assertTrue(user.check_password('NewPass123!'))
        password_generator.assert_called_once_with()

    def test_terminate_all_sessions_action_deletes_allauth_and_django_sessions(self):
        user = User.objects.create_user(
            username='session-user',
            email='session-user@example.com',
            phone='+79990002102',
            first_name='Session',
            last_name='User',
        )
        Session.objects.create(
            session_key='session-user-key',
            session_data='session-data',
            expire_date=timezone.now() + timedelta(days=1),
        )
        UserSession.objects.create(
            user=user,
            ip='127.0.0.1',
            session_key='session-user-key',
            user_agent='test-agent',
        )

        response = self.admin.terminate_all_sessions(
            self.make_request(f'/admin/core/user/{user.pk}/change/'),
            user.pk,
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Session.objects.filter(session_key='session-user-key').exists())
        self.assertFalse(UserSession.objects.filter(user=user).exists())


class CustomUserBackendTests(TestCase):
    def setUp(self):
        self.backend = CustomUserBackend()
        self.user = User.objects.create_user(
            username='auth-user',
            email='auth-user@example.com',
            phone='+79990003001',
            password='secret-password',
            first_name='Иван',
            last_name='Иванов',
        )

    def test_authenticate_accepts_username_email_and_phone(self):
        self.assertEqual(self.backend.authenticate(None, username='AUTH-USER', password='secret-password'), self.user)
        self.assertEqual(
            self.backend.authenticate(None, username=None, password='secret-password', email='AUTH-USER@example.com'),
            self.user,
        )
        self.assertEqual(
            self.backend.authenticate(None, username=None, password='secret-password', phone='+7 (999) 000-30-01'),
            self.user,
        )

    def test_authenticate_returns_none_for_ambiguous_login_match(self):
        with patch('project.backends.User.objects.get', side_effect=User.MultipleObjectsReturned):
            user = self.backend._get_user_by_credentials('ambiguous@example.com')

        self.assertIsNone(user)

    def test_authenticate_accepts_gmail_alias(self):
        self.user.email = 'email@gmail.com'
        self.user.save(update_fields=['email'])

        self.assertEqual(
            self.backend.authenticate(None, username='e.m.a.i.l@gmail.com', password='secret-password'),
            self.user,
        )


class DevToolViewsTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = User.objects.create_user(
            username='dev-superuser',
            email='dev-superuser@example.com',
            phone='+79990004001',
        )
        self.superuser.is_staff = True
        self.superuser.is_superuser = True
        self.superuser.save(update_fields=['is_staff', 'is_superuser'])

    @staticmethod
    def _attach_message_storage(request):
        SessionMiddleware(lambda req: None).process_request(request)
        request._messages = FallbackStorage(request)

    @override_settings(DEV_PAGES=True)
    def test_debug_index_is_available_for_superuser(self):
        request = self.factory.get('/dev/')
        request.user = self.superuser
        context = {'system': {'environment': 'test'}, 'checks': []}

        with patch('core.views.get_dev_health_context', return_value=context):
            response = debug_index(request)
            response.render()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.template_name, 'dev/index.html')
        self.assertEqual(response.context_data['system'], context['system'])
        self.assertIn('phone_auth_reset_form', response.context_data)
        self.assertIn(b'/dev/ws/', response.content)

    @override_settings(DEV_PAGES=True)
    def test_debug_websocket_console_is_available_for_superuser(self):
        request = self.factory.get('/dev/ws/')
        request.user = self.superuser

        response = debug_websocket_console(request)
        response.render()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.template_name, 'dev/websocket_console.html')
        self.assertIn(b'/ws/chat/', response.content)

    @override_settings(DEV_PAGES=True)
    def test_debug_index_forbids_anonymous_user(self):
        request = self.factory.get('/dev/')
        request.user = AnonymousUser()

        response = debug_index(request)

        self.assertEqual(response.status_code, 403)

    def test_dev_check_does_not_expose_exception_message(self):
        def fail():
            raise RuntimeError('redis://:secret@internal-host:6379')

        result = _run_dev_check('Redis', fail)

        self.assertEqual(result['status'], 'error')
        self.assertEqual(result['details'], 'RuntimeError')

    @override_settings(DEV_PAGES=True)
    def test_debug_db_audit_is_available_for_superuser_when_dev_pages_enabled(self):
        """Проверяет доступность страницы аудита БД суперюзеру при включённых dev-страницах."""

        request = self.factory.get('/dev/db-audit/')
        request.user = self.superuser

        with patch('core.views.get_db_audit_context', return_value={'overview': {'database_name': 'test'}}):
            response = debug_db_audit(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.template_name, 'dev/db_audit.html')
        self.assertEqual(response.context_data['overview']['database_name'], 'test')

    @override_settings(DEV_PAGES=True)
    def test_debug_db_audit_forbids_non_superuser_even_with_dev_pages_enabled(self):
        """DEV_PAGES не даёт доступа к аудиту БД: staff без superuser получает 403."""

        staff = User.objects.create_user(
            username='dev-staff',
            email='dev-staff@example.com',
            phone='+79990004002',
        )
        staff.is_staff = True
        staff.save(update_fields=['is_staff'])

        request = self.factory.get('/dev/db-audit/')
        request.user = staff

        response = debug_db_audit(request)

        self.assertEqual(response.status_code, 403)

    @override_settings(DEV_PAGES=True)
    def test_debug_db_audit_forbids_anonymous_user(self):
        """Проверяет запрет dev-аудита БД для анонима даже при включённых dev-страницах."""

        request = self.factory.get('/dev/db-audit/')
        request.user = AnonymousUser()

        response = debug_db_audit(request)

        self.assertEqual(response.status_code, 403)

    @override_settings(DEV_PAGES=False)
    def test_debug_db_audit_is_hidden_when_dev_pages_disabled(self):
        """Проверяет, что dev-аудит БД отдаёт 404 при выключенном DEV_PAGES (даже суперюзеру)."""

        request = self.factory.get('/dev/db-audit/')
        request.user = self.superuser

        with self.assertRaises(Http404):
            debug_db_audit(request)

    @override_settings(DEV_PAGES=True)
    def test_debug_db_vacuum_full_requires_post(self):
        """Проверяет, что VACUUM FULL нельзя запустить GET-запросом."""

        request = self.factory.get('/dev/db-audit/vacuum-full/')
        request.user = self.superuser

        response = debug_db_vacuum_full(request)

        self.assertEqual(response.status_code, 405)

    @override_settings(DEV_PAGES=True)
    def test_debug_db_vacuum_full_requires_confirmation(self):
        """Проверяет защиту VACUUM FULL от запуска без точного подтверждения."""

        request = self.factory.post('/dev/db-audit/vacuum-full/', {'confirmation': 'wrong'})
        request.user = self.superuser
        self._attach_message_storage(request)

        with patch('core.views.run_vacuum_full_freeze_analyze') as vacuum_full:
            response = debug_db_vacuum_full(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/dev/db-audit/')
        vacuum_full.assert_not_called()

    @override_settings(DEV_PAGES=True)
    def test_debug_db_vacuum_full_runs_after_confirmation(self):
        """Проверяет запуск VACUUM FULL только после точного подтверждения."""

        request = self.factory.post('/dev/db-audit/vacuum-full/', {'confirmation': VACUUM_FULL_CONFIRMATION})
        request.user = self.superuser
        self._attach_message_storage(request)

        with patch('core.views.run_vacuum_full_freeze_analyze') as vacuum_full:
            response = debug_db_vacuum_full(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/dev/db-audit/')
        vacuum_full.assert_called_once_with()

    @override_settings(DEV_PAGES=True)
    def test_debug_db_reset_stats_requires_post(self):
        """Проверяет, что сброс статистики БД нельзя запустить GET-запросом."""

        request = self.factory.get('/dev/db-audit/reset-stats/')
        request.user = self.superuser

        response = debug_db_reset_stats(request)

        self.assertEqual(response.status_code, 405)

    @override_settings(DEV_PAGES=True)
    def test_debug_db_reset_stats_requires_confirmation(self):
        """Проверяет защиту сброса статистики БД от запуска без точного подтверждения."""

        request = self.factory.post('/dev/db-audit/reset-stats/', {'confirmation': 'wrong'})
        request.user = self.superuser
        self._attach_message_storage(request)

        with patch('core.views.reset_database_statistics') as reset_stats:
            response = debug_db_reset_stats(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/dev/db-audit/')
        reset_stats.assert_not_called()

    @override_settings(DEV_PAGES=True)
    def test_debug_db_reset_stats_runs_after_confirmation(self):
        """Проверяет запуск сброса статистики БД только после точного подтверждения."""

        request = self.factory.post('/dev/db-audit/reset-stats/', {'confirmation': STATS_RESET_CONFIRMATION})
        request.user = self.superuser
        self._attach_message_storage(request)

        with patch('core.views.reset_database_statistics') as reset_stats:
            response = debug_db_reset_stats(request)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, '/dev/db-audit/')
        reset_stats.assert_called_once_with()


class AdminSocialLoginTemplateTagTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _create_social_app(self, provider):
        request = self.factory.get('/admin/login/')
        app = SocialApp.objects.create(provider=provider, name=provider, client_id='client-id', secret='secret')
        app.sites.add(Site.objects.get_current(request))
        return app

    def test_admin_login_page_hides_unconfigured_social_buttons(self):
        """Проверяет, что админка не показывает кнопки соцлогина без настроенных SocialApp."""

        response = self.client.get('/admin/login/', {'next': '/admin/'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'ВКонтакте')
        self.assertNotContains(response, 'Яндекс')

    def test_admin_login_page_renders_configured_social_buttons(self):
        """Проверяет показ кнопок VK и Яндекса на странице логина админки после настройки SocialApp."""

        self._create_social_app('vk')
        self._create_social_app('yandex')

        response = self.client.get('/admin/login/', {'next': '/admin/'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'ВКонтакте')
        self.assertContains(response, 'Яндекс')

    def test_safe_provider_login_url_is_empty_without_site_app(self):
        """Проверяет безопасный пустой URL для провайдера без SocialApp на текущем сайте."""

        request = self.factory.get('/admin/login/', {'next': '/admin/'})

        url = safe_provider_login_url({'request': request}, 'vk', process='login', next='/admin/')

        self.assertEqual(url, '')

    def test_safe_provider_login_url_returns_url_for_bound_site_app(self):
        """Проверяет построение URL соцлогина для SocialApp, привязанного к текущему сайту."""

        request = self.factory.get('/admin/login/', {'next': '/admin/'})
        app = SocialApp.objects.create(provider='vk', name='vk', client_id='client-id', secret='secret')
        app.sites.add(Site.objects.get_current(request))

        url = safe_provider_login_url({'request': request}, 'vk', process='login', next='/admin/')

        self.assertIn('/accounts/vk/login/', url)
        self.assertIn('process=login', url)
        self.assertIn('next=%2Fadmin%2F', url)

    def test_yandex_login_redirect_forces_account_choice_and_phone_scope(self):
        """Проверяет OAuth redirect Яндекса с force_confirm и scope для телефона."""

        app = self._create_social_app('yandex')
        app.settings = {
            'scope': ['login:info', 'login:email', 'login:phone'],
            'auth_params': {'force_confirm': 'yes'},
            'verified_email': True,
        }
        app.save(update_fields=['settings'])

        response = self.client.get('/accounts/yandex/login/', {'process': 'login', 'next': '/admin/'}, secure=True)

        self.assertEqual(response.status_code, 302)
        location = urlparse(response['Location'])
        query = parse_qs(location.query)
        self.assertEqual(location.netloc, 'oauth.yandex.ru')
        self.assertEqual(query.get('force_confirm'), ['yes'])
        self.assertEqual(set(query['scope'][0].split()), {'login:info', 'login:email', 'login:phone'})


class AdminDashboardTests(TestCase):
    def create_city(self):
        country = Country.objects.create(name='Россия', iso_code='RU')
        district = District.objects.create(name='Уральский')
        region = Region.objects.create(
            country=country,
            district=district,
            name='Свердловская область',
            iso_code='RU-SVE',
        )
        return City.objects.create(
            region=region,
            name='Екатеринбург',
            location=Point(x=60.6057, y=56.8389, srid=settings.SRID),
        )

    def test_admin_index_renders_dashboard_for_superuser(self):
        user = User.objects.create_superuser(
            username='dashboard-admin',
            email='dashboard-admin@example.com',
            password='password',
            first_name='Dashboard',
            last_name='Admin',
            phone='+79990004001',
        )
        self.client.force_login(user)

        response = self.client.get('/admin/', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Рабочее место ПВЗ')
        self.assertContains(response, 'Поиск заказа')
        self.assertContains(response, 'Нет доступных сетевых ПВЗ')

    def test_admin_index_uses_user_pickup_scope_for_staff(self):
        user = User.objects.create_user(
            username='seller-dashboard-staff',
            email='seller-dashboard-staff@example.com',
            password='password',
            first_name='Seller',
            last_name='Staff',
            phone='+79990004002',
            is_staff=True,
        )
        Seller.objects.create(
            owner=user,
            name='Dashboard seller',
            slug='dashboard-seller',
            inn='1234567890',
            kpp='123456789',
            ogrn='1234567890123',
        )
        city = self.create_city()
        PickupPoint.objects.create(
            owner=user,
            city=city,
            name='Dashboard pickup point',
            slug='dashboard-pickup-point',
            address='Dashboard pickup address',
            location=Point(x=37.6173, y=55.7558, srid=4326),
        )
        self.client.force_login(user)

        response = self.client.get('/admin/', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Рабочее место ПВЗ')
        self.assertContains(response, 'Dashboard pickup point')
        self.assertContains(response, reverse('admin:pickup_pickuppoint_statistics'))
        self.assertNotContains(response, 'Динамика платформы')


class SocialAccountAdapterTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def make_request(self):
        request = self.factory.get('/')
        request.user = AnonymousUser()
        request.client_ip = '127.0.0.1'
        SessionMiddleware(lambda req: None).process_request(request)
        return request

    def make_sociallogin(self, provider_class, response, provider_id):
        request = self.make_request()
        app = SocialApp.objects.create(
            provider=provider_id,
            name=provider_id,
            client_id='client-id',
            secret='secret',
            settings={'verified_email': True},
        )
        app.sites.add(Site.objects.get_current(request))
        with context.request_context(request):
            provider = provider_class(request=request, app=app)
            with patch('project.adapters._download_avatar_content', return_value=None):
                sociallogin = provider.sociallogin_from_response(request, response)
        return request, sociallogin

    def test_yandex_email_and_phone_are_extracted_and_trusted(self):
        """Проверяет извлечение и доверенную верификацию email/phone из ответа Яндекса."""

        request, sociallogin = self.make_sociallogin(
            YandexProvider,
            {
                'id': 'yandex-user-1',
                'display_name': 'ivan',
                'first_name': 'Иван',
                'last_name': 'Иванов',
                'default_email': 'Ivan@yandex.ru',
                'emails': ['Ivan@yandex.ru'],
                'default_phone': {'number': '+7 999 000-00-01'},
            },
            'yandex',
        )

        with context.request_context(request):
            self.assertEqual(extract_email_from_sociallogin(sociallogin), 'ivan@yandex.ru')
            self.assertEqual(extract_phone_from_sociallogin(sociallogin), '+79990000001')
            self.assertEqual(sociallogin.phone, '+79990000001')
            self.assertTrue(sociallogin.phone_verified)
            self.assertTrue(sociallogin.email_addresses[0].verified)

    def test_yandex_profile_fields_are_extracted(self):
        """Проверяет извлечение дня рождения, пола и avatar URL из профиля Яндекса."""

        request, sociallogin = self.make_sociallogin(
            YandexProvider,
            {
                'id': 'yandex-user-profile',
                'display_name': 'senior.smitix',
                'first_name': 'Андрей',
                'last_name': 'Марченко',
                'default_email': 'senior.smitix@yandex.ru',
                'emails': ['senior.smitix@yandex.ru'],
                'birthday': '2001-02-01',
                'default_avatar_id': '6218514/aP1HlvrBt9dQIq1SSf1TuTFQ-1',
                'is_avatar_empty': False,
                'sex': 'male',
            },
            'yandex',
        )

        with context.request_context(request):
            self.assertEqual(extract_birthday_from_sociallogin(sociallogin), date(2001, 2, 1))
            self.assertEqual(extract_gender_from_sociallogin(sociallogin), User.Gender.MALE)
            self.assertEqual(
                extract_avatar_url_from_sociallogin(sociallogin),
                'https://avatars.yandex.net/get-yapic/6218514/aP1HlvrBt9dQIq1SSf1TuTFQ-1/islands-200',
            )

    def test_vk_email_and_phone_are_extracted_and_trusted(self):
        """Проверяет извлечение и доверенную верификацию email/phone из ответа VK."""

        request, sociallogin = self.make_sociallogin(
            VKProvider,
            {
                'user_id': 'vk-user-1',
                'screen_name': 'ivan_vk',
                'first_name': 'Иван',
                'last_name': 'Иванов',
                'email': 'vk@example.com',
                'phone': '+7 999 000-00-02',
            },
            'vk',
        )

        with context.request_context(request):
            self.assertEqual(extract_email_from_sociallogin(sociallogin), 'vk@example.com')
            self.assertEqual(extract_phone_from_sociallogin(sociallogin), '+79990000002')
            self.assertEqual(sociallogin.phone, '+79990000002')
            self.assertTrue(sociallogin.phone_verified)
            self.assertTrue(sociallogin.email_addresses[0].verified)

    def test_vk_profile_fields_are_extracted(self):
        """Проверяет извлечение дня рождения, пола и avatar URL из профиля VK."""

        avatar_url = 'https://sun9-70.vkuserphoto.ru/s/v1/ig2/avatar.jpg?quality=95&as=32x32,48x48,72x72'
        request, sociallogin = self.make_sociallogin(
            VKProvider,
            {
                'user_id': 'vk-user-profile',
                'first_name': 'Андрей',
                'last_name': 'Марченко',
                'email': 'mr.smitix@gmail.com',
                'phone': '79923361434',
                'birthday': '01.02.2001',
                'avatar': avatar_url,
                'sex': 2,
            },
            'vk',
        )

        with context.request_context(request):
            self.assertEqual(extract_email_from_sociallogin(sociallogin), 'mr.smitix@gmail.com')
            self.assertEqual(extract_birthday_from_sociallogin(sociallogin), date(2001, 2, 1))
            self.assertEqual(extract_gender_from_sociallogin(sociallogin), User.Gender.MALE)
            self.assertEqual(extract_avatar_url_from_sociallogin(sociallogin), avatar_url)

            sociallogin.account.extra_data['sex'] = 1
            self.assertEqual(extract_gender_from_sociallogin(sociallogin), User.Gender.FEMALE)

    def test_social_signup_creates_user_without_pending_signup_form(self):
        """Проверяет автоматическое создание пользователя из доверенных соцданных без signup form."""

        request, sociallogin = self.make_sociallogin(
            YandexProvider,
            {
                'id': 'yandex-user-2',
                'display_name': 'petrov',
                'first_name': 'Петр',
                'last_name': 'Петров',
                'default_email': 'petrov@yandex.ru',
                'emails': ['petrov@yandex.ru'],
                'default_phone': {'number': '+7 999 000-00-03'},
                'birthday': '2001-02-01',
                'sex': 'male',
            },
            'yandex',
        )

        with context.request_context(request):
            adapter = SocialAccountAdapter()
            self.assertTrue(adapter.is_open_for_signup(request, sociallogin))
            self.assertTrue(adapter.is_auto_signup_allowed(request, sociallogin))
            user = adapter.save_user(request, sociallogin)

        user.refresh_from_db()
        email_address = EmailAddress.objects.get(user=user)
        self.assertEqual(user.email, 'petrov@yandex.ru')
        self.assertEqual(str(user.phone), '+79990000003')
        self.assertIsNotNone(user.phone_verified_at)
        self.assertEqual(user.gender, User.Gender.MALE)
        self.assertEqual(user.birthday, date(2001, 2, 1))
        self.assertEqual(email_address.email, 'petrov@yandex.ru')
        self.assertTrue(email_address.primary)
        self.assertTrue(email_address.verified)
        self.assertTrue(SocialAccount.objects.filter(user=user, provider='yandex', uid='yandex-user-2').exists())

    def test_social_signup_generates_unique_username_when_provider_username_is_taken(self):
        """Проверяет генерацию свободного username, если username провайдера уже занят."""

        User.objects.create_user(
            username='petrov',
            email='occupied-username@example.com',
            phone='+79990000009',
            first_name='Петр',
            last_name='Петров',
        )
        request, sociallogin = self.make_sociallogin(
            YandexProvider,
            {
                'id': 'yandex-user-username',
                'login': 'petrov',
                'display_name': 'petrov',
                'first_name': 'Петр',
                'last_name': 'Петров',
                'default_email': 'petrov-unique@yandex.ru',
                'emails': ['petrov-unique@yandex.ru'],
                'default_phone': {'number': '+7 999 000-00-10'},
            },
            'yandex',
        )

        with context.request_context(request):
            user = SocialAccountAdapter().save_user(request, sociallogin)

        user.refresh_from_db()
        self.assertEqual(user.username, 'petrov-2')
        self.assertEqual(user.email, 'petrov-unique@yandex.ru')

    def test_existing_user_is_connected_by_trusted_social_data_without_duplicate(self):
        """Проверяет привязку соцаккаунта к найденному пользователю без создания дубля."""

        user = User.objects.create_user(
            username='existing',
            email='existing@example.com',
            phone='+79990000004',
            first_name='Иван',
            last_name='Иванов',
        )

        request, sociallogin = self.make_sociallogin(
            VKProvider,
            {
                'user_id': 'vk-user-2',
                'screen_name': 'existing_vk',
                'first_name': 'Иван',
                'last_name': 'Иванов',
                'email': 'existing@example.com',
                'phone': '+7 999 000-00-04',
                'birthday': '01.02.2001',
                'sex': 2,
            },
            'vk',
        )

        with context.request_context(request):
            sociallogin.lookup()
            SocialAccountAdapter().pre_social_login(request, sociallogin)

        user.refresh_from_db()
        self.assertEqual(User.objects.count(), 1)
        self.assertIsNotNone(user.phone_verified_at)
        self.assertEqual(user.gender, User.Gender.MALE)
        self.assertEqual(user.birthday, date(2001, 2, 1))
        self.assertTrue(SocialAccount.objects.filter(user=user, provider='vk', uid='vk-user-2').exists())

    def test_social_data_updates_missing_profile_fields(self):
        """Проверяет дозаполнение пустых профильных полей из соцаккаунта."""

        user = User.objects.create_user(
            username='profile-missing',
            email='profile-missing@example.com',
            phone='+79990000007',
            first_name='Иван',
            last_name='Иванов',
        )
        user.phone_verified_at = timezone.now()
        request, sociallogin = self.make_sociallogin(
            VKProvider,
            {
                'user_id': 'vk-user-4',
                'first_name': 'Иван',
                'last_name': 'Иванов',
                'email': 'profile-missing@example.com',
                'phone': '+7 999 000-00-07',
                'birthday': '01.02.2001',
                'avatar': 'https://sun9-70.vkuserphoto.ru/avatar.jpg',
                'sex': 2,
            },
            'vk',
        )

        with context.request_context(request):
            with patch('project.adapters._download_avatar_content') as download_avatar:
                download_avatar.return_value = ContentFile(b'avatar', name='social-avatar.jpg')
                update_fields = SocialAccountAdapter()._apply_social_data(user=user, sociallogin=sociallogin)

        self.assertEqual(user.gender, User.Gender.MALE)
        self.assertEqual(user.birthday, date(2001, 2, 1))
        self.assertEqual(user.avatar.name, 'social-avatar.jpg')
        self.assertCountEqual(update_fields, ['gender', 'birthday', 'avatar'])

    def test_social_data_does_not_overwrite_existing_profile_fields(self):
        """Проверяет, что соцданные не перетирают уже заполненный профиль пользователя."""

        user = User.objects.create_user(
            username='profile-filled',
            email='profile-filled@example.com',
            phone='+79990000008',
            first_name='Мария',
            last_name='Иванова',
        )
        user.gender = User.Gender.FEMALE
        user.birthday = date(1990, 1, 1)
        user.avatar = 'existing/avatar.jpg'
        user.phone_verified_at = timezone.now()
        request, sociallogin = self.make_sociallogin(
            YandexProvider,
            {
                'id': 'yandex-user-4',
                'display_name': 'profile_filled',
                'first_name': 'Мария',
                'last_name': 'Иванова',
                'default_email': 'profile-filled@yandex.ru',
                'emails': ['profile-filled@yandex.ru'],
                'default_phone': {'number': '+7 999 000-00-08'},
                'birthday': '2001-02-01',
                'default_avatar_id': 'avatar-id',
                'sex': 'male',
            },
            'yandex',
        )

        with context.request_context(request):
            with patch('project.adapters._download_avatar_content') as download_avatar:
                update_fields = SocialAccountAdapter()._apply_social_data(user=user, sociallogin=sociallogin)

        self.assertEqual(user.gender, User.Gender.FEMALE)
        self.assertEqual(user.birthday, date(1990, 1, 1))
        self.assertEqual(user.avatar.name, 'existing/avatar.jpg')
        self.assertEqual(update_fields, [])
        download_avatar.assert_not_called()

    def test_social_signup_without_phone_is_closed(self):
        """Проверяет отказ в автосоциализации без обязательного телефона и уведомление разработчика."""

        request, sociallogin = self.make_sociallogin(
            YandexProvider,
            {
                'id': 'yandex-user-3',
                'display_name': 'no_phone',
                'first_name': 'Иван',
                'last_name': 'Иванов',
                'default_email': 'no-phone@example.com',
                'emails': ['no-phone@example.com'],
            },
            'yandex',
        )

        with context.request_context(request):
            with patch('project.adapters.send_message_to_developer') as send_message:
                with self.assertLogs('project.adapters', level='WARNING') as logs:
                    adapter = SocialAccountAdapter()
                    self.assertFalse(adapter.is_open_for_signup(request, sociallogin))
                    self.assertFalse(adapter.is_auto_signup_allowed(request, sociallogin))

        send_message.assert_called_once()
        self.assertIn('missing_phone', send_message.call_args.args[0])
        self.assertTrue(any('Соц. авторизация не прошла автоматическую регистрацию' in line for line in logs.output))

    def test_social_signup_with_email_phone_conflict_is_closed(self):
        """Проверяет отказ при конфликте, когда email и phone принадлежат разным пользователям."""

        User.objects.create_user(
            username='email-owner',
            email='conflict@example.com',
            phone='+79990000005',
            first_name='Иван',
            last_name='Иванов',
        )
        User.objects.create_user(
            username='phone-owner',
            email='other@example.com',
            phone='+79990000006',
            first_name='Петр',
            last_name='Петров',
        )
        request, sociallogin = self.make_sociallogin(
            VKProvider,
            {
                'user_id': 'vk-user-3',
                'screen_name': 'conflict_vk',
                'first_name': 'Иван',
                'last_name': 'Иванов',
                'email': 'conflict@example.com',
                'phone': '+7 999 000-00-06',
            },
            'vk',
        )

        with context.request_context(request):
            with patch('project.adapters.send_message_to_developer') as send_message:
                adapter = SocialAccountAdapter()
                self.assertIsNone(SocialAccount.objects.filter(provider='vk', uid='vk-user-3').first())
                self.assertFalse(adapter.is_open_for_signup(request, sociallogin))
                self.assertFalse(adapter.is_auto_signup_allowed(request, sociallogin))

        send_message.assert_called_once()
        self.assertIn('email_phone_match_different_users', send_message.call_args.args[0])

    def test_foreign_email_rejected_gmail(self):
        """Проверяет отказ регистрации с почтой @gmail.com"""
        request, sociallogin = self.make_sociallogin(
            YandexProvider,
            {
                'id': 'yandex-gmail',
                'display_name': 'gmail_user',
                'first_name': 'Иван',
                'last_name': 'Иванов',
                'default_email': 'user@gmail.com',
                'emails': ['user@gmail.com'],
                'default_phone': {'number': '+7 999 000-00-11'},
            },
            'yandex',
        )
        with context.request_context(request):
            adapter = SocialAccountAdapter()
            self.assertFalse(adapter.is_open_for_signup(request, sociallogin))
            self.assertFalse(adapter.is_auto_signup_allowed(request, sociallogin))

    def test_foreign_email_rejected_icloud(self):
        """Проверяет отказ регистрации с почтой @icloud.com"""
        request, sociallogin = self.make_sociallogin(
            YandexProvider,
            {
                'id': 'yandex-icloud',
                'display_name': 'icloud_user',
                'first_name': 'Петр',
                'last_name': 'Петров',
                'default_email': 'user@icloud.com',
                'emails': ['user@icloud.com'],
                'default_phone': {'number': '+7 999 000-00-12'},
            },
            'yandex',
        )
        with context.request_context(request):
            adapter = SocialAccountAdapter()
            self.assertFalse(adapter.is_open_for_signup(request, sociallogin))
            self.assertFalse(adapter.is_auto_signup_allowed(request, sociallogin))

    def test_social_avatar_url_rejects_untrusted_host(self):
        """Проверяет, что avatar URL принимается только с ожидаемых доменов провайдера."""

        request, sociallogin = self.make_sociallogin(
            VKProvider,
            {
                'user_id': 'vk-user-untrusted-avatar',
                'first_name': 'Иван',
                'last_name': 'Иванов',
                'email': 'untrusted-avatar@example.com',
                'phone': '+7 999 000-00-11',
                'avatar': 'https://example.com/avatar.jpg',
            },
            'vk',
        )

        with context.request_context(request):
            self.assertIsNone(extract_avatar_url_from_sociallogin(sociallogin))

    @override_settings(SOCIAL_AVATAR_DOWNLOAD_TIMEOUT=3, SOCIAL_AVATAR_MAX_BYTES=4)
    def test_social_avatar_download_enforces_timeout_and_size_limit(self):
        """Проверяет timeout и ограничение размера при загрузке аватара соц. профиля."""

        class FakeResponse:
            headers = {}

            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def iter_content(chunk_size):
                yield b'123'
                yield b'45'

        class FakeSession:
            get_kwargs = None

            def __enter__(self):
                return self

            @staticmethod
            def __exit__(*args):
                return None

            def get(self, url, **kwargs):
                self.get_kwargs = kwargs
                return FakeResponse()

        class FakeAdapter:
            def __init__(self):
                self.session = FakeSession()

            def get_requests_session(self):
                return self.session

        adapter = FakeAdapter()

        content = _download_avatar_content(adapter, 'https://sun9-70.vkuserphoto.ru/avatar.jpg')

        self.assertIsNone(content)
        self.assertEqual(adapter.session.get_kwargs, {'stream': True, 'timeout': 3})


class AccountPhoneLoginCodeTests(TestCase):
    def test_user_can_log_in_with_code_sent_by_sms(self):
        user = User.objects.create_user(
            username='79991112244',
            phone='+79991112244',
            first_name='Иван',
            last_name='Иванов',
        )

        with (
            patch('project.phone_auth.generate_easy_numeric_code', return_value='123-123'),
            patch('project.phone_auth.send_sms_message', return_value=True) as send_sms,
        ):
            response = self.client.post(
                reverse('account_request_login_code'),
                {'phone': str(user.phone)},
                secure=True,
            )

        self.assertRedirects(response, reverse('account_confirm_login_code'), fetch_redirect_response=False)
        send_sms.assert_called_once()
        self.assertIn('123123', send_sms.call_args.kwargs['text'])

        response = self.client.post(reverse('account_confirm_login_code'), {'code': '123123'}, secure=True)

        self.assertTrue(response.wsgi_request.user.is_authenticated)
        user.refresh_from_db()
        self.assertIsNotNone(user.phone_verified_at)

    def test_login_code_request_fails_when_sms_delivery_fails(self):
        user = User.objects.create_user(
            username='79991112245',
            phone='+79991112245',
            first_name='Иван',
            last_name='Иванов',
        )

        with (
            patch('project.phone_auth.send_sms_message', return_value=False),
            self.assertRaisesMessage(RuntimeError, 'Не удалось отправить код подтверждения'),
        ):
            self.client.post(
                reverse('account_request_login_code'),
                {'phone': str(user.phone)},
                secure=True,
            )


class AccountSignupTests(TestCase):
    def test_old_signup_is_closed(self):
        response = self.client.get(reverse('account_signup'), secure=True)
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        self.assertFalse(User.objects.exists())

        response = self.client.post(
            '/_allauth/browser/v1/auth/signup',
            {'phone': '+79991112233', 'password': 'Strong-pass-2026', 'first_name': 'Иван', 'last_name': 'Иванов'},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.exists())


class UserEmailOptionalTests(TestCase):
    """Пользователи без email: создание, логин, отображение"""

    def test_user_can_add_email_after_signup(self):
        user = User.objects.create_user(
            username='add-email-later',
            first_name='Иван',
            last_name='Петров',
            phone='+79991112222',
        )
        self.client.force_login(user)

        response = self.client.post(
            reverse('account_email'),
            {'email': 'later@yandex.ru', 'action_add': '1'},
            secure=True,
        )

        self.assertRedirects(response, reverse('account_email'), fetch_redirect_response=False)
        self.assertTrue(EmailAddress.objects.filter(user=user, email='later@yandex.ru', verified=False).exists())

    def test_create_user_without_email(self):
        """Пользователь создаётся без email"""
        user = User.objects.create_user(
            username='noemail_user',
            first_name='Иван',
            last_name='Петров',
            phone='+79991112233',
        )
        # create_user приводит None → '', normalize_login_fields → None
        self.assertIsNone(user.email)
        self.assertEqual(user.phone, '+79991112233')

    def test_create_user_empty_email_becomes_null(self):
        """Пустая строка email превращается в None через normalize_login_fields"""
        user = User.objects.create_user(
            username='empty_email',
            first_name='Пётр',
            last_name='Сидоров',
            phone='+79991112244',
        )
        self.assertIsNone(user.email)

    def test_normalize_email_does_not_crash_on_none(self):
        """normalize_login_fields не падает когда email=None"""
        user = User(username='test_norm', email=None, phone='+79991112255')
        user.normalize_login_fields()
        self.assertIsNone(user.email)

    def test_multiple_users_without_email_allowed(self):
        """Несколько пользователей с email=None — нет конфликта уникальности"""
        User.objects.create_user(
            username='null_email_1',
            first_name='A',
            last_name='B',
            phone='+79991112266',
        )
        User.objects.create_user(
            username='null_email_2',
            first_name='C',
            last_name='D',
            phone='+79991112277',
        )
        self.assertEqual(User.objects.filter(email__isnull=True).count(), 2)

    def test_login_without_email_via_username(self):
        """Вход по username работает без email"""
        User.objects.create_user(
            username='nophone_login',
            first_name='X',
            last_name='Y',
            phone='+79991112288',
            password='testpass123',
        )
        logged_in = self.client.login(username='nophone_login', password='testpass123')
        self.assertTrue(logged_in)

    def test_user_display_handles_none_email(self):
        """ACCOUNT_USER_DISPLAY не падает при email=None"""
        from project.settings import ACCOUNT_USER_DISPLAY

        user = User(first_name='Анна', last_name='Смирнова', email=None)
        display = ACCOUNT_USER_DISPLAY(user)
        self.assertEqual(display, 'Смирнова Анна')
        self.assertNotIn('@', display)

    def test_user_display_with_email(self):
        """С email отображается нормально"""
        from project.settings import ACCOUNT_USER_DISPLAY

        user = User(first_name='Борис', last_name='Иванов', email='boris@test.ru')
        display = ACCOUNT_USER_DISPLAY(user)
        self.assertIn('boris@test.ru', display)

    def test_phone_becomes_username(self):
        """Если username не задан, номер телефона становится логином"""
        user = User(
            first_name='Тест',
            last_name='Тестов',
            phone='+79991112299',
        )
        user.set_unusable_password()
        user.save()
        self.assertEqual(user.username, '79991112299')

    def test_existing_username_not_overwritten(self):
        """Явно заданный username не перезаписывается телефоном"""
        user = User.objects.create_user(
            username='my_custom_login',
            first_name='A',
            last_name='B',
            phone='+79991113300',
        )
        self.assertEqual(user.username, 'my_custom_login')

    def test_phone_username_fallback_to_userid(self):
        """Если телефон не задан — fallback на user{id}"""
        user = User(
            first_name='NoPhone',
            last_name='User',
        )
        user.set_unusable_password()
        user.save()
        self.assertTrue(user.username.startswith('user'))


@override_settings(
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    }
)
class AllauthTemplateTests(TestCase):
    def test_login_uses_dvig_unfold_layout(self):
        response = self.client.get(reverse('account_login'), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'ДВИГ.РУ')
        self.assertContains(response, 'unfold/css/styles.css')
        self.assertContains(response, 'allauth-entrance-inner')
        self.assertNotContains(response, 'max-w-md')
        self.assertNotContains(response, 'django-allauth')
        self.assertNotContains(response, 'cdn.jsdelivr.net/npm/bootstrap')

    def test_account_settings_use_unfold_navigation(self):
        user = User.objects.create_user(
            username='account-layout',
            email='account-layout@example.com',
            phone='+79991113311',
            password='testpass123',
        )
        self.client.force_login(user)

        response = self.client.get(reverse('account_email'), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Настройки профиля')
        self.assertContains(response, 'unfold/css/allauth.css')

    def test_login_redirects_to_email_settings(self):
        user = User.objects.create_user(
            username='login-redirect',
            email='login-redirect@example.com',
            phone='+79991113312',
            phone_verified_at=timezone.now(),
            password='testpass123',
        )
        EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)

        response = self.client.post(
            reverse('account_login'),
            {'login': user.username, 'password': 'testpass123'},
            secure=True,
        )

        self.assertRedirects(response, reverse('account_email'), fetch_redirect_response=False)


class StaffNewsTests(TestCase):
    """Новости для сотрудников: публикация, push, плашка unread/mark-read."""

    @staticmethod
    def make_user(username: str, *, is_staff: bool = True, is_active: bool = True, phone_suffix: str = '01') -> User:
        user = User.objects.create_user(
            username=username,
            email=f'{username}@example.com',
            phone=f'+799900033{phone_suffix}',
        )
        user.is_staff = is_staff
        user.is_active = is_active
        user.save(update_fields=['is_staff', 'is_active'])
        return user

    def setUp(self):
        from core.models import StaffNews

        self.staff = self.make_user('staff-one', phone_suffix='01')
        self.staff_two = self.make_user('staff-two', phone_suffix='02')
        self.non_staff = self.make_user('customer', is_staff=False, phone_suffix='03')
        self.inactive_staff = self.make_user('fired', is_active=False, phone_suffix='04')

        self.news = StaffNews.objects.create(title='Обновление', body='Вышла новая версия админки')

    def test_send_pushes_only_to_active_staff(self):
        from core.models import StaffNewsStatusChoices
        from core.services.staff_news import send_staff_news

        with patch('services.webpush.services.send_user_push') as send_mock:
            send_mock.side_effect = lambda user_id, payload: 1 if user_id == self.staff.pk else 0
            result = send_staff_news(self.news.pk)

        notified_ids = {call.args[0] for call in send_mock.call_args_list}
        self.assertEqual(notified_ids, {self.staff.pk, self.staff_two.pk})
        self.assertEqual(result, {'sent': 1, 'skipped': 1, 'already_processed': False})

        self.news.refresh_from_db()
        self.assertEqual(self.news.status, StaffNewsStatusChoices.SENT)
        self.assertIsNotNone(self.news.sent_at)
        self.assertEqual(self.news.push_sent_count, 1)
        self.assertEqual(self.news.push_skipped_count, 1)

    def test_push_payload_uses_plain_text_body(self):
        from core.services.staff_news import build_staff_news_payload

        self.news.body = '<p>Вышла <strong>новая</strong> версия</p><p>Проверьте&nbsp;админку</p>'

        payload = build_staff_news_payload(self.news)

        self.assertEqual(payload['body'], 'Вышла новая версия Проверьте админку')

    def test_send_selected_recipients_only(self):
        from core.services.staff_news import send_staff_news

        self.news.send_to_all = False
        self.news.save(update_fields=['send_to_all'])
        self.news.recipients.add(self.staff_two)

        with patch('services.webpush.services.send_user_push', return_value=1) as send_mock:
            send_staff_news(self.news.pk)

        notified_ids = {call.args[0] for call in send_mock.call_args_list}
        self.assertEqual(notified_ids, {self.staff_two.pk})

    def test_second_send_is_noop(self):
        from core.services.staff_news import send_staff_news

        with patch('services.webpush.services.send_user_push', return_value=1):
            send_staff_news(self.news.pk)

        with patch('services.webpush.services.send_user_push', return_value=1) as send_mock:
            result = send_staff_news(self.news.pk)

        self.assertTrue(result['already_processed'])
        send_mock.assert_not_called()

    def _publish(self):
        from core.services.staff_news import send_staff_news

        with patch('services.webpush.services.send_user_push', return_value=0):
            send_staff_news(self.news.pk)
        self.news.refresh_from_db()

    def test_unread_visible_for_staff_registered_before_publication(self):
        self._publish()

        self.client.force_login(self.staff)
        response = self.client.get('/admin/core/staffnews/unread/', secure=True)

        self.assertEqual(response.status_code, 200)
        items = response.json()['items']
        self.assertEqual([item['id'] for item in items], [self.news.pk])
        self.assertEqual(items[0]['title'], 'Обновление')

    def test_unread_hidden_for_user_registered_after_publication(self):
        self._publish()
        newcomer = self.make_user('newcomer', phone_suffix='05')  # date_joined > sent_at

        self.client.force_login(newcomer)
        response = self.client.get('/admin/core/staffnews/unread/', secure=True)

        self.assertEqual(response.json()['items'], [])

    def test_unread_respects_selected_recipients(self):
        self.news.send_to_all = False
        self.news.save(update_fields=['send_to_all'])
        self.news.recipients.add(self.staff_two)
        self._publish()

        self.client.force_login(self.staff)
        self.assertEqual(self.client.get('/admin/core/staffnews/unread/', secure=True).json()['items'], [])

        self.client.force_login(self.staff_two)
        items = self.client.get('/admin/core/staffnews/unread/', secure=True).json()['items']
        self.assertEqual([item['id'] for item in items], [self.news.pk])

    def test_mark_read_hides_news(self):
        from core.models import StaffNewsRead

        self._publish()
        self.client.force_login(self.staff)

        response = self.client.post(f'/admin/core/staffnews/{self.news.pk}/mark-read/', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(StaffNewsRead.objects.filter(news=self.news, user=self.staff).exists())
        self.assertEqual(self.client.get('/admin/core/staffnews/unread/', secure=True).json()['items'], [])

    def test_mark_read_requires_post(self):
        self._publish()
        self.client.force_login(self.staff)

        response = self.client.get(f'/admin/core/staffnews/{self.news.pk}/mark-read/', secure=True)

        self.assertEqual(response.status_code, 405)

    def test_news_page_lists_sent_news_with_unread_badge(self):
        from core.models import StaffNewsRead

        self._publish()
        self.client.force_login(self.staff)

        response = self.client.get('/admin/staff-news/', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Обновление')
        unread_badge_html = '<span class="news-card__badge" data-role="unread-badge">новое</span>'
        self.assertContains(response, unread_badge_html, html=True)

        StaffNewsRead.objects.create(news=self.news, user=self.staff)
        response = self.client.get('/admin/staff-news/', secure=True)
        self.assertContains(response, 'Обновление')
        self.assertNotContains(response, unread_badge_html, html=True)

    def test_news_page_add_button_visible_only_for_staff_news_admins(self):
        self._publish()

        self.client.force_login(self.staff)
        response = self.client.get('/admin/staff-news/', secure=True)
        self.assertNotContains(response, 'Добавить новость')
        self.assertNotContains(response, reverse('admin:core_staffnews_add'))

        self.staff.is_superuser = True
        self.staff.save(update_fields=['is_superuser'])
        response = self.client.get('/admin/staff-news/', secure=True)
        self.assertContains(response, 'Добавить новость')
        self.assertContains(response, reverse('admin:core_staffnews_add'))

    def test_news_page_opens_images_in_lightbox(self):
        from core.models import StaffNewsImage

        StaffNewsImage.objects.create(news=self.news, image='staff_news/test.webp')
        self._publish()
        self.client.force_login(self.staff)

        response = self.client.get('/admin/staff-news/', secure=True)

        self.assertContains(response, 'class="news-card__cover"')
        response = self.client.get(f'/admin/staff-news/{self.news.pk}/', secure=True)
        self.assertContains(response, 'id="lb-overlay"')
        self.assertNotContains(response, 'window.open')

    def test_news_page_is_centered_and_opens_detail(self):
        self._publish()
        self.client.force_login(self.staff)

        response = self.client.get('/admin/staff-news/', secure=True)

        self.assertContains(response, 'class="staff-news-shell"')
        self.assertContains(response, f'/admin/staff-news/{self.news.pk}/')

        response = self.client.get(f'/admin/staff-news/{self.news.pk}/', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="news-detail"')
        self.assertContains(response, 'Вышла новая версия админки')

    def test_superuser_can_edit_published_news_with_wysiwyg(self):
        from django.test import RequestFactory
        from django.contrib import admin

        from core.models import StaffNews

        from unfold.contrib.forms.widgets import WysiwygWidget

        self._publish()
        self.staff.is_superuser = True
        self.staff.save(update_fields=['is_superuser'])
        request = RequestFactory().get(f'/admin/core/staffnews/{self.news.pk}/change/')
        request.user = self.staff
        model_admin = admin.site.get_model_admin(StaffNews)

        readonly_fields = model_admin.get_readonly_fields(request, self.news)
        form_class = model_admin.get_form(request, self.news)

        self.assertNotIn('title', readonly_fields)
        self.assertNotIn('body', readonly_fields)
        self.assertIn('recipients', readonly_fields)
        self.assertIsInstance(form_class.base_fields['body'].widget, WysiwygWidget)

    def test_news_page_shows_archive_to_users_registered_after_publication(self):
        """В отличие от плашки, архив новостей доступен и новым сотрудникам."""

        self._publish()
        newcomer = self.make_user('newcomer-blog', phone_suffix='06')

        self.client.force_login(newcomer)
        response = self.client.get('/admin/staff-news/', secure=True)

        self.assertContains(response, 'Обновление')

    def test_news_page_respects_selected_recipients(self):
        self.news.send_to_all = False
        self.news.save(update_fields=['send_to_all'])
        self.news.recipients.add(self.staff_two)
        self._publish()

        self.client.force_login(self.staff)
        self.assertNotContains(self.client.get('/admin/staff-news/', secure=True), 'Обновление')

        self.client.force_login(self.staff_two)
        self.assertContains(self.client.get('/admin/staff-news/', secure=True), 'Обновление')

    def test_news_page_hides_drafts(self):
        self.client.force_login(self.staff)

        response = self.client.get('/admin/staff-news/', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'Обновление')
