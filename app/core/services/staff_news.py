"""Публикация новостей для сотрудников: webpush-рассылка адресатам.

Плашка в админке работает отдельно (по статусу SENT и отметкам StaffNewsRead),
здесь — только момент публикации и push-канал.
"""

import logging

import re

from html import unescape

from django.db import transaction
from django.utils import timezone
from django.utils.html import strip_tags

from core.models import StaffNews, StaffNewsStatusChoices


logger = logging.getLogger(__name__)


def _push_body(body: str) -> str:
    body = re.sub(r'<\s*/?\s*(br|p|div|li|tr|h[1-6])\b[^>]*>', ' ', body, flags=re.IGNORECASE)
    return ' '.join(unescape(strip_tags(body)).split())


def build_staff_news_payload(news: StaffNews) -> dict:
    url: str = news.url or '/admin/'
    return {
        'title': news.title,
        'body': _push_body(news.body),
        'url': url,
        'tag': f'staff-news-{news.pk}',
        'renotify': True,
        'requireInteraction': True,
        'silent': False,
        'vibrate': [200, 100, 200],
        'data': {'url': url, 'staff_news_id': news.pk},
    }


def send_staff_news(news_id: int) -> dict:
    """Публикует новость: переводит в SENT и шлёт push адресатам с подпиской.

    Повторный вызов безопасен: публикуется только черновик (select_for_update).
    """
    with transaction.atomic():
        news = StaffNews.objects.select_for_update().get(pk=news_id)
        if news.status != StaffNewsStatusChoices.DRAFT:
            logger.warning('StaffNews %s уже публикуется/опубликована (%s), пропуск', news_id, news.status)
            return {'sent': 0, 'skipped': 0, 'already_processed': True}

        news.status = StaffNewsStatusChoices.SENDING
        news.save(update_fields=['status', 'updated_at'])

    from services.webpush.services import send_user_push

    payload = build_staff_news_payload(news)
    recipients = list(news.get_recipients_queryset())

    sent_count = 0
    skipped_count = 0
    for user in recipients:
        try:
            delivered = send_user_push(user.pk, payload)
        except Exception:
            logger.exception('StaffNews %s: не удалось отправить push пользователю %s', news.pk, user.pk)
            delivered = 0

        if delivered:
            sent_count += 1
        else:
            skipped_count += 1

    news.status = StaffNewsStatusChoices.SENT
    news.sent_at = timezone.now()
    news.push_sent_count = sent_count
    news.push_skipped_count = skipped_count
    news.save(update_fields=['status', 'sent_at', 'push_sent_count', 'push_skipped_count', 'updated_at'])

    logger.info(
        'StaffNews %s опубликована: push получили %s, без подписки %s (адресатов %s)',
        news.pk,
        sent_count,
        skipped_count,
        len(recipients),
    )
    return {'sent': sent_count, 'skipped': skipped_count, 'already_processed': False}
