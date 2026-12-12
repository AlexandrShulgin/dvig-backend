import time

from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.test import Client, TestCase, RequestFactory, SimpleTestCase, override_settings
from django.urls import reverse
from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.utils.crypto import salted_hmac

from redis.exceptions import LockError

from core.forms import DevPhoneAuthResetForm
from project.phone_auth import SESSION_KEY, verify_code, new_challenge, start_verification
from core.dev_phone_auth import reset_phone_auth

from allauth.core.internal import ratelimit


@override_settings(
    ACCOUNT_RATE_LIMITS={
        'phone_auth_send': '1/15m/key,1/m/ip',
        'request_login_code': '1/m/key,1/m/ip',
        'verify_phone': '1/m/key,1/m/ip',
        'login': '1/m/ip',
    },
)
class DevPhoneAuthResetTests(SimpleTestCase):
    phone = '+79990000000'
    other_phone = '+79990000001'
    ip = '192.0.2.10'

    def setUp(self):
        self.request = RequestFactory().post('/', REMOTE_ADDR=self.ip)
        self.request.client_ip = self.ip

    def seed_limit(self, action, per, *, phone=None, ip=None):
        request = RequestFactory().post('/', REMOTE_ADDR=ip or self.ip)
        request.client_ip = ip or self.ip
        rate = next(rate for rate in ratelimit.get_rates(app='allauth.account', action=action) if rate.per == per)
        key = ratelimit.get_cache_key(request, app='allauth.account', action=action, rate=rate, key=phone or self.phone)
        cache.set(key, [time.time()], 900)
        self.addCleanup(cache.delete, key)
        return key

    def seed_challenge(self, phone):
        challenge = new_challenge()
        cache.set(
            challenge,
            {
                'phone': phone,
                'attempts': 2,
                'backend': 'project.phone_auth.SMSCodeBackend',
                'code_hash': salted_hmac('phone-auth-code', '012012').hexdigest(),
                'expires_at': time.time() + 900,
            },
            900,
        )
        self.addCleanup(cache.delete, challenge)
        return challenge

    def test_reset_unblocks_phone_without_clearing_ip_other_phone_or_unrelated_limits(self):
        for action in ('phone_auth_send', 'request_login_code', 'verify_phone'):
            with self.subTest(action=action):
                phone_key = self.seed_limit(action, 'key')
                other_key = self.seed_limit(action, 'key', phone=self.other_phone)
                ip_key = self.seed_limit(action, 'ip')
                self.assertIsNone(ratelimit.consume(self.request, app='allauth.account', action=action, key=self.phone))
                reset_phone_auth(phone=self.phone)
                self.assertIsNone(cache.get(phone_key))
                self.assertIsNotNone(cache.get(other_key))
                self.assertIsNotNone(cache.get(ip_key))

    def test_explicit_ip_reset_unblocks_requests_and_preserves_other_ips(self):
        keys = [
            self.seed_limit(action, 'ip')
            for action in ('phone_auth_send', 'request_login_code', 'verify_phone', 'login')
        ]
        other_key = self.seed_limit('phone_auth_send', 'ip', ip='192.0.2.11')
        self.seed_limit('phone_auth_send', 'key')
        reset_phone_auth(phone=self.phone, ip=self.ip)
        self.assertTrue(all(cache.get(key) is None for key in keys))
        self.assertIsNotNone(cache.get(other_key))
        self.assertIsNotNone(
            ratelimit.consume(self.request, app='allauth.account', action='phone_auth_send', key=self.phone)
        )

    def test_ipv6_reset_uses_allauth_subnet(self):
        key = self.seed_limit('phone_auth_send', 'ip', ip='2001:db8::1')
        reset_phone_auth(phone=self.phone, ip='2001:db8::2')
        self.assertIsNone(cache.get(key))

    def test_all_checks_for_number_are_revoked_and_other_number_can_still_verify(self):
        challenges = [self.seed_challenge(self.phone) for _ in range(2)]
        other = self.seed_challenge(self.other_phone)
        with cache.lock(f'{other}:lock', timeout=10):
            self.assertEqual(reset_phone_auth(phone=self.phone), 2)
        for challenge in challenges:
            request = SimpleNamespace(session={SESSION_KEY: challenge})
            self.assertFalse(verify_code(request, challenge=challenge, code='012012'))
        request = SimpleNamespace(session={SESSION_KEY: other})
        self.assertTrue(verify_code(request, challenge=other, code='012012'))

    def test_reset_is_idempotent_for_number_without_checks(self):
        self.assertEqual(reset_phone_auth(phone=self.phone), 0)
        self.assertEqual(reset_phone_auth(phone=self.phone), 0)

    def test_new_code_after_reset_has_fresh_attempts_and_can_be_verified(self):
        old = self.seed_challenge(self.phone)
        self.seed_limit('phone_auth_send', 'key')
        self.seed_limit('phone_auth_send', 'ip')
        reset_phone_auth(phone=self.phone, ip=self.ip)
        self.request.session = {SESSION_KEY: old}
        challenge = new_challenge()
        self.addCleanup(cache.delete, challenge)
        with (
            override_settings(PHONE_AUTH_BACKEND='project.phone_auth.SMSCodeBackend'),
            patch('project.phone_auth.generate_easy_numeric_code', return_value='012-012'),
            patch('project.phone_auth.get_user_model'),
            patch('project.phone_auth.config') as config,
            patch('project.phone_auth.send_sms_message', return_value=True) as send,
        ):
            config.SMS_AUTH_TEMPLATE = 'Код: {code}'
            start_verification(self.request, challenge=challenge, phone=self.phone)
        send.assert_called_once()
        self.assertEqual(cache.get(challenge)['attempts'], 0)
        self.assertTrue(verify_code(self.request, challenge=challenge, code='012012'))

    def test_busy_rate_limit_does_not_report_success(self):
        with patch('core.dev_phone_auth.ratelimit.cache_lock') as lock:
            lock.return_value.__enter__.return_value = False
            with self.assertRaises(LockError):
                reset_phone_auth(phone=self.phone)


