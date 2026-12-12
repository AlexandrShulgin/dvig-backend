import logging

from django.db import transaction
from django.utils import timezone
from django.templatetags.static import static

from user_agents import parse

from .models import (
    OSFamily,
    DeviceBrand,
    BrowserFamily,
    WebPushMailing,
    UserSubscription,
    WebPushMailingStatusChoices,
    WebPushMailingAudienceChoices,
)


DEFAULT_NOTIFICATION_ICON = 'favicon.svg'
logger = logging.getLogger(__name__)


def build_push_payload(payload: dict) -> dict:
    """Добавляет общие настройки webpush-уведомления"""

    prepared = payload.copy()
    prepared.setdefault('icon', static(DEFAULT_NOTIFICATION_ICON))
    prepared.setdefault('badge', prepared['icon'])

    if prepared.get('url'):
        data = {**prepared.get('data', {}), 'url': prepared['url']}
        prepared['data'] = data

    return prepared


def _safe_get_or_create(model_class, name):
    """Безопасное создание или получение объекта справочника по имени"""

    if name:
        instance, _ = model_class.objects.get_or_create(name=name)
        return instance

    return None


def create_or_update_subscription(user, endpoint, auth, p256dh, user_agent_str, extra_data=None):
    """Создаёт или обновляет подписку пользователя на основе User-Agent"""

    ua = parse(user_agent_str)
    os_family = _safe_get_or_create(OSFamily, ua.os.family if ua.os else None)
    browser_family = _safe_get_or_create(BrowserFamily, ua.browser.family if ua.browser else None)
    device_brand = _safe_get_or_create(DeviceBrand, ua.device.brand if ua.device else None)

    if ua.is_pc:
        device_type = UserSubscription.DEVICE_DESKTOP
    elif ua.is_tablet:
        device_type = UserSubscription.DEVICE_TABLET
    elif ua.is_mobile:
        device_type = UserSubscription.DEVICE_MOBILE
    else:
        device_type = UserSubscription.DEVICE_OTHER

    subscription, created = UserSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            'user': user,
            'user_agent': user_agent_str,
            'device_type': device_type,
            'os_family': os_family,
            'browser_family': browser_family,
            'device_brand': device_brand,
            'auth': auth,
            'p256dh': p256dh,
            'extra_data': extra_data or {},
            'is_active': True,
        },
    )

    return subscription, created


def subscribe_user(user, endpoint, auth, p256dh, user_agent_str, extra_data=None):
    """Подписать пользователя на push-уведомления"""

    return create_or_update_subscription(user, endpoint, auth, p256dh, user_agent_str, extra_data)


def unsubscribe_user(user, endpoint):
    """Отписать пользователя от push-уведомлений (деактивировать подписку)"""

    subscription = UserSubscription.objects.get(user=user, endpoint=endpoint)
    subscription.is_active = False
    subscription.save(update_fields=['is_active', 'updated_at'])

    return subscription


def send_user_push(user, payload: dict) -> int:
    """Отправить push-уведомление всем активным подпискам пользователя.

    Args:
        user: экземпляр User или user_id (int).
        payload: словарь с ключами title, body и опционально url, icon.

    Returns:
        Количество успешно отправленных уведомлений.
    """

    import logging

    from constance import config
    from pywebpush import WebPushException

    logger = logging.getLogger(__name__)

    vapid_private_key = getattr(config, 'VAPID_PRIVATE_KEY', None)
    vapid_admin_email = getattr(config, 'VAPID_ADMIN_EMAIL', None)

    if not vapid_private_key or not vapid_admin_email:
        logger.warning('VAPID keys not configured — skipping push notification')
        return 0

    user_id = user if isinstance(user, int) else user.pk
    subscriptions = UserSubscription.objects.filter(user_id=user_id, is_active=True)

    sent = 0
    for subscription in subscriptions:
        try:
            send_push_notification(subscription, payload, vapid_private_key, vapid_admin_email)
            sent += 1
        except WebPushException as error:
            logger.warning('Failed to send push to subscription %s', subscription.pk, exc_info=True)
            status_code = getattr(getattr(error, 'response', None), 'status_code', None)
            if status_code in {404, 410}:
                subscription.is_active = False
                subscription.save(update_fields=['is_active', 'updated_at'])
        except Exception:
            logger.warning('Failed to send push to subscription %s', subscription.pk, exc_info=True)

    return sent


