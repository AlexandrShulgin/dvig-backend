import re
import time
import secrets

from abc import ABC, abstractmethod
from enum import StrEnum

from django.conf import settings
from django.urls import reverse
from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.utils.crypto import salted_hmac, constant_time_compare
from django.core.exceptions import ValidationError
from django.utils.module_loading import import_string

from smsaero import SmsAero, SmsAeroException
from constance import config

from utils.mnemonic import generate_easy_numeric_code
from project.sms_backends import send_sms_message, create_smsaero_client
from project.sms_templates import validate_auth_sms_template

from allauth.core.internal import ratelimit


CHALLENGE_PREFIX = 'phone-auth:'
SESSION_KEY = 'phone_auth_challenge'
REGISTRATION_SESSION_KEY = 'phone_auth_registration'


class VerificationStatus(StrEnum):
    PENDING = 'pending'
    CODE_REQUIRED = 'code_required'
    VERIFIED = 'verified'
    FAILED = 'failed'
    EXPIRED = 'expired'


class VerificationPendingError(Exception):
    """Оператор ещё обрабатывает подтверждение, попытка ввода не считается ошибкой"""


class BasePhoneAuthBackend(ABC):
    """Общий интерфейс шлюзов проверки номера телефона"""

    @abstractmethod
    def start(self, *, phone: str, callback_url: str, registration: bool = False) -> dict:
        raise NotImplementedError

    @abstractmethod
    def verify(self, *, state: dict, code: str) -> VerificationStatus:
        raise NotImplementedError

    def status(self, *, state: dict) -> VerificationStatus:  # noqa: ARG002
        return VerificationStatus.CODE_REQUIRED


class SMSCodeBackend(BasePhoneAuthBackend):
    """Отправляет наш случайный код через настроенный SMS_BACKEND"""

    def start(self, *, phone: str, callback_url: str, registration: bool = False) -> dict:  # noqa: ARG002
        code = generate_easy_numeric_code().replace('-', '')
        template = config.SMS_REGISTRATION_TEMPLATE if registration else config.SMS_AUTH_TEMPLATE
        try:
            validate_auth_sms_template(template)
        except ValidationError as error:
            raise RuntimeError('Неверный шаблон SMS для входа') from error
        if not send_sms_message(phone=phone, text=template.replace('{code}', code)):
            raise RuntimeError('Не удалось отправить код подтверждения')
        return {'code_hash': salted_hmac('phone-auth-code', code).hexdigest()}

    def verify(self, *, state: dict, code: str) -> VerificationStatus:
        code_hash = salted_hmac('phone-auth-code', code).hexdigest()
        if constant_time_compare(code_hash, state['code_hash']):
            return VerificationStatus.VERIFIED
        return VerificationStatus.CODE_REQUIRED


class SMSAeroMobileIDBackend(BasePhoneAuthBackend):
    """Проверяет номер через SIM-PUSH или OTP, управляемые SMS Aero"""

    def _client(self, signature: str) -> SmsAero:
        return create_smsaero_client(signature)

    def start(self, *, phone: str, callback_url: str, registration: bool = False) -> dict:  # noqa: ARG002
        signature = config.SMSAERO_SIGNATURE
        result = self._client(signature).send_mobile_id(number=int(phone), callback_url=callback_url)
        if not isinstance(result.get('id'), int) or isinstance(result['id'], bool) or result['id'] <= 0:
            raise ValueError('SMS Aero не вернул ID авторизации')
        return {'request_id': result['id'], 'signature': signature}

    def _status(self, result: dict) -> VerificationStatus:
        if type(result.get('status')) is not int:
            return VerificationStatus.FAILED
        return {
            0: VerificationStatus.PENDING,
            8: VerificationStatus.PENDING,
            3: VerificationStatus.CODE_REQUIRED,
            1: VerificationStatus.VERIFIED,
            2: VerificationStatus.FAILED,
            16: VerificationStatus.FAILED,
        }.get(result.get('status'), VerificationStatus.FAILED)

    def status(self, *, state: dict) -> VerificationStatus:
        try:
            result = self._client(state['signature']).mobile_id_status(req_id=state['request_id'])
        except SmsAeroException as error:
            if str(error).lower() == 'session not found':
                return VerificationStatus.EXPIRED
            raise
        status = self._status(result)
        if state.get('otp_submitted') and status == VerificationStatus.CODE_REQUIRED:
            return VerificationStatus.PENDING
        return status

    def verify(self, *, state: dict, code: str) -> VerificationStatus:
        status = self.status(state=state)
        if status != VerificationStatus.CODE_REQUIRED or not code:
            return status
        try:
            result = self._client(state['signature']).verify_mobile_id(req_id=state['request_id'], code=code)
        except SmsAeroException as error:
            if str(error).lower() == 'invalid otp code':
                return VerificationStatus.CODE_REQUIRED
            if str(error).lower() == 'session not found':
                return VerificationStatus.EXPIRED
            raise
        status = self._status(result)
        if status in (VerificationStatus.PENDING, VerificationStatus.CODE_REQUIRED):
            state['otp_submitted'] = True
            return VerificationStatus.PENDING
        return status


