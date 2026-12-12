import logging

from re import sub, UNICODE
from fnmatch import fnmatch
from pathlib import Path
from datetime import date, datetime
from contextlib import suppress
from urllib.parse import urlsplit

from django.conf import settings
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError, PermissionDenied
from django.core.files.base import ContentFile

import phonenumbers

from core.models import filter_by_email, normalize_email
from utils.mnemonic import generate_easy_numeric_code, generate_random_numeric_code
from utils.telegram import send_message_to_developer
from project.phone_auth import new_challenge, start_verification

from allauth.account.models import EmailAddress
from allauth.account.adapter import DefaultAccountAdapter
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter


User = get_user_model()


logger = logging.getLogger(__name__)

TRUSTED_SOCIAL_PROVIDERS: set[str] = {'vk', 'yandex'}
USERNAME_FIELD_MAX_LENGTH: int = User._meta.get_field('username').max_length
SOCIAL_AVATAR_DEFAULT_TIMEOUT_SECONDS = 5
SOCIAL_AVATAR_DEFAULT_MAX_BYTES = 5 * 1024 * 1024
SOCIAL_AVATAR_ALLOWED_HOST_SUFFIXES = {
    'vk': ('vk.com', 'userapi.com', 'vkuserphoto.ru'),
    'yandex': ('avatars.yandex.net', 'avatars.mds.yandex.net', 'yapic.yandex.ru'),
}


def normalize_phone(value: str | None, default_region: str = 'RU') -> str | None:
    """Нормализация номера телефона"""

    if not value:
        return None

    raw = value.strip()
    if not raw:
        return None

    try:
        parsed = phonenumbers.parse(raw, region=default_region)
    except phonenumbers.NumberParseException:
        return None

    if not phonenumbers.is_valid_number(parsed):
        return None

    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def normalize_social_username(value: str | None) -> str | None:
    """Приводит ник из соц. профиля к формату Django username"""

    if not value:
        return None

    username = str(value).strip().lower()
    if '@' in username:
        username = username.split('@', 1)[0]

    username = sub(r'\s+', '_', username)
    username = sub(r'[^\w.@+-]+', '_', username, flags=UNICODE)
    username = sub(r'_+', '_', username).strip('._-+@')

    return username[:USERNAME_FIELD_MAX_LENGTH] or None


def _mask_email(email: str | None) -> str | None:
    """Маскирует EMail для логов"""

    email = normalize_email(email)
    if not email or '@' not in email:
        return email

    name, domain = email.split('@', 1)
    masked_name = name[:2] + '***' if len(name) > 2 else '***'
    return f'{masked_name}@{domain}'


def _mask_phone(phone: str | None) -> str | None:
    """Маскирует телефон для логов"""

    phone = normalize_phone(phone)
    if not phone:
        return None

    return f'{phone[:3]}***{phone[-2:]}'


def extract_email_from_sociallogin(sociallogin) -> str | None:
    """Извлечение EMail"""

    candidates: list[str | None] = []

    user_email = getattr(getattr(sociallogin, 'user', None), 'email', None)
    candidates.append(user_email)

    candidates.extend(
        email_address.email
        for email_address in getattr(sociallogin, 'email_addresses', [])
        if isinstance(email_address, EmailAddress)
    )

    extra_data = getattr(getattr(sociallogin, 'account', None), 'extra_data', {}) or {}
    candidates.extend([extra_data.get('email'), extra_data.get('default_email'), extra_data.get('mail')])

    for candidate in candidates:
        normalized = normalize_email(candidate)
        if normalized:
            return normalized

    return None


def extract_phone_from_sociallogin(sociallogin) -> str | None:
    """Извлечение номера телефона"""

    candidates: list[str | None] = [
        getattr(sociallogin, 'phone', None),
        getattr(getattr(sociallogin, 'user', None), 'phone', None),
    ]

    extra_data = getattr(getattr(sociallogin, 'account', None), 'extra_data', {}) or {}
    default_phone = extra_data.get('default_phone')
    if isinstance(default_phone, dict):
        candidates.append(default_phone.get('number'))
    else:
        candidates.append(default_phone)

    candidates.extend([extra_data.get('phone'), extra_data.get('phone_number'), extra_data.get('mobile_phone')])

    for candidate in candidates:
        normalized = normalize_phone(str(candidate) if candidate is not None else None)
        if normalized:
            return normalized

    return None


