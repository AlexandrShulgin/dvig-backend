import logging

from abc import ABC, abstractmethod

from django.conf import settings
from django.utils.module_loading import import_string

from smsaero import SmsAero
from constance import config

from utils.telegram import send_to_log, send_telegram_message


logger = logging.getLogger(__name__)


def _mask_phone(phone: str) -> str:
    return f'***{phone[-4:]}'


def create_smsaero_client(signature: str) -> SmsAero:
    """Создаёт клиент с проверенными настройками и единственным HTTPS-шлюзом"""

    email = config.SMSAERO_EMAIL
    api_key = config.SMSAERO_API_KEY
    if not all((email, api_key, signature)):
        raise RuntimeError('Не заданы данные для подключения к SMS Aero')
    # SDK после ошибки TLS переключает следующий шлюз на HTTP; одного шлюза достаточно, чтобы запретить это
    return SmsAero(email=email, api_key=api_key, signature=signature, url_gate='@gate.smsaero.ru/v2/', timeout=10)


class BaseSMSBackend(ABC):
    @abstractmethod
    def send_message(self, *, phone: str, text: str) -> bool:
        """
        Отправка СМС сообщения
        :param phone: номер телефона, в формате +71234567890
        :param text: сообщение
        """
        raise NotImplementedError


class ConsoleSMSBackend(BaseSMSBackend):
    """Логирование отправленных СМС в консоль"""

    def send_message(self, *, phone: str, text: str) -> bool:
        logger.info(msg=f'{self.__class__.__name__}: phone={_mask_phone(phone)} text_len={len(text)}')
        return True


class DevTelegramSMSBackend(BaseSMSBackend):
    """Логирование отправленных СМС в Telegram Chat"""

    def send_message(self, *, phone: str, text: str) -> bool:
        send_to_log(text=f'{self.__class__.__name__}: phone={_mask_phone(phone)} text_len={len(text)}')
        return True


class SMSAeroBackend(BaseSMSBackend):
    """
    Отправка СМС через SMSAero
    PyPi: https://pypi.org/project/smsaero-api/
    Документация: https://smsaero.ru/integration/documentation/api/
    """

    def send_message(self, *, phone: str, text: str) -> bool:
        signature = config.SMSAERO_SIGNATURE or SmsAero.SIGNATURE
        api = create_smsaero_client(signature)
        api.send_sms(number=int(phone), text=text, sign=signature)
        return True


def _notify_debug_sms(*, phone: str, text: str, error: str = '') -> None:
    if not settings.DEBUG:
        return
    status = f'Ошибка отправки SMS: {error}' if error else 'SMS отправлено'
    try:
        send_telegram_message(
            chat_id=config.TELEGRAM_MAIN_CHAT_ID,
            message_thread_id=config.TELEGRAM_SMS_THREAD_ID,
            text=f'{status}\nНомер: {phone}\n{text}',
        )
    except Exception:
        logger.exception('Не удалось продублировать SMS в Telegram')


def send_sms_message(phone: str, text: str) -> bool:
    """Отправка СМС сообщения"""

    try:
        backend_path = getattr(settings, 'SMS_BACKEND', 'project.sms_backends.ConsoleSMSBackend')
        backend_cls = import_string(backend_path)
        result = backend_cls().send_message(phone=phone, text=text)
    except Exception as error:
        logger.exception(f'Ошибка при отправке СМС phone={_mask_phone(phone)}: {error}')
        _notify_debug_sms(phone=phone, text=text, error=f'{type(error).__name__}: {error}')
        raise

    _notify_debug_sms(phone=phone, text=text, error='' if result else 'SMS-бэкенд вернул False')
    return result
