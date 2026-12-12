import time
import secrets

from types import SimpleNamespace
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.test import TestCase, SimpleTestCase, override_settings
from django.urls import reverse
from django.core.cache import cache
from django.contrib.auth import get_user_model

from smsaero import SmsAeroException

from project.phone_auth import (
    SESSION_KEY,
    verify_code,
    new_challenge,
    SMSCodeBackend,
    start_verification,
    VerificationStatus,
    verification_status,
    SMSAeroMobileIDBackend,
    VerificationPendingError,
)

from allauth.core.exceptions import RateLimited


@override_settings(
    PHONE_AUTH_BACKEND='project.phone_auth.SMSCodeBackend',
    PHONE_AUTH_TIMEOUT=900,
    PHONE_AUTH_MAX_ATTEMPTS=3,
    ACCOUNT_RATE_LIMITS={'phone_auth_send': None},
)
class PhoneAuthTests(SimpleTestCase):
    def setUp(self):
        self.request = SimpleNamespace(session={}, method='POST')
        self.challenge = new_challenge()
        self.addCleanup(cache.delete, self.challenge)
        self.config = self.enterContext(patch('project.phone_auth.config'))
        self.config.SMS_AUTH_TEMPLATE = 'Двиг.ру: код входа {code}. Никому не сообщайте код.'
        self.config.SMS_REGISTRATION_TEMPLATE = 'Двиг.ру: код регистрации {code}. Никому не сообщайте код.'
        self.users = self.enterContext(patch('project.phone_auth.get_user_model')).return_value.objects
        self.users.filter.return_value.exists.return_value = True

    def start(self):
        with (
            patch('project.phone_auth.generate_easy_numeric_code', return_value='012-012'),
            patch('project.phone_auth.send_sms_message', return_value=True),
        ):
            start_verification(self.request, challenge=self.challenge, phone='+79990000000')

    def test_mnemonic_code_is_sent_without_separator(self):
        with (
            patch('project.phone_auth.generate_easy_numeric_code', return_value='012-012'),
            patch('project.phone_auth.send_sms_message', return_value=True) as send,
        ):
            start_verification(self.request, challenge=self.challenge, phone='+79990000000')
        send.assert_called_once_with(phone='+79990000000', text='Двиг.ру: код входа 012012. Никому не сообщайте код.')
        self.assertTrue(verify_code(self.request, challenge=self.challenge, code='012012'))

    def test_custom_sms_template_is_used(self):
        self.config.SMS_AUTH_TEMPLATE = 'Код: {code}; повтор: {code}'
        with (
            patch('project.phone_auth.generate_easy_numeric_code', return_value='012-012'),
            patch('project.phone_auth.send_sms_message', return_value=True) as send,
        ):
            start_verification(self.request, challenge=self.challenge, phone='+79990000000')
        send.assert_called_once_with(phone='+79990000000', text='Код: 012012; повтор: 012012')

    def test_invalid_stored_template_does_not_send_or_replace_challenge(self):
        self.config.SMS_AUTH_TEMPLATE = 'Код отсутствует'
        with patch('project.phone_auth.send_sms_message') as send, self.assertRaises(RuntimeError):
            start_verification(self.request, challenge=self.challenge, phone='+79990000000')
        send.assert_not_called()
        self.assertNotIn(SESSION_KEY, self.request.session)

    def test_unknown_phone_uses_registration_template(self):
        self.users.filter.return_value.exists.return_value = False
        with (
            patch('project.phone_auth.generate_easy_numeric_code', return_value='012-012'),
            patch('project.phone_auth.send_sms_message', return_value=True) as send,
        ):
            start_verification(self.request, challenge=self.challenge, phone='+79990000000')
        send.assert_called_once_with(
            phone='+79990000000', text='Двиг.ру: код регистрации 012012. Никому не сообщайте код.'
        )

    def test_local_code_is_hashed_in_redis_and_expires(self):
        self.start()
        state = cache.get(self.challenge)
        self.assertNotIn('012012', repr(state))
        self.assertGreater(cache.ttl(self.challenge), 890)
        self.assertLessEqual(cache.ttl(self.challenge), 900)
        self.assertIs(verification_status(self.request, challenge=self.challenge), VerificationStatus.CODE_REQUIRED)

    def test_correct_code_is_consumed_once(self):
        self.start()
        self.assertTrue(verify_code(self.request, challenge=self.challenge, code='012012'))
        self.assertFalse(verify_code(self.request, challenge=self.challenge, code='012012'))
        self.assertIsNone(cache.get(self.challenge))

    def test_code_is_bound_to_browser_session(self):
        self.start()
        other = SimpleNamespace(session={})
        self.assertFalse(verify_code(other, challenge=self.challenge, code='012012'))
        self.assertTrue(verify_code(self.request, challenge=self.challenge, code='012012'))

    def test_third_invalid_code_revokes_challenge(self):
        self.start()
        for code in ('999999', '000000', '111111'):
            self.assertFalse(verify_code(self.request, challenge=self.challenge, code=code))
        self.assertFalse(verify_code(self.request, challenge=self.challenge, code='012012'))
        self.assertIsNone(cache.get(self.challenge))

    def test_malformed_codes_count_as_attempts_without_verifying(self):
        for code in ('12345', '１２３４', '12-34', ''):
            with self.subTest(code=code):
                self.start()
                self.assertFalse(verify_code(self.request, challenge=self.challenge, code=code))
                self.assertEqual(cache.get(self.challenge)['attempts'], 1)

    def test_expired_code_cannot_be_used(self):
        self.start()
        with patch('project.phone_auth.time.time', return_value=time.time() + 901):
            self.assertFalse(verify_code(self.request, challenge=self.challenge, code='012012'))

    def test_resend_invalidates_old_challenge(self):
        self.start()
        previous = self.challenge
        self.challenge = new_challenge()
        self.addCleanup(cache.delete, self.challenge)
        self.start()
        self.assertIsNone(cache.get(previous))
        self.assertEqual(self.request.session[SESSION_KEY], self.challenge)
        self.assertTrue(verify_code(self.request, challenge=self.challenge, code='012012'))

    def test_failed_send_does_not_replace_existing_challenge(self):
        self.start()
        replacement = new_challenge()
        with (
            patch('project.phone_auth.send_sms_message', return_value=False),
            self.assertRaisesMessage(RuntimeError, 'Не удалось отправить код подтверждения'),
        ):
            start_verification(self.request, challenge=replacement, phone='+79990000000')
        self.assertEqual(self.request.session[SESSION_KEY], self.challenge)
        self.assertIsNone(cache.get(replacement))

    def test_parallel_verification_only_succeeds_once(self):
        self.start()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda _: verify_code(self.request, challenge=self.challenge, code='012012'), range(2))
            )
        self.assertEqual(sorted(results), [False, True])

    def test_status_requests_are_throttled(self):
        self.start()
        with patch.object(SMSCodeBackend, 'status', return_value=VerificationStatus.CODE_REQUIRED) as status:
            verification_status(self.request, challenge=self.challenge)
            verification_status(self.request, challenge=self.challenge)
        self.assertEqual(status.call_count, 1)

    def test_provider_outage_does_not_consume_attempt(self):
        self.start()
        with (
            patch.object(SMSCodeBackend, 'verify', side_effect=SmsAeroException('unavailable')),
            self.assertRaises(SmsAeroException),
        ):
            verify_code(self.request, challenge=self.challenge, code='012012')
        self.assertEqual(cache.get(self.challenge)['attempts'], 0)

    @override_settings(ACCOUNT_RATE_LIMITS={'phone_auth_send': '1/15m/key'})
    def test_send_limit_also_applies_to_get_requests(self):
        self.request.method = 'GET'
        phone = f'+79{secrets.randbelow(1_000_000_000):09d}'
        with patch('project.phone_auth.send_sms_message', return_value=True) as send:
            start_verification(self.request, challenge=self.challenge, phone=phone)
            with self.assertRaises(RateLimited):
                start_verification(self.request, challenge=new_challenge(), phone=phone)
        send.assert_called_once()

    def test_polling_does_not_extend_expiration(self):
        self.start()
        expires_at = cache.get(self.challenge)['expires_at']
        verification_status(self.request, challenge=self.challenge)
        self.assertEqual(cache.get(self.challenge)['expires_at'], expires_at)

    def test_pending_confirmation_does_not_consume_attempt(self):
        self.start()
        with (
            patch.object(SMSCodeBackend, 'verify', return_value=VerificationStatus.PENDING),
            self.assertRaises(VerificationPendingError),
        ):
            verify_code(self.request, challenge=self.challenge, code='012012')
        self.assertEqual(cache.get(self.challenge)['attempts'], 0)


