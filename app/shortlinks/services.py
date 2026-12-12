from django.utils import timezone
from django.db.models import Q

from .models import ShortLink, _generate_key


def get_or_create_short_link(url: str, *, expires_at=None) -> ShortLink:
    """Возвращает существующую короткую ссылку для URL или создаёт новую.

    Для одного и того же URL всегда возвращает одну запись —
    повторные вызовы (например, при перепосылке СМС) не плодят дубликаты.
    """

    now = timezone.now()
    active_link_filter = Q(expires_at__isnull=True) | Q(expires_at__gt=now)
    if existing := ShortLink.objects.filter(active_link_filter, url=url).first():
        return existing

    return _create_short_link(url, expires_at=expires_at)


def _create_short_link(url: str, *, expires_at=None) -> ShortLink:
    """Создаёт новую короткую ссылку с уникальным ключом (до 10 попыток)"""

    for _ in range(10):
        key = _generate_key()
        link, created = ShortLink.objects.get_or_create(key=key, defaults={'url': url, 'expires_at': expires_at})
        if created:
            return link

    raise RuntimeError('Не удалось сгенерировать уникальный ключ короткой ссылки')
