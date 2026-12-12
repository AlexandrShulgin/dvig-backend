from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from django.contrib.auth import get_user_model

from constance import config
from pywebpush import WebPushException

from services.webpush.tasks import send_user_push_task
from services.webpush.models import WebPushMailing, UserSubscription, WebPushMailingStatusChoices
from services.webpush.services import send_user_push, build_push_payload, send_webpush_mailing


class SendUserPushTests(TestCase):
    def setUp(self):
        config.VAPID_PRIVATE_KEY = 'private-key'
        config.VAPID_ADMIN_EMAIL = 'admin@example.com'
        self.user = get_user_model().objects.create_user(
            username='push_user',
            phone='+79990001000',
            password='x',
        )

    def make_subscription(self):
        return UserSubscription.objects.create(
            user=self.user,
            endpoint='https://push.example.test/endpoint',
            auth='auth',
            p256dh='p256dh',
        )

    def test_transient_send_error_keeps_subscription_active(self):
        subscription = self.make_subscription()

        with patch('services.webpush.services.send_push_notification', side_effect=RuntimeError('temporary')):
            self.assertEqual(send_user_push(self.user, {'title': 'Test'}), 0)

        subscription.refresh_from_db()
        self.assertTrue(subscription.is_active)

    def test_gone_subscription_is_deactivated(self):
        subscription = self.make_subscription()
        error = WebPushException('gone', response=SimpleNamespace(status_code=410))

        with patch('services.webpush.services.send_push_notification', side_effect=error):
            self.assertEqual(send_user_push(self.user, {'title': 'Test'}), 0)

        subscription.refresh_from_db()
        self.assertFalse(subscription.is_active)

    def test_payload_gets_default_icon_badge_and_data_url(self):
        payload = build_push_payload({'title': 'Test', 'body': 'Body', 'url': '/admin/'})

        self.assertIn('/static/favicon', payload['icon'])
        self.assertTrue(payload['icon'].endswith('.svg'))
        self.assertEqual(payload['badge'], payload['icon'])
        self.assertEqual(payload['data']['url'], '/admin/')

    def test_task_delegates_to_send_user_push(self):
        payload = {'title': 'Test'}

        with patch('services.webpush.services.send_user_push') as send:
            send_user_push_task(self.user.pk, payload)

        send.assert_called_once_with(self.user.pk, payload)

    def test_mass_mailing_records_result_and_deactivates_gone_subscription(self):
        first = self.make_subscription()
        second = UserSubscription.objects.create(
            user=self.user,
            endpoint='https://push.example.test/gone',
            auth='auth',
            p256dh='p256dh',
        )
        mailing = WebPushMailing.objects.create(
            title='Важное сообщение',
            body='Текст рассылки',
            url='/admin/',
            audience='all',
            created_by=self.user,
        )
        gone = WebPushException('gone', response=SimpleNamespace(status_code=410))

        with patch('services.webpush.services.send_push_notification', side_effect=[None, gone]):
            result = send_webpush_mailing(mailing.pk)

        mailing.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(result['sent'], 1)
        self.assertEqual(mailing.status, WebPushMailingStatusChoices.SENT)
        self.assertEqual(mailing.target_count, 2)
        self.assertEqual(mailing.sent_count, 1)
        self.assertEqual(mailing.failed_count, 1)
        self.assertEqual(mailing.deactivated_count, 1)
        self.assertTrue(first.is_active)
        self.assertFalse(second.is_active)

    def test_superuser_can_queue_mailing_from_subscription_admin(self):
        superuser = get_user_model().objects.create_superuser(
            username='push-admin',
            phone='+79990001001',
            password='x',
        )
        self.make_subscription()
        self.client.force_login(superuser)

        response = self.client.get('/admin/webpush/usersubscription/mailing/', secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Массовая WebPush-рассылка')
        self.assertContains(response, 'Все активные')

        with patch('services.webpush.tasks.send_webpush_mailing_task.delay') as delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    '/admin/webpush/usersubscription/mailing/',
                    {
                        'title': 'Рассылка',
                        'body': 'Сообщение',
                        'url': '/admin/',
                        'audience': 'all',
                    },
                    secure=True,
                )

        mailing = WebPushMailing.objects.get(title='Рассылка')
        self.assertRedirects(
            response,
            f'/admin/webpush/webpushmailing/{mailing.pk}/change/',
            fetch_redirect_response=False,
        )
        delay.assert_called_once_with(mailing.pk)