class SMSAeroMobileIDTests(SimpleTestCase):
    def setUp(self):
        self.backend = SMSAeroMobileIDBackend()
        self.client_patch = patch.object(self.backend, '_client')
        self.api = self.client_patch.start().return_value
        self.addCleanup(self.client_patch.stop)
        self.state = {'request_id': 17, 'signature': 'mts_smsaero_dvigru_auth'}

    def test_start_uses_mobile_id_and_returns_request_id(self):
        self.api.send_mobile_id.return_value = {'id': 17, 'status': 0}
        with patch('project.phone_auth.config') as config:
            config.SMSAERO_SIGNATURE = self.state['signature']
            state = self.backend.start(phone='+79990000000', callback_url='https://example.com/callback')
        self.assertEqual(state, self.state)
        self.api.send_mobile_id.assert_called_once_with(number=79990000000, callback_url='https://example.com/callback')
        self.api.send_sms.assert_not_called()

    def test_sim_push_requires_confirmed_status(self):
        for provider_status, expected in (
            (0, VerificationStatus.PENDING),
            (8, VerificationStatus.PENDING),
            (3, VerificationStatus.CODE_REQUIRED),
            (1, VerificationStatus.VERIFIED),
            (2, VerificationStatus.FAILED),
            (16, VerificationStatus.FAILED),
            (99, VerificationStatus.FAILED),
            (True, VerificationStatus.FAILED),
        ):
            with self.subTest(status=provider_status):
                self.api.mobile_id_status.return_value = {'status': provider_status}
                self.assertIs(self.backend.verify(state=self.state, code=''), expected)
        self.api.verify_mobile_id.assert_not_called()

    def test_provider_verifies_otp(self):
        self.api.mobile_id_status.return_value = {'status': 3}
        self.api.verify_mobile_id.return_value = {'status': 1}
        self.assertIs(self.backend.verify(state=self.state, code='0123'), VerificationStatus.VERIFIED)
        self.api.verify_mobile_id.assert_called_once_with(req_id=17, code='0123')

    def test_successful_http_response_with_pending_status_is_not_verified(self):
        self.api.mobile_id_status.return_value = {'status': 3}
        self.api.verify_mobile_id.return_value = {'status': 3}
        self.assertIs(self.backend.verify(state=self.state, code='0123'), VerificationStatus.PENDING)
        self.assertIs(self.backend.verify(state=self.state, code='0123'), VerificationStatus.PENDING)
        self.assertEqual(self.api.verify_mobile_id.call_count, 1)

    def test_invalid_otp_is_normal_rejection(self):
        self.api.mobile_id_status.return_value = {'status': 3}
        self.api.verify_mobile_id.side_effect = SmsAeroException('invalid otp code')
        self.assertIs(self.backend.verify(state=self.state, code='9999'), VerificationStatus.CODE_REQUIRED)

    def test_expired_provider_session_is_not_verified(self):
        self.api.mobile_id_status.side_effect = SmsAeroException('session not found')
        self.assertIs(self.backend.verify(state=self.state, code='0123'), VerificationStatus.EXPIRED)


