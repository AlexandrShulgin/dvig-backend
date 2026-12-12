from django.http import HttpRequest
from django.core.cache import cache

from redis.exceptions import LockError

from project.phone_auth import CHALLENGE_PREFIX

from allauth.core.internal import ratelimit


def _invalidate_phone_challenges(phone: str) -> int:
    """Отзывает проверки номера под теми же блокировками, что используются при вводе кода"""

    count = 0
    client = cache.client.get_client(write=True)
    prefix = cache.make_key('')
    # iter_keys неверно снимает KEY_PREFIX с двоеточиями, используем полный префикс кеша
    for key in client.scan_iter(match=cache.client.make_pattern(f'{CHALLENGE_PREFIX}*')):
        challenge = key.decode().removeprefix(prefix)
        if challenge.endswith(':lock'):
            continue
        state = cache.get(challenge)
        if not isinstance(state, dict) or state.get('phone') != phone:
            continue
        with cache.lock(f'{challenge}:lock', timeout=90, blocking_timeout=5):
            state = cache.get(challenge)
            if isinstance(state, dict) and state.get('phone') == phone:
                cache.delete(challenge)
                count += 1
    return count


def reset_phone_auth(*, phone: str, ip: str = '') -> int:
    """Сбрасывает лимиты номера и явно указанного IP, отзывая старые коды без изменения сессий"""

    request = HttpRequest()
    request.client_ip = ip
    for action in ('phone_auth_send', 'request_login_code', 'verify_phone', 'login'):
        for rate in ratelimit.get_rates(app='allauth.account', action=action):
            if rate.per != 'key' and not (rate.per == 'ip' and ip):
                continue
            cache_key = ratelimit.get_cache_key(request, app='allauth.account', action=action, rate=rate, key=phone)
            with ratelimit.cache_lock(cache_key) as locked:
                if not locked:
                    raise LockError('Не удалось заблокировать счётчик отправки')
                cache.delete(cache_key)
    return _invalidate_phone_challenges(phone)
