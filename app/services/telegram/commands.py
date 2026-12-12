"""Команды диагностики Telegram без доступа к персональным данным"""

from django.conf import settings
from django.urls import reverse

from constance import config


def is_admin(user_id: int | None, chat_id: int, chat_type: str) -> bool:
    """Разрешает команды только выбранным пользователям и доверенному чату"""

    allowed = {value.strip() for value in config.TELEGRAM_ADMIN_USER_IDS.split(',')}
    return bool(
        user_id
        and str(user_id) in allowed
        and ((chat_type == 'private' and chat_id == user_id) or chat_id == config.TELEGRAM_MAIN_CHAT_ID != 0)
    )


def health() -> str:
    """Проверяет доступность базы, Redis и работающих Celery-воркеров"""

    from core.views import _check_redis, _check_database
    from project.celery import app

    lines = ['Состояние сервисов:']
    for name, check in (('PostgreSQL', _check_database), ('Redis', _check_redis)):
        try:
            check()
        except Exception:
            lines.append(f'{name}: недоступен')
        else:
            lines.append(f'{name}: работает')
    try:
        workers = app.control.inspect(timeout=1).ping() or {}
    except Exception:
        workers = {}
    lines.append(f'Celery: воркеров отвечает {len(workers)}' if workers else 'Celery: воркеры не ответили')
    return '\n'.join(lines)


def order_details(argument: str) -> str:
    """Возвращает основные сведения о заказе по его публичному номеру"""

    from order.models import Order

    if not argument.isascii() or not argument.isdecimal() or len(argument) > 19:
        return 'Использование: /order <номер заказа>'
    number = int(argument)
    if number < 1 or number > 9223372036854775807:
        return 'Использование: /order <номер заказа>'
    order = Order.objects.select_related('seller', 'city').filter(number=number).first()
    if order is None:
        return 'Заказ не найден'
    lines = [
        f'Заказ №{order.number}',
        f'Статус: {order.get_status_display()}',
        f'Продавец: {order.seller.name}',
        f'Город: {order.city.name}',
        f'Получение: {order.get_delivery_method_display()}',
        f'Итого: {order.total_snapshot} ₽',
        'Товары:',
    ]
    lines.extend(
        f'• {item.product.name[:100]} × {item.quantity} — {item.line_total} ₽'
        for item in order.items.select_related('product').order_by('pk')[:20]
    )
    admin_url = f'https://{settings.DOMAIN}{reverse("admin:order_order_change", args=[order.pk])}'
    return '\n'.join([*lines, admin_url])


def queue_status() -> str:
    """Показывает ожидающие и выполняемые задачи Celery без их содержимого"""

    from kombu.exceptions import ChannelError

    from project.celery import app

    lines = ['Очереди Celery:']
    try:
        with app.connection_for_read(connect_timeout=2) as connection:
            connection.ensure_connection(max_retries=0)
            for name in sorted(app.amqp.queues):
                queue = connection.SimpleQueue(name)
                try:
                    try:
                        count = queue.qsize()
                    except ChannelError as error:
                        if not error.args or str(error.args[0]) != '404':
                            raise
                        count = 0
                    lines.append(f'{name}: ожидает {count}')
                finally:
                    queue.close()
    except Exception:
        lines.append('Брокер недоступен')
    try:
        inspector = app.control.inspect(timeout=1)
        active = inspector.active()
        reserved = inspector.reserved()
        if active is None or reserved is None:
            lines.append('Воркеры не ответили')
        else:
            lines.append(f'Выполняется: {sum(len(tasks) for tasks in active.values())}')
            lines.append(f'Зарезервировано воркерами: {sum(len(tasks) for tasks in reserved.values())}')
    except Exception:
        lines.append('Не удалось получить состояние воркеров')
    return '\n'.join(lines)
