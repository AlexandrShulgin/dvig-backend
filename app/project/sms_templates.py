from django import forms
from django.core.exceptions import ValidationError


def validate_auth_sms_template(value: str) -> None:
    """Проверяет обязательный код и запрещает неизвестные переменные"""

    if '{code}' not in value or '{' in value.replace('{code}', '') or '}' in value.replace('{code}', ''):
        raise ValidationError('Укажите {code}. Другие переменные и фигурные скобки не поддерживаются')
    rendered = value.replace('{code}', '000000')
    if len(rendered.encode('utf-16-be')) > 140:
        raise ValidationError('SMS с кодом должно помещаться в 70 единиц UTF-16')


class AuthSMSTemplateField(forms.CharField):
    default_validators = [validate_auth_sms_template]


def validate_pickup_sms_template(value: str) -> None:
    """Проверяет переменные сообщения о готовности заказа"""

    remaining = value.replace('{order_number}', '').replace('{address}', '')
    if '{order_number}' not in value or '{address}' not in value or '{' in remaining or '}' in remaining:
        raise ValidationError('Укажите {order_number} и {address}. Другие переменные не поддерживаются')


class PickupSMSTemplateField(forms.CharField):
    default_validators = [validate_pickup_sms_template]