def extract_username_candidates_from_sociallogin(sociallogin) -> list[str]:
    """Извлечение возможных никнеймов из соц. профиля"""

    account = getattr(sociallogin, 'account', None)
    provider = getattr(account, 'provider', '') or ''
    uid = str(getattr(account, 'uid', '') or '')
    extra_data = getattr(account, 'extra_data', {}) or {}
    email = extract_email_from_sociallogin(sociallogin)

    raw_candidates: list[str | None] = [
        getattr(getattr(sociallogin, 'user', None), 'username', None),
        extra_data.get('login'),
        extra_data.get('display_name'),
        extra_data.get('screen_name'),
        extra_data.get('domain'),
        extra_data.get('nickname'),
        email,
        f'{provider}{uid}' if provider and uid else None,
    ]

    candidates: list[str] = []
    for raw_candidate in raw_candidates:
        candidate = normalize_social_username(raw_candidate)
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    return candidates


def _build_unique_username(base_username: str | None) -> str:
    """Генерирует свободный username"""

    base_username = normalize_social_username(base_username) or 'user'
    base_username = base_username[:USERNAME_FIELD_MAX_LENGTH]

    if not User.objects.filter(username__iexact=base_username).exists():
        return base_username

    for suffix_number in range(2, 1000):
        suffix = f'-{suffix_number}'
        username = f'{base_username[: USERNAME_FIELD_MAX_LENGTH - len(suffix)]}{suffix}'
        if not User.objects.filter(username__iexact=username).exists():
            return username

    # Почти недостижимый fallback на случай массовых однотипных логинов.
    while True:
        username = f'user{generate_easy_numeric_code()}'
        if not User.objects.filter(username__iexact=username).exists():
            return username


def _ensure_unique_social_username(user, sociallogin) -> None:
    """Подбирает свободный ник для пользователя из соц. авторизации"""

    old_username = getattr(user, 'username', None)
    candidates = extract_username_candidates_from_sociallogin(sociallogin)
    user.username = _build_unique_username(candidates[0] if candidates else None)

    if old_username and old_username != user.username:
        logger.info(
            msg='Ник из соц. профиля занят, подобран свободный username',
            extra={
                'provider': _get_sociallogin_provider(sociallogin),
                'old_username': old_username,
                'new_username': user.username,
            },
        )


def extract_birthday_from_sociallogin(sociallogin) -> date | None:
    """Извлечение даты рождения"""

    extra_data = getattr(getattr(sociallogin, 'account', None), 'extra_data', {}) or {}
    for key in ('birthday', 'birth_date', 'bdate'):
        value = extra_data.get(key)
        if not value:
            continue

        for date_format in ('%Y-%m-%d', '%d.%m.%Y'):
            try:
                return datetime.strptime(str(value), date_format).replace(tzinfo=timezone.UTC).date()
            except ValueError:
                continue

    return None


def extract_gender_from_sociallogin(sociallogin) -> User.Gender | None:
    """Извлечение пола пользователя"""

    account = getattr(sociallogin, 'account', None)
    provider = getattr(account, 'provider', '')
    extra_data = getattr(account, 'extra_data', {}) or {}
    value = extra_data.get('sex')

    if value is None:
        return None

    # VK использует свои числовые коды: 2 - мужской, 1 - женский.
    if provider == 'vk':
        match str(value).strip():
            case '2':
                return User.Gender.MALE
            case '1':
                return User.Gender.FEMALE
            case _:
                return None

    match str(value).strip().lower():
        case 'male':
            return User.Gender.MALE
        case 'female':
            return User.Gender.FEMALE
        case _:
            return None


