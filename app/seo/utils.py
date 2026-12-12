from urllib.parse import urlsplit, urlunsplit

from django.conf import settings


def format_price(value: int) -> str:
    return f'{int(value):,}'.replace(',', ' ')


def normalize_canonical_url(value: str | None) -> str | None:
    if not value:
        return None

    parsed = urlsplit(value)
    allowed_hosts = {settings.DOMAIN.lower(), f'www.{settings.DOMAIN.lower()}'}
    if parsed.scheme != 'https' or parsed.hostname not in allowed_hosts or parsed.username or parsed.password:
        raise ValueError('canonical_url должен быть HTTPS-адресом текущего сайта')

    return urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path or '/', parsed.query, ''))