def new_challenge() -> str:
    """Создаёт непрозрачную ссылку для слота кода allauth, данные хранятся только в Redis"""

    return CHALLENGE_PREFIX + secrets.token_urlsafe(32)


def start_verification(request, *, challenge: str, phone: str) -> None:
    """Начинает новую проверку и отзывает предыдущую попытку этой сессии"""

    backend_path = settings.PHONE_AUTH_BACKEND
    ratelimit.consume(
        request,
        app='allauth.account',
        action='phone_auth_send',
        key=phone,
        raise_exception=True,
        limit_get=True,
    )
    callback_url = f'https://{settings.DOMAIN}{reverse("smsaero-mobile-id-webhook")}'
    registration = not getattr(request, 'user', None) or not request.user.is_authenticated
    if registration:
        registration = not get_user_model().objects.filter(phone=phone).exists()
    state = import_string(backend_path)().start(phone=phone, callback_url=callback_url, registration=registration)
    state.update(backend=backend_path, phone=phone, attempts=0, expires_at=time.time() + settings.PHONE_AUTH_TIMEOUT)
    previous = request.session.get(SESSION_KEY)
    if previous:
        cache.delete(previous)
    registration = request.session.pop(REGISTRATION_SESSION_KEY, None)
    if registration:
        cache.delete(registration)
    cache.set(challenge, state, timeout=settings.PHONE_AUTH_TIMEOUT)
    request.session[SESSION_KEY] = challenge


def _load_state(request, challenge: str) -> dict | None:
    if not challenge.startswith(CHALLENGE_PREFIX) or request.session.get(SESSION_KEY) != challenge:
        return None
    state = cache.get(challenge)
    if not state or state['expires_at'] <= time.time():
        return None
    return state


def verification_status(request, *, challenge: str) -> VerificationStatus:
    """Проверяет статус у шлюза не чаще раза в две секунды без завершения входа"""

    with cache.lock(f'{challenge}:lock', timeout=90, blocking_timeout=5):
        state = _load_state(request, challenge)
        if not state:
            return VerificationStatus.EXPIRED
        if state.get('status_at', 0) + 2 > time.time():
            return VerificationStatus(state['status'])
        status = import_string(state['backend'])().status(state=state)
        state.update(status=status.value, status_at=time.time())
        cache.set(challenge, state, timeout=max(1, int(state['expires_at'] - time.time())))
        return status


def verify_code(request, *, challenge: str, code: str) -> bool:
    """Проверяет OTP или SIM-PUSH, ограничивает попытки и однократно потребляет успешную проверку"""

    with cache.lock(f'{challenge}:lock', timeout=90, blocking_timeout=5):
        state = _load_state(request, challenge)
        if not state:
            return False
        if state['attempts'] >= settings.PHONE_AUTH_MAX_ATTEMPTS:
            return False
        code_length = 6 if state['backend'] == 'project.phone_auth.SMSCodeBackend' else 4
        if code and not re.fullmatch(rf'[0-9]{{{code_length}}}', code):
            status = VerificationStatus.CODE_REQUIRED
        else:
            status = import_string(state['backend'])().verify(state=state, code=code)
        if state['expires_at'] <= time.time():
            cache.delete(challenge)
            return False
        if status == VerificationStatus.VERIFIED:
            cache.delete(challenge)
            request.session.pop(SESSION_KEY, None)
            return True
        if status == VerificationStatus.PENDING:
            state.update(status=status.value, status_at=time.time())
            cache.set(challenge, state, timeout=max(1, int(state['expires_at'] - time.time())))
            raise VerificationPendingError
        state['attempts'] += 1
        state.update(status=status.value, status_at=time.time())
        if state['attempts'] >= settings.PHONE_AUTH_MAX_ATTEMPTS or status in (
            VerificationStatus.EXPIRED,
            VerificationStatus.FAILED,
        ):
            cache.delete(challenge)
        else:
            cache.set(challenge, state, timeout=max(1, int(state['expires_at'] - time.time())))
        return False