def _is_allowed_social_avatar_host(provider: str, hostname: str | None) -> bool:
    """Проверяет, что аватар отдан ожидаемым доменом провайдера"""

    if not hostname:
        return False

    hostname = hostname.lower().rstrip('.')
    allowed_suffixes = SOCIAL_AVATAR_ALLOWED_HOST_SUFFIXES.get(provider, ())
    return any(hostname == suffix or hostname.endswith(f'.{suffix}') for suffix in allowed_suffixes)


def _normalize_social_avatar_url(provider: str, avatar_url: str) -> str | None:
    """Нормализует URL аватара и отсекает неожиданные внешние хосты"""

    if avatar_url.startswith('//'):
        avatar_url = f'https:{avatar_url}'
    elif avatar_url.startswith('/'):
        if provider != 'yandex':
            return None
        avatar_url = f'https://avatars.yandex.net{avatar_url}'

    parsed_url = urlsplit(avatar_url)
    if parsed_url.scheme != 'https' or parsed_url.username or parsed_url.password:
        return None

    if not _is_allowed_social_avatar_host(provider=provider, hostname=parsed_url.hostname):
        return None

    return parsed_url.geturl()


def extract_avatar_url_from_sociallogin(sociallogin) -> str | None:
    """Извлечение ссылки на аватар"""

    account = getattr(sociallogin, 'account', None)
    provider = getattr(account, 'provider', '')
    extra_data = getattr(account, 'extra_data', {}) or {}

    candidates: list[str | None] = []

    if provider == 'vk':
        candidates.extend(
            [
                extra_data.get('avatar'),
                extra_data.get('photo_big'),
                extra_data.get('photo_medium'),
                extra_data.get('photo_max_orig'),
                extra_data.get('photo_max'),
                extra_data.get('photo_200'),
                extra_data.get('photo_100'),
            ]
        )

    if provider == 'yandex':
        candidates.extend(
            [
                extra_data.get('picture'),
                extra_data.get('avatar_url'),
            ]
        )
        if not extra_data.get('is_avatar_empty') and (avatar_id := extra_data.get('default_avatar_id')):
            candidates.append(f'https://avatars.yandex.net/get-yapic/{avatar_id}/islands-200')

    for candidate in candidates:
        if not candidate:
            continue

        avatar_url = str(candidate).strip()
        if not avatar_url:
            continue

        if normalized_avatar_url := _normalize_social_avatar_url(provider=provider, avatar_url=avatar_url):
            return normalized_avatar_url

    return None


def _is_unique_email_for_user(*, user, email: str) -> bool:
    """Проверка, что EMail можно безопасно записать пользователю"""

    queryset = filter_by_email(User.objects, email)
    if user.pk:
        queryset = queryset.exclude(pk=user.pk)
    return not queryset.exists()


def _is_unique_phone_for_user(*, user, phone: str) -> bool:
    """Проверка, что номер телефона можно безопасно записать пользователю"""

    queryset = User.objects.filter(phone=phone)
    if user.pk:
        queryset = queryset.exclude(pk=user.pk)
    return not queryset.exists()


def _get_sociallogin_provider(sociallogin) -> str | None:
    """Получение id соц. провайдера"""

    return getattr(getattr(sociallogin, 'account', None), 'provider', None)


def _is_trusted_sociallogin(sociallogin) -> bool:
    """Проверка, что данным соц. провайдера можно доверять"""

    return _get_sociallogin_provider(sociallogin) in TRUSTED_SOCIAL_PROVIDERS


