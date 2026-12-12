from django.db import models
from django.conf import settings

from common.fields import SmartForeignKey
from common.models import BaseTimeStampedModel
from common.choices import BaseTextChoices


class OSFamily(models.Model):
    """Семейство ОС"""

    name: str = models.CharField(verbose_name='Название', max_length=32, unique=True)

    created_at = models.DateTimeField(verbose_name='Создан', auto_now_add=True)

    class Meta:
        verbose_name = 'Семейство ОС'
        verbose_name_plural = 'Семейства ОС'

    def __str__(self):
        return self.name


class BrowserFamily(models.Model):
    """Семейство браузера"""

    name: str = models.CharField(verbose_name='Название', max_length=32, unique=True)

    created_at = models.DateTimeField(verbose_name='Создан', auto_now_add=True)

    class Meta:
        verbose_name = 'Семейство браузера'
        verbose_name_plural = 'Семейства браузеров'

    def __str__(self):
        return self.name


class DeviceBrand(models.Model):
    """Бренд устройства"""

    name: str = models.CharField(verbose_name='Название', max_length=32, unique=True)

    created_at = models.DateTimeField(verbose_name='Создан', auto_now_add=True)

    class Meta:
        verbose_name = 'Бренд устройства'
        verbose_name_plural = 'Бренды устройств'

    def __str__(self):
        return self.name


class UserSubscription(BaseTimeStampedModel):
    """Подписки пользователя на WEB Push API"""

    DEVICE_TYPE_CHOICES: list[tuple[int, str]] = [
        (DEVICE_DESKTOP := 1, 'ПК'),
        (DEVICE_MOBILE := 2, 'Смартфон'),
        (DEVICE_TABLET := 3, 'Планшет'),
        (DEVICE_OTHER := 4, 'Другое'),
    ]

    user = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='webpush_subscriptions',
    )

    user_agent: str = models.CharField(verbose_name='User Agent', max_length=1024, blank=True)

    device_type: int = models.PositiveSmallIntegerField(
        verbose_name='Тип устройства', choices=DEVICE_TYPE_CHOICES, default=DEVICE_OTHER
    )

    os_family: OSFamily = SmartForeignKey(OSFamily, null=True, blank=True, on_delete=models.PROTECT)
    browser_family: BrowserFamily = SmartForeignKey(BrowserFamily, null=True, blank=True, on_delete=models.PROTECT)

    device_brand: DeviceBrand = SmartForeignKey(DeviceBrand, null=True, blank=True, on_delete=models.PROTECT)

    endpoint: str = models.URLField(verbose_name='Endpoint', max_length=512, unique=True)

    auth: str = models.CharField(verbose_name='Auth Key', max_length=128)
    p256dh: str = models.CharField(verbose_name='P256DH Key', max_length=128)

    extra_data: dict = models.JSONField(verbose_name='Дополнительные данные', default=dict)

    is_active: bool = models.BooleanField(verbose_name='Активна?', default=True)

    class Meta:
        verbose_name = 'Подписка пользователя'
        verbose_name_plural = 'Подписки пользователей'
        indexes = [models.Index(fields=['user', 'is_active'])]

    def __str__(self):
        return f'{self.user or "Anonymous"} - {self.get_device_type_display()} ({self.browser_family})'

    @classmethod
    def create_from_user_agent(
        cls, user, endpoint: str, auth: str, p256dh: str, user_agent_str: str, extra_data: dict | None = None
    ):
        from .services import create_or_update_subscription

        return create_or_update_subscription(user, endpoint, auth, p256dh, user_agent_str, extra_data)


class WebPushMailingAudienceChoices(BaseTextChoices):
    ALL = 'all', 'Все активные подписки'
    STAFF = 'staff', 'Сотрудники'
    AUTHENTICATED = 'authenticated', 'Авторизованные пользователи'


class WebPushMailingStatusChoices(BaseTextChoices):
    QUEUED = 'queued', 'В очереди'
    SENDING = 'sending', 'Отправляется'
    SENT = 'sent', 'Завершена'
    FAILED = 'failed', 'Ошибка'


class WebPushMailing(BaseTimeStampedModel):
    """Журнал массовых WebPush-рассылок"""

    title: str = models.CharField(verbose_name='Заголовок', max_length=128)
    body: str = models.TextField(verbose_name='Текст')
    url: str = models.CharField(verbose_name='Ссылка', max_length=512, blank=True, default='')
    audience: str = models.CharField(
        verbose_name='Аудитория',
        max_length=WebPushMailingAudienceChoices.get_max_length(),
        choices=WebPushMailingAudienceChoices,
    )
    status: str = models.CharField(
        verbose_name='Статус',
        max_length=WebPushMailingStatusChoices.get_max_length(),
        choices=WebPushMailingStatusChoices,
        default=WebPushMailingStatusChoices.QUEUED,
        db_index=True,
    )
    created_by = SmartForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name='Создал',
        on_delete=models.PROTECT,
        related_name='webpush_mailings',
    )
    target_count: int = models.PositiveIntegerField(verbose_name='Получателей', default=0)
    sent_count: int = models.PositiveIntegerField(verbose_name='Отправлено', default=0)
    failed_count: int = models.PositiveIntegerField(verbose_name='Ошибок', default=0)
    deactivated_count: int = models.PositiveIntegerField(verbose_name='Отключено подписок', default=0)
    started_at = models.DateTimeField(verbose_name='Начата', null=True, blank=True)
    finished_at = models.DateTimeField(verbose_name='Завершена', null=True, blank=True)
    error: str = models.TextField(verbose_name='Ошибка', blank=True, default='')

    class Meta:
        verbose_name = 'WebPush-рассылка'
        verbose_name_plural = 'WebPush-рассылки'
        ordering = ('-created_at',)

    def __str__(self):
        return self.title
