import string
import secrets

from django.db import models
from django.utils import timezone
from django.core.validators import RegexValidator


KEY_LENGTH = 8
KEY_MAX_LENGTH = 32
KEY_ALPHABET = string.ascii_letters + string.digits  # a-zA-Z0-9

key_validator = RegexValidator(
    regex=r'^[A-Za-z0-9_-]+$',
    message='Ключ может содержать только латинские буквы, цифры, дефис и подчёркивание.',
)


def _generate_key() -> str:
    return ''.join(secrets.choice(KEY_ALPHABET) for _ in range(KEY_LENGTH))


class ShortLink(models.Model):
    """Короткие ссылки"""

    key = models.CharField(
        verbose_name='Ключ',
        max_length=KEY_MAX_LENGTH,
        unique=True,
        db_index=True,
        blank=True,
        validators=[key_validator],
        help_text='Оставьте пустым для автогенерации. Можно задать свой ключ (a-zA-Z0-9, дефис, подчёркивание).',
    )
    url = models.URLField(verbose_name='Целевой URL', max_length=1024)

    hits = models.PositiveIntegerField(verbose_name='Переходов', default=0)

    created_at = models.DateTimeField(verbose_name='Создан', auto_now_add=True)
    expires_at = models.DateTimeField(verbose_name='Действует до', null=True, blank=True)

    class Meta:
        verbose_name = 'Короткая ссылка'
        verbose_name_plural = 'Короткие ссылки'
        ordering = ('-created_at',)

    def __str__(self) -> str:
        return f'/cc/{self.key} → {self.url[:60]}'

    def save(self, *args, **kwargs):
        if not self.key:
            self.key = self.generate_unique_key()
        super().save(*args, **kwargs)

    @classmethod
    def generate_unique_key(cls) -> str:
        """Генерирует случайный ключ, которого ещё нет в базе (до 10 попыток)"""

        for _ in range(10):
            key = _generate_key()
            if not cls.objects.filter(key=key).exists():
                return key

        raise RuntimeError('Не удалось сгенерировать уникальный ключ короткой ссылки')

    @property
    def is_expired(self) -> bool:
        return bool(self.expires_at and self.expires_at <= timezone.now())