def _get_sociallogin_diagnostic_context(sociallogin, request=None) -> dict:
    """Собирает безопасный контекст для диагностики соц. авторизации"""

    account = getattr(sociallogin, 'account', None)
    extra_data = getattr(account, 'extra_data', {}) or {}
    email = extract_email_from_sociallogin(sociallogin)
    phone = extract_phone_from_sociallogin(sociallogin)
    email_user = filter_by_email(User.objects, email).only('id').first() if email else None
    phone_user = User.objects.filter(phone=phone).only('id').first() if phone else None

    context: dict = {
        'provider': _get_sociallogin_provider(sociallogin),
        'uid': str(getattr(account, 'uid', '') or ''),
        'email': email,  # _mask_email(email),
        'phone': phone,  # _mask_phone(phone),
        'email_user_id': getattr(email_user, 'id', None),
        'phone_user_id': getattr(phone_user, 'id', None),
        'extra_data': extra_data,
        'email_addresses_count': len(getattr(sociallogin, 'email_addresses', [])),
        'username_candidates': extract_username_candidates_from_sociallogin(sociallogin),
    }

    if request is not None:
        context.update(
            {
                'path': getattr(request, 'path', None),
                'client_ip': getattr(request, 'client_ip', None),
            }
        )

    return context


def _diagnose_sociallogin_auto_signup(sociallogin, request=None) -> tuple[list[str], dict]:
    """Определяет причины, почему allauth не сможет создать нового пользователя"""

    _prepare_trusted_sociallogin(sociallogin)

    reasons: list[str] = []
    context = _get_sociallogin_diagnostic_context(sociallogin=sociallogin, request=request)

    if not _is_trusted_sociallogin(sociallogin):
        reasons.append('untrusted_provider')

    if not extract_email_from_sociallogin(sociallogin):
        reasons.append('missing_email')
    elif context['email_user_id']:
        reasons.append('email_already_exists')

    if not extract_phone_from_sociallogin(sociallogin):
        reasons.append('missing_phone')
    elif context['phone_user_id']:
        reasons.append('phone_already_exists')

    if context['email_user_id'] and context['phone_user_id'] and context['email_user_id'] != context['phone_user_id']:
        reasons.append('email_phone_match_different_users')

    if not reasons:
        reasons.append('unknown')

    return reasons, context


def _report_sociallogin_auto_signup_denied(sociallogin, request=None, stage: str = 'unknown') -> None:
    """Логирует и отправляет разработчику причину отказа social signup"""

    if getattr(sociallogin, '_dvig_auto_signup_denied_reported', False):
        return

    sociallogin._dvig_auto_signup_denied_reported = True
    reasons, context = _diagnose_sociallogin_auto_signup(sociallogin=sociallogin, request=request)

    logger.warning(
        msg='Соц. авторизация не прошла автоматическую регистрацию',
        extra={'stage': stage, 'reasons': reasons, 'sociallogin': context},
    )

    lines = [
        'Social login: отказ авто-регистрации!',
        '',
        f'stage: {stage}',
        f'reasons: {", ".join(reasons)}',
        f'provider: {context["provider"]}',
        f'uid: {context["uid"]}',
        f'email: {context["email"]}',
        f'phone: {context["phone"]}',
        f'email_user_id: {context["email_user_id"]}',
        f'phone_user_id: {context["phone_user_id"]}',
        f'path: {context.get("path")}',
        f'client_ip: {context.get("client_ip")}',
        f'extra_data: {context}',
    ]
    send_message_to_developer('\n'.join(lines))


def _prepare_trusted_sociallogin(sociallogin) -> None:
    """Помечает данные доверенного соц. провайдера как готовые для allauth"""

    if not _is_trusted_sociallogin(sociallogin):
        return

    # Allauth проверяет phone/email_addresses до сохранения пользователя.
    phone = extract_phone_from_sociallogin(sociallogin)
    if phone:
        sociallogin.phone = phone
        sociallogin.phone_verified = True

    email = extract_email_from_sociallogin(sociallogin)
    if not email:
        return

    matched_email = False
    for email_address in getattr(sociallogin, 'email_addresses', []):
        if normalize_email(email_address.email) == email:
            email_address.email = email
            email_address.verified = True
            email_address.primary = True
            matched_email = True
        else:
            email_address.primary = False

    if not matched_email:
        sociallogin.email_addresses.insert(0, EmailAddress(email=email, verified=True, primary=True))