class DevPhoneAuthResetFormTests(SimpleTestCase):
    def test_phone_and_ip_are_normalized(self):
        form = DevPhoneAuthResetForm({'phone': '8 (999) 123-45-67', 'ip': '2001:0db8::1'})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data, {'phone': '+79991234567', 'ip': '2001:db8::1'})

    def test_invalid_input_is_rejected(self):
        for data in ({}, {'phone': '*'}, {'phone': '+79991234567', 'ip': '192.0.2.*'}):
            with self.subTest(data=data):
                self.assertFalse(DevPhoneAuthResetForm(data).is_valid())


@override_settings(DEV_PAGES=True)
class DevPhoneAuthResetViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = get_user_model().objects.create_superuser(
            username='phone-reset-admin', password='test-password', phone='+79991112233'
        )
        cls.staff = get_user_model().objects.create_user(
            username='phone-reset-staff', is_staff=True, phone='+79991112234'
        )

    def setUp(self):
        self.url = reverse('debug-phone-auth-reset')
        self.health = patch('core.views.get_dev_health_context', return_value={'system': {}, 'checks': []})
        self.health.start()
        self.addCleanup(self.health.stop)

    def test_anonymous_staff_and_inactive_superuser_cannot_reset(self):
        for user in (None, self.staff, self.superuser):
            with self.subTest(user=user):
                self.client.logout()
                if user:
                    self.client.force_login(user)
                if user == self.superuser:
                    get_user_model().objects.filter(pk=user.pk).update(is_active=False)
                with patch('core.views.reset_phone_auth') as reset:
                    response = self.client.post(self.url, {'phone': '+79991234567'}, secure=True)
                self.assertEqual(response.status_code, 403)
                reset.assert_not_called()

    @override_settings(DEV_PAGES=False)
    def test_disabled_dev_pages_cannot_reset(self):
        self.client.force_login(self.superuser)
        with patch('core.views.reset_phone_auth') as reset:
            response = self.client.post(self.url, {'phone': '+79991234567'}, secure=True)
        self.assertEqual(response.status_code, 404)
        reset.assert_not_called()

    def test_get_does_not_reset(self):
        self.client.force_login(self.superuser)
        with patch('core.views.reset_phone_auth') as reset:
            response = self.client.get(self.url, secure=True)
        self.assertEqual(response.status_code, 405)
        reset.assert_not_called()

    def test_invalid_input_preserves_form_and_does_not_reset(self):
        self.client.force_login(self.superuser)
        with patch('core.views.reset_phone_auth') as reset:
            response = self.client.post(self.url, {'phone': 'invalid'}, secure=True)
        self.assertContains(response, 'Некорректный номер телефона', status_code=400)
        reset.assert_not_called()

    def test_success_is_audited_and_redirects_with_message(self):
        self.client.force_login(self.superuser)
        with (
            patch('core.views.reset_phone_auth', return_value=2) as reset,
            self.assertLogs('core.views', level='INFO') as logs,
        ):
            response = self.client.post(self.url, {'phone': '89991234567', 'ip': '192.0.2.10'}, secure=True)
        reset.assert_called_once_with(phone='+79991234567', ip='192.0.2.10')
        self.assertRedirects(response, reverse('debug-index'), fetch_redirect_response=False)
        self.assertIn(f'actor={self.superuser.pk}', logs.output[0])
        response = self.client.get(reverse('debug-index'), secure=True)
        self.assertContains(response, 'запросите новый код')

    def test_missing_ip_does_not_use_admin_ip(self):
        self.client.force_login(self.superuser)
        with patch('core.views.reset_phone_auth', return_value=0) as reset:
            self.client.post(self.url, {'phone': '+79991234567'}, secure=True, REMOTE_ADDR='192.0.2.99')
        reset.assert_called_once_with(phone='+79991234567', ip='')

    def test_redis_error_does_not_expose_details_or_report_success(self):
        self.client.force_login(self.superuser)
        with patch('core.views.reset_phone_auth', side_effect=LockError('secret-host')), self.assertLogs('core.views'):
            response = self.client.post(self.url, {'phone': '+79991234567'}, secure=True)
        self.assertContains(response, 'Не удалось завершить сброс', status_code=400)
        self.assertNotContains(response, 'secret-host', status_code=400)

    def test_csrf_is_required(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.superuser)
        with patch('core.views.reset_phone_auth', return_value=0) as reset:
            response = client.post(self.url, {'phone': '+79991234567'}, secure=True, HTTP_ORIGIN='https://testserver')
            self.assertEqual(response.status_code, 403)
            reset.assert_not_called()
            client.get(reverse('debug-index'), secure=True)
            response = client.post(
                self.url,
                {'phone': '+79991234567', 'csrfmiddlewaretoken': client.cookies[settings.CSRF_COOKIE_NAME].value},
                secure=True,
                HTTP_ORIGIN='https://testserver',
            )
        self.assertEqual(response.status_code, 302)
        reset.assert_called_once()