def send_push_notification(subscription, payload, vapid_private_key, vapid_admin_email):
    """Отправить push-уведомление на конкретную подписку"""

    from json import dumps

    from pywebpush import webpush

    subscription_data: dict = {
        'endpoint': subscription.endpoint,
        'keys': {'p256dh': subscription.p256dh, 'auth': subscription.auth},
    }
    vapid_data: dict = {
        'vapid_private_key': vapid_private_key,
        'vapid_claims': {'sub': f'mailto:{vapid_admin_email}'},
    }

    return webpush(
        subscription_info=subscription_data,
        data=dumps(build_push_payload(payload)),
        ttl=60 * 60,
        **vapid_data,
    )


def get_mailing_subscriptions(mailing: WebPushMailing):
    subscriptions = UserSubscription.objects.filter(is_active=True)
    if mailing.audience == WebPushMailingAudienceChoices.STAFF:
        subscriptions = subscriptions.filter(user__is_staff=True, user__is_active=True)
    elif mailing.audience == WebPushMailingAudienceChoices.AUTHENTICATED:
        subscriptions = subscriptions.filter(user__isnull=False, user__is_active=True)
    return subscriptions.order_by('pk')


def send_webpush_mailing(mailing_id: int) -> dict[str, int | bool]:
    """Отправляет массовую рассылку и сохраняет итоговую статистику"""

    from constance import config
    from pywebpush import WebPushException

    with transaction.atomic():
        mailing = WebPushMailing.objects.select_for_update().get(pk=mailing_id)
        if mailing.status != WebPushMailingStatusChoices.QUEUED:
            return {'already_processed': True}
        mailing.status = WebPushMailingStatusChoices.SENDING
        mailing.started_at = timezone.now()
        mailing.save(update_fields=['status', 'started_at', 'updated_at'])

    sent_count = 0
    failed_count = 0
    deactivated_count = 0

    try:
        vapid_private_key = getattr(config, 'VAPID_PRIVATE_KEY', None)
        vapid_admin_email = getattr(config, 'VAPID_ADMIN_EMAIL', None)
        if not vapid_private_key or not vapid_admin_email:
            raise RuntimeError('VAPID keys not configured')

        subscriptions = get_mailing_subscriptions(mailing)
        mailing.target_count = subscriptions.count()
        mailing.save(update_fields=['target_count', 'updated_at'])
        payload = {'title': mailing.title, 'body': mailing.body, 'url': mailing.url}

        for subscription in subscriptions.iterator(chunk_size=500):
            try:
                send_push_notification(subscription, payload, vapid_private_key, vapid_admin_email)
                sent_count += 1
            except WebPushException as error:
                failed_count += 1
                status_code = getattr(getattr(error, 'response', None), 'status_code', None)
                if status_code in {404, 410}:
                    subscription.is_active = False
                    subscription.save(update_fields=['is_active', 'updated_at'])
                    deactivated_count += 1
            except Exception:
                failed_count += 1
                logger.warning(
                    'WebPush mailing %s failed for subscription %s', mailing.pk, subscription.pk, exc_info=True
                )
    except Exception as error:
        mailing.status = WebPushMailingStatusChoices.FAILED
        mailing.error = str(error)
        logger.exception('WebPush mailing %s failed', mailing.pk)
    else:
        mailing.status = WebPushMailingStatusChoices.SENT

    mailing.sent_count = sent_count
    mailing.failed_count = failed_count
    mailing.deactivated_count = deactivated_count
    mailing.finished_at = timezone.now()
    mailing.save(
        update_fields=[
            'status',
            'sent_count',
            'failed_count',
            'deactivated_count',
            'finished_at',
            'error',
            'updated_at',
        ]
    )
    return {
        'sent': sent_count,
        'failed': failed_count,
        'deactivated': deactivated_count,
        'already_processed': False,
    }