def _get_existing_user_for_sociallogin(sociallogin) -> User | None:
    """Поиск существующего пользователя по доверенным данным соц. профиля"""

    _prepare_trusted_sociallogin(sociallogin)

    if not _is_trusted_sociallogin(sociallogin):
        return None

    provider = _get_sociallogin_provider(sociallogin)

    users: list[User] = []

    phone = extract_phone_from_sociallogin(sociallogin)
    if phone:
        with suppress(User.DoesNotExist):
            users.append(User.objects.get(phone=phone))

    email = extract_email_from_sociallogin(sociallogin)
    if email:
        with suppress(User.DoesNotExist):
            users.append(filter_by_email(User.objects, email).get())

    unique_users = {user.pk: user for user in users}
    if len(unique_users) == 1:
        return next(iter(unique_users.values()))

    if len(unique_users) > 1:
        logger.warning(
            msg='Соц. профиль соответствует нескольким пользователям',
            extra={'provider': provider, 'phone': phone, 'email': email, 'user_ids': list(unique_users.keys())},
        )

    return None


def _can_auto_signup_sociallogin(sociallogin) -> bool:
    """Проверка, что соц. профиль можно безопасно зарегистрировать автоматически"""

    _prepare_trusted_sociallogin(sociallogin)

    if not _is_trusted_sociallogin(sociallogin):
        return False

    # Без обоих обязательных полей не даем allauth перейти на форму дозаполнения.
    email = extract_email_from_sociallogin(sociallogin)
    if not email or not is_russian_email(email) or filter_by_email(User.objects, email).exists():
        return False

    phone = extract_phone_from_sociallogin(sociallogin)
    return bool(phone) and not User.objects.filter(phone=phone).exists()


def _download_avatar_content(adapter: DefaultSocialAccountAdapter, avatar_url: str) -> ContentFile | None:
    """Загрузка аватарки по URL"""

    max_bytes: int = int(getattr(settings, 'SOCIAL_AVATAR_MAX_BYTES', SOCIAL_AVATAR_DEFAULT_MAX_BYTES))
    timeout: int = int(getattr(settings, 'SOCIAL_AVATAR_DOWNLOAD_TIMEOUT', SOCIAL_AVATAR_DEFAULT_TIMEOUT_SECONDS))

    try:
        with adapter.get_requests_session() as session:
            response = session.get(avatar_url, stream=True, timeout=timeout)
            response.raise_for_status()

            content_length = response.headers.get('Content-Length')
            if content_length and int(content_length) > max_bytes:
                logger.warning(msg='Аватар соц. профиля превышает лимит размера', extra={'avatar_url': avatar_url})
                return None

            content: list[bytes] = []
            total_size = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue

                total_size += len(chunk)
                if total_size > max_bytes:
                    logger.warning(msg='Аватар соц. профиля превышает лимит размера', extra={'avatar_url': avatar_url})
                    return None
                content.append(chunk)
    except Exception as error:
        logger.exception(msg=f'Не удалось загрузить аватар: {error}', extra={'avatar_url': avatar_url})
        return None

    ext = Path(urlsplit(avatar_url).path).suffix.lower() or '.jpg'
    return ContentFile(b''.join(content), name=f'social-avatar{ext}')


RUSSIAN_EMAIL_DOMAINS: tuple[str, ...] = (
    '*.ru',  # Все .ru-домены (mail.ru, yandex.ru, rambler.ru, …)
    '*.рф',  # Все .рф-домены
    '*.su',  # Советский .su (используется некоторыми РФ-сервисами)
    '*.рус',  # Новый кириллический домен
    '*.xn--p1ai',  # Punycode для .рф
)


def is_russian_email(email: str) -> bool:
    """Проверяет, принадлежит ли email российскому почтовому домену

    Поддерживает как точные домены, так и wildcard-паттерны (*.example.ru)
    """

    if not email or '@' not in email:
        return False

    domain = email.rsplit('@', 1)[-1].lower().strip()
    if not domain:
        return False

    return any(fnmatch(domain, pattern) for pattern in RUSSIAN_EMAIL_DOMAINS)