@override_settings(
    PHONE_AUTH_BACKEND='project.phone_auth.SMSAeroMobileIDBackend',
    ACCOUNT_RATE_LIMITS=False,
    STORAGES={**settings.STORAGES, 'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}},
)
class PhoneAuthFlowTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='79991112244',
            phone='+79991112244',
            first_name='Иван',
            last_name='Иванов',
        )
        client_patch = patch('project.phone_auth.SMSAeroMobileIDBackend._client')
        self.api = client_patch.start().return_value
        self.addCleanup(client_patch.stop)
        self.api.send_mobile_id.return_value = {'id': 17, 'status': 0}
        self.api.mobile_id_status.return_value = {'id': 17, 'status': 3}
        self.api.verify_mobile_id.return_value = {'id': 17, 'status': 1}
        config_patch = patch('project.phone_auth.config')
        config = config_patch.start()
        self.addCleanup(config_patch.stop)
        config.SMSAERO_SIGNATURE = 'mts_smsaero_dvigru_auth'

    def start_web_login(self):
        response = self.client.post(reverse('account_request_login_code'), {'phone': str(self.user.phone)}, secure=True)
        self.assertEqual(response.status_code, 302)
        return response

    def test_web_login_with_provider_otp(self):
        self.start_web_login()
        response = self.client.get(reverse('account_confirm_login_code'), secure=True)
        self.assertContains(response, 'phone-auth-status')
        response = self.client.post(reverse('account_confirm_login_code'), {'code': '0123'}, secure=True)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.wsgi_request.user.is_authenticated)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.phone_verified_at)

    def test_sim_push_status_does_not_login_until_post(self):
        self.api.mobile_id_status.return_value = {'id': 17, 'status': 1}
        self.start_web_login()
        response = self.client.get(reverse('phone-auth-status'), secure=True)
        self.assertEqual(response.json(), {'status': 'verified'})
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        response = self.client.post(reverse('account_confirm_login_code'), {'code': ''}, secure=True)
        self.assertTrue(response.wsgi_request.user.is_authenticated)
        self.api.verify_mobile_id.assert_not_called()

    def test_invalid_provider_otp_does_not_authenticate(self):
        self.api.verify_mobile_id.side_effect = SmsAeroException('invalid otp code')
        self.start_web_login()
        response = self.client.post(reverse('account_confirm_login_code'), {'code': '9999'}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        self.assertIn('code', response.context['form'].errors)

    def test_forged_webhook_cannot_confirm_number(self):
        self.start_web_login()
        response = self.client.post(
            reverse('smsaero-mobile-id-webhook'),
            {'id': 17, 'status': 1, 'number': str(self.user.phone)},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        response = self.client.post(reverse('account_confirm_login_code'), {'code': ''}, secure=True)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_headless_browser_login_with_provider_otp(self):
        response = self.client.post(
            '/_allauth/browser/v1/auth/code/request',
            {'phone': str(self.user.phone)},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 401)
        response = self.client.post(
            '/_allauth/browser/v1/auth/code/confirm',
            {'code': '0123'},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['meta']['is_authenticated'])

    def test_headless_app_sim_push_preserves_session_token(self):
        self.api.mobile_id_status.return_value = {'id': 17, 'status': 1}
        response = self.client.post(
            '/_allauth/app/v1/auth/code/request',
            {'phone': str(self.user.phone)},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 401)
        token = response.json()['meta']['session_token']
        response = self.client.get(
            '/_allauth/app/v1/auth/phone/status', headers={'x-session-token': token}, secure=True
        )
        self.assertEqual(response.json(), {'status': 'verified'})
        response = self.client.post(
            '/_allauth/app/v1/auth/code/confirm',
            {'code': ''},
            headers={'x-session-token': token},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['meta']['is_authenticated'])

    def phone_post(self, endpoint, data, client='browser', **kwargs):
        return self.client.post(
            f'/_allauth/{client}/v1/auth/phone/{endpoint}',
            data,
            content_type='application/json',
            secure=True,
            **kwargs,
        )

    def test_new_phone_registration_after_verification(self):
        response = self.phone_post('start', {'phone': '+79991112255'})
        self.assertEqual(response.json()['data']['status'], 'started')
        response = self.phone_post('confirm', {'code': '0123'})
        self.assertEqual(response.json()['data']['status'], 'registration_required')
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        self.assertFalse(get_user_model().objects.filter(phone='+79991112255').exists())
        response = self.phone_post('register', {'first_name': 'Иван', 'last_name': 'Иванов'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['meta']['is_authenticated'])
        user = get_user_model().objects.get(phone='+79991112255')
        self.assertIsNotNone(user.phone_verified_at)
        self.assertFalse(user.has_usable_password())
        self.assertEqual((user.first_name, user.last_name), ('Иван', 'Иванов'))

    def test_existing_phone_login(self):
        self.phone_post('start', {'phone': str(self.user.phone)})
        response = self.phone_post('confirm', {'code': '0123'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['meta']['is_authenticated'])

    def test_new_phone_sim_push_requires_confirm(self):
        self.api.mobile_id_status.return_value = {'id': 17, 'status': 1}
        self.phone_post('start', {'phone': '+79991112255'})
        response = self.client.get('/_allauth/browser/v1/auth/phone/status', secure=True)
        self.assertEqual(response.json()['status'], 'verified')
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        response = self.phone_post('confirm', {'code': ''})
        self.assertEqual(response.json()['data']['status'], 'registration_required')
        self.assertFalse(get_user_model().objects.filter(phone='+79991112255').exists())

    def test_registration_requires_verified_phone_and_valid_names(self):
        names = {'first_name': 'Иван', 'last_name': 'Иванов'}
        self.assertEqual(self.phone_post('register', names).status_code, 409)
        self.phone_post('start', {'phone': '+79991112255'})
        self.api.verify_mobile_id.side_effect = [SmsAeroException('invalid otp code'), {'status': 1}]
        self.assertEqual(self.phone_post('confirm', {'code': '9999'}).status_code, 400)
        self.assertEqual(self.phone_post('register', names).status_code, 409)
        self.phone_post('confirm', {'code': '0123'})
        self.assertEqual(self.phone_post('register', {'first_name': ' ', 'last_name': 'Иванов'}).status_code, 400)
        self.assertFalse(get_user_model().objects.filter(phone='+79991112255').exists())
        self.assertEqual(self.phone_post('register', names).status_code, 200)

    def test_second_session_cannot_register_same_number(self):
        self.phone_post('start', {'phone': '+79991112255'})
        self.phone_post('confirm', {'code': '0123'})
        get_user_model().objects.create_user(
            username='79991112255', phone='+79991112255', first_name='Другой', last_name='Клиент'
        )
        response = self.phone_post('register', {'first_name': 'Иван', 'last_name': 'Иванов'})
        self.assertEqual(response.status_code, 409)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_registration_expires_and_cannot_cross_sessions(self):
        self.phone_post('start', {'phone': '+79991112255'})
        self.phone_post('confirm', {'code': '0123'})
        registration = self.client.session['phone_auth_registration']
        other_client = self.client_class()
        response = other_client.post(
            '/_allauth/browser/v1/auth/phone/register',
            {'first_name': 'Иван', 'last_name': 'Иванов'},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 409)
        cache.delete(registration)
        self.assertEqual(self.phone_post('register', {'first_name': 'Иван', 'last_name': 'Иванов'}).status_code, 409)
        self.assertFalse(get_user_model().objects.filter(phone='+79991112255').exists())

    def test_new_start_invalidates_pending_registration(self):
        self.phone_post('start', {'phone': '+79991112255'})
        self.phone_post('confirm', {'code': '0123'})
        self.phone_post('start', {'phone': '+79991112266'})
        response = self.phone_post('register', {'first_name': 'Иван', 'last_name': 'Иванов'})
        self.assertEqual(response.status_code, 409)

    def test_inactive_user_cannot_log_in(self):
        self.user.is_active = False
        self.user.save(update_fields=['is_active'])
        self.phone_post('start', {'phone': str(self.user.phone)})
        response = self.phone_post('confirm', {'code': '0123'})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_app_registration_preserves_session_token(self):
        response = self.phone_post('start', {'phone': '+79991112255'}, client='app')
        token = response.json()['meta']['session_token']
        response = self.phone_post('confirm', {'code': '0123'}, client='app', headers={'x-session-token': token})
        self.assertEqual(response.json()['data']['status'], 'registration_required')
        response = self.phone_post(
            'register',
            {'first_name': 'Иван', 'last_name': 'Иванов'},
            client='app',
            headers={'x-session-token': token},
        )
        self.assertTrue(response.json()['meta']['is_authenticated'])

    def test_unknown_phone_does_not_start_mobile_id(self):
        response = self.client.post(reverse('account_request_login_code'), {'phone': '+79991112266'}, secure=True)
        self.assertEqual(response.status_code, 302)
        self.api.send_mobile_id.assert_not_called()
        response = self.client.post(reverse('account_confirm_login_code'), {'code': '0123'}, secure=True)
        self.assertFalse(response.wsgi_request.user.is_authenticated)

    def test_headless_phone_change_uses_provider_verification(self):
        self.client.force_login(self.user)
        with patch('allauth.account.internal.flows.phone_verification.raise_if_reauthentication_required'):
            response = self.client.post(
                '/_allauth/browser/v1/account/phone',
                {'phone': '+79991112277'},
                content_type='application/json',
                secure=True,
            )
        self.assertEqual(response.status_code, 202)
        response = self.client.post(
            '/_allauth/browser/v1/auth/phone/verify',
            {'code': '0123'},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(str(self.user.phone), '+79991112277')
        self.assertIsNotNone(self.user.phone_verified_at)

    def test_headless_accepted_otp_returns_pending_without_counting_error(self):
        self.api.verify_mobile_id.return_value = {'id': 17, 'status': 3}
        self.start_web_login()
        response = self.client.post(
            '/_allauth/browser/v1/auth/code/confirm',
            {'code': '0123'},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()['data'], {'phone_auth_status': 'pending'})
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        challenge = self.client.session[SESSION_KEY]
        self.assertEqual(cache.get(challenge)['attempts'], 0)
        self.api.mobile_id_status.return_value = {'id': 17, 'status': 1}
        response = self.client.post(
            '/_allauth/browser/v1/auth/code/confirm',
            {'code': ''},
            content_type='application/json',
            secure=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['meta']['is_authenticated'])

    def test_status_lock_contention_is_temporary_unavailability(self):
        from redis.exceptions import LockError

        self.start_web_login()
        with patch('project.phone_auth_views.verification_status', side_effect=LockError('busy')):
            response = self.client.get('/_allauth/browser/v1/auth/phone/status', secure=True)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {'status': 'unavailable'})

    def test_confirmation_lock_contention_is_a_form_error(self):
        from redis.exceptions import LockError

        self.start_web_login()
        challenge = self.client.session[SESSION_KEY]
        with patch('project.phone_auth_forms.verify_code', side_effect=LockError('busy')):
            response = self.client.post(reverse('account_confirm_login_code'), {'code': '0123'}, secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('code', response.context['form'].errors)
        self.assertFalse(response.wsgi_request.user.is_authenticated)
        self.assertEqual(cache.get(challenge)['attempts'], 0)

    def test_web_pending_confirmation_redirects_without_counting_error(self):
        self.api.mobile_id_status.return_value = {'id': 17, 'status': 8}
        self.start_web_login()
        response = self.client.post(reverse('account_confirm_login_code'), {'code': ''}, secure=True)
        self.assertRedirects(response, reverse('account_confirm_login_code'), fetch_redirect_response=False)
        challenge = self.client.session[SESSION_KEY]
        self.assertEqual(cache.get(challenge)['attempts'], 0)