def validate_russian_email(email: str) -> None:
    """Валидирует email на принадлежность к российскому домену

    Выбрасывает ValidationError для иностранных почтовых сервисов
    """

    if not is_russian_email(email):
        raise ValidationError(
            'Разрешена регистрация только с российских почтовых сервисов '
            '(mail.ru, yandex.ru, rambler.ru и другие .ru-домены)',
            code='foreign_email',
        )


class AccountAdapter(DefaultAccountAdapter):
    """Собственный AccountAdapter для авторизаций через номер"""

    def save_user(self, request, user, form, commit=True):
        """Сохраняет телефон до генерации username моделью"""

        auto_username = not form.cleaned_data.get('username')
        user = super().save_user(request=request, user=user, form=form, commit=False)
        if auto_username:
            user.username = ''
        if commit:
            user.save()
        return user

    def is_open_for_signup(self, request):
        """Регистрация доступна только после подтверждения телефона"""

        return False

    def clean_email(self, email: str, **kwargs) -> str:
        """Запрещаем иностранные почтовые сервисы при регистрации"""

        email = normalize_email(super().clean_email(email, **kwargs))
        if not email:
            raise ValidationError('Укажите корректный EMail')
        if (
            filter_by_email(User.objects, email).exclude(email__iexact=email).exists()
            or filter_by_email(EmailAddress.objects, email).exclude(email__iexact=email).exists()
        ):
            raise ValidationError('Пользователь с таким EMail уже существует')
        validate_russian_email(email)
        return email

    def get_client_ip(self, request):
        """Переопределение получение IP из ClientIPMiddleware"""

        ip = request.client_ip
        if not ip:
            raise PermissionDenied('Не удалось определить ваш IP адрес!')

        return ip

    def generate_login_code(self) -> str:
        """Создание одноразового кода для входа"""

        return generate_random_numeric_code()

    def generate_password_reset_code(self) -> str:
        """Создание кода для сброса пароля"""

        return generate_random_numeric_code()

    def generate_email_verification_code(self) -> str:
        """Создание кода для подтверждения почты"""

        return generate_random_numeric_code()

    def generate_phone_verification_code(self, *, user, phone: str) -> str:
        """Создаёт ссылку на проверку телефона для общего слота кода allauth"""

        return new_challenge()

    def clean_phone(self, phone: str) -> str:
        """Отчистка и проверка номера телефона"""

        normalized_phone: str | None = normalize_phone(phone)
        if not normalized_phone:
            raise ValidationError('Некорректный номер телефона')

        return normalized_phone

    def send_verification_code_sms(self, user, phone: str, code: str, **kwargs):
        """Отправка кода подтверждения в СМС"""

        logger.info(
            msg=f'Пользователь {user} запросил новый код на номер {phone}',
            extra={'user': user, 'phone': phone},  # , 'code': code
        )
        start_verification(self.request, challenge=code, phone=phone)

    def send_unknown_account_sms(self, phone: str, **kwargs) -> None:
        """Отправка кода подтверждения в СМС для неизвестного пользователя"""

        logger.info(msg=f'Кто-то запросил новый код на номер {phone}', extra={'phone': phone})

    def set_phone(self, user, phone: str, verified: bool):
        """Запись номера телефона в модель пользователя"""

        # verified=True приходит от доверенного соц. провайдера или после SMS-кода
        user.phone = self.clean_phone(phone)
        user.phone_verified_at = timezone.now() if verified else None
        if not user._state.adding:
            user.save(update_fields=('phone', 'phone_verified_at'))

    def get_phone(self, user) -> tuple[str, bool] | None:
        """Получение номера телефона пользователя"""

        if not getattr(user, 'phone', None):
            return None

        return str(user.phone), bool(getattr(user, 'phone_verified_at', None))

    def set_phone_verified(self, user, phone: str):
        """Запись номера телефона после верификаций в модель пользователя"""

        self.set_phone(user=user, phone=phone, verified=True)

    def get_user_by_phone(self, phone: str):
        """Получение пользователя по номеру телефона"""

        try:
            return User.objects.get(phone=self.clean_phone(phone))
        except User.DoesNotExist:
            return None


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    """Адаптер соц. авторизаций с заполнением данных из профиля провайдера"""

    def is_open_for_signup(self, request, sociallogin):
        """Разрешаем регистрацию только при полных доверенных данных"""

        is_allowed = _can_auto_signup_sociallogin(sociallogin)
        if not is_allowed:
            _report_sociallogin_auto_signup_denied(sociallogin=sociallogin, request=request, stage='is_open_for_signup')

        return is_allowed

    def is_auto_signup_allowed(self, request, sociallogin):
        """Запрещает авто-регистрацию без телефона"""

        if not super().is_auto_signup_allowed(request=request, sociallogin=sociallogin):
            _report_sociallogin_auto_signup_denied(
                sociallogin=sociallogin, request=request, stage='allauth_is_auto_signup_allowed'
            )
            return False

        is_allowed = _can_auto_signup_sociallogin(sociallogin)
        if not is_allowed:
            _report_sociallogin_auto_signup_denied(
                sociallogin=sociallogin, request=request, stage='is_auto_signup_allowed'
            )

        return is_allowed

    def populate_user(self, request, sociallogin, data):
        """Заполняет пользователя данными соц. профиля до сохранения"""

        _prepare_trusted_sociallogin(sociallogin)
        user = super().populate_user(request=request, sociallogin=sociallogin, data=data)
        _ensure_unique_social_username(user=user, sociallogin=sociallogin)
        self._apply_social_data(user=user, sociallogin=sociallogin)

        return user

    def pre_social_login(self, request, sociallogin):
        """Обновляет недостающие данные у уже существующего пользователя"""

        _prepare_trusted_sociallogin(sociallogin)
        super().pre_social_login(request=request, sociallogin=sociallogin)

        if not sociallogin.is_existing:
            user = _get_existing_user_for_sociallogin(sociallogin)
            if not user:
                return

            update_fields = self._apply_social_data(user=user, sociallogin=sociallogin)
            if update_fields:
                user.save(update_fields=update_fields)
            sociallogin.connect(request=request, user=user)
            return

        user = sociallogin.user
        update_fields = self._apply_social_data(user=user, sociallogin=sociallogin)
        if update_fields:
            user.save(update_fields=update_fields)

    def _apply_social_data(self, user, sociallogin) -> list[str]:
        """Проставляет email/phone/gender/birthday/avatar, если они пустые"""

        # TODO: Подумать что делать если юзер сам его удалил

        update_fields: list[str] = []

        if not getattr(user, 'email', None):
            email = extract_email_from_sociallogin(sociallogin)
            if email and _is_unique_email_for_user(user=user, email=email):
                user.email = email
                update_fields.append('email')

        phone = extract_phone_from_sociallogin(sociallogin)
        if phone:
            current_phone = normalize_phone(str(getattr(user, 'phone', '') or ''))
            if not current_phone and _is_unique_phone_for_user(user=user, phone=phone):
                user.phone = phone
                update_fields.append('phone')
                current_phone = phone
            # Тот же номер от доверенного провайдера подтверждает текущий телефон.
            if (
                _is_trusted_sociallogin(sociallogin)
                and current_phone == phone
                and not getattr(user, 'phone_verified_at', None)
            ):
                user.phone_verified_at = timezone.now()
                update_fields.append('phone_verified_at')

        if not getattr(user, 'gender', None):
            gender = extract_gender_from_sociallogin(sociallogin)
            if gender:
                user.gender = gender
                update_fields.append('gender')

        if not getattr(user, 'birthday', None):
            birthday = extract_birthday_from_sociallogin(sociallogin)
            if birthday:
                user.birthday = birthday
                update_fields.append('birthday')

        if not getattr(user, 'avatar', None):
            avatar_url = extract_avatar_url_from_sociallogin(sociallogin)
            if avatar_url and (avatar_content := _download_avatar_content(self, avatar_url)):
                user.avatar = avatar_content
                update_fields.append('avatar')

        return update_fields
