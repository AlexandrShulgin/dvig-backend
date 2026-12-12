from re import fullmatch
from uuid import uuid4
from secrets import randbelow
from datetime import date

from django.db import models, transaction, IntegrityError
from django.utils import timezone
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.contrib.auth.models import AbstractUser
from django.db.models.functions import Lower, Replace
from django.contrib.auth.validators import UnicodeUsernameValidator

from phonenumber_field.modelfields import PhoneNumberField

from common.fields import SmartForeignKey, SmartImageField
from common.models import SortOrderMixin, BaseTimeStampedModel, OnlyTimeStampedModel
from common.choices import BaseTextChoices
from common.constraints import SmartUniqueConstraint

from simple_history.models import HistoricalRecords


USER_ID_MIN, USER_ID_MAX = 100_000_000, 999_999_999


def calculate_age(birthday: date | None) -> int | None:
    """Расчёт дня рождения на сегодняшний день"""

    if birthday is None:
        return None

    today = timezone.localdate()
    age = today.year - birthday.year
    if (today.month, today.day) < (birthday.month, birthday.day):
        age -= 1

    return age


def generate_user_id() -> int:
    """Случайный ID пользователя в заданном диапазоне"""

    return USER_ID_MIN + randbelow(USER_ID_MAX - USER_ID_MIN + 1)


def phone_to_username(phone: object) -> str:
    """Возвращает только цифры телефона для логина"""

    return ''.join(char for char in str(phone) if char.isdigit())


def normalize_email(value: str | None) -> str | None:
    """Нормализует регистр и пробелы email"""

    if not value:
        return None

    return value.strip().lower() or None


def filter_by_email(queryset: models.QuerySet, value: str | None) -> models.QuerySet:
    """Фильтрует queryset с учётом незначащих точек в Gmail"""

    email = normalize_email(value)
    if not email:
        return queryset.none()

    if email.endswith('@gmail.com'):
        return queryset.annotate(
            _gmail_email=Replace(Lower('email'), models.Value('.'), models.Value('')),
        ).filter(email__iendswith='@gmail.com', _gmail_email=email.replace('.', ''))

    return queryset.filter(email__iexact=email)


class User(AbstractUser):
    """Переопределенная модель пользователей"""

    class Gender(models.IntegerChoices):
        MALE = 1, 'Мужской'
        FEMALE = 2, 'Женский'

    id: int = models.BigIntegerField(
        primary_key=True,
        editable=False,
        default=generate_user_id,
        validators=[MinValueValidator(USER_ID_MIN), MaxValueValidator(USER_ID_MAX)],
    )

    username: str = models.CharField(
        verbose_name='Логин',
        max_length=64,
        unique=True,
        validators=[UnicodeUsernameValidator()],
        error_messages={'unique': 'Пользователь с таким именем пользователя уже существует'},
    )

    last_name: str = models.CharField(verbose_name='Фамилия', max_length=64)
    first_name: str = models.CharField(verbose_name='Имя', max_length=64)
    middle_name: str = models.CharField(verbose_name='Отчество', max_length=64, null=True, blank=True)

    email: str = models.EmailField(verbose_name='EMail', unique=True, null=True, blank=True, default=None)

    phone: str = PhoneNumberField(verbose_name='Телефон', unique=True)
    phone_verified_at = models.DateTimeField(verbose_name='Телефон подтвержден', null=True, blank=True)

    gender = models.PositiveSmallIntegerField(verbose_name='Пол', choices=Gender, null=True, blank=True, default=None)

    avatar = SmartImageField(verbose_name='Аватар', null=True, blank=True)
    birthday = models.DateField(verbose_name='Дата рождения', null=True, blank=True)

    city = SmartForeignKey(to='geo.City', on_delete=models.SET_NULL, null=True, blank=True)

    last_activity = models.DateTimeField(verbose_name='Последняя активность', null=True, blank=True)

    history = HistoricalRecords()

    REQUIRED_FIELDS = ['last_name', 'first_name', 'phone']

    class Meta(AbstractUser.Meta):
        verbose_name = 'Пользователь'
        verbose_name_plural = 'Пользователи'
        constraints = [
            SmartUniqueConstraint(Lower('email')),
            SmartUniqueConstraint(
                Replace(Lower('email'), models.Value('.'), models.Value('')),
                condition=models.Q(email__iendswith='@gmail.com'),
            ),
            SmartUniqueConstraint(Lower('username')),
        ]

    def __str__(self):
        return f'{self.full_name} (#{self.id})'

    def get_full_name(self) -> str:
        return self.full_name

    @property
    def full_name(self) -> str:
        """ФИО"""

        return ' '.join(filter(None, [self.last_name, self.first_name, self.middle_name or None]))

    @property
    def initials(self) -> str:
        """Инициалы"""

        # if self.middle_name:
        #     return f'{self.last_name} {self.first_name[0]}. {self.middle_name[0]}.'
        # return f'{self.last_name} {self.first_name[0]}.'

        first_name: str = self.first_name.strip()
        last_initial: str = self.last_name.strip()[:1]

        return ' '.join(filter(None, (first_name, f'{last_initial}.' if last_initial else '')))

    @property
    def age(self) -> int | None:
        """Возраст"""

        return calculate_age(self.birthday)

    @property
    def avatar_url(self) -> str | None:
        """Ссылка на аватар"""

        return self.avatar.url if self.avatar else None

    def save(self, *args, **kwargs):
        self.normalize_login_fields()

        if self._state.adding:
            auto_username = not self.username
            for _ in range(10):
                self.prepare_generated_identity(auto_username=auto_username)
                try:
                    with transaction.atomic():
                        super().save(*args, **kwargs)
                    return
                except IntegrityError:
                    if not type(self).objects.filter(pk=self.id).exists():
                        raise
                    self.id = generate_user_id()
                    if auto_username:
                        self.username = ''

            raise ValidationError('Не удалось подобрать уникальный ID пользователя')

        super().save(*args, **kwargs)

    def clean(self):
        self.normalize_login_fields()
        super().clean()
        if self.username.startswith('user'):
            raise ValidationError({'username': 'Данное имя пользователя недоступно'})
        if self.email and filter_by_email(type(self).objects, self.email).exclude(pk=self.pk).exists():
            raise ValidationError({'email': 'Пользователь с таким EMail уже существует'})

    def normalize_login_fields(self) -> None:
        """Нормализует поля, используемые для логина"""

        self.email = normalize_email(self.email)

        if self.username:
            self.username = self.username.strip().lower()

    def prepare_generated_identity(self, *, auto_username: bool = False) -> None:
        """Подбирает свободный публичный id и автогенерируемый username"""

        if not self.id or self.id < USER_ID_MIN or self.id > USER_ID_MAX:
            self.id = generate_user_id()

        if type(self).objects.filter(pk=self.id).exists():
            self.id = generate_user_id()

        if auto_username:
            self.username = phone_to_username(self.phone) if self.phone else f'user{self.id}'


class Passport(OnlyTimeStampedModel):
    """Паспорт, указанный в карточке пользователя"""

    user: User = SmartForeignKey(User, on_delete=models.CASCADE, related_name='passports')
    issuing_country = SmartForeignKey('geo.Country', on_delete=models.PROTECT, verbose_name='Страна выдачи')

    last_name: str = models.CharField('Фамилия по паспорту', max_length=150)
    first_name: str = models.CharField('Имя по паспорту', max_length=150)
    middle_name: str | None = models.CharField('Отчество по паспорту', max_length=150, blank=True)

    birth_date: date | None = models.DateField('Дата рождения')

    series: str = models.CharField('Серия', max_length=32, blank=True)
    number: str = models.CharField('Номер', max_length=32)

    issued_on: date = models.DateField('Дата выдачи')
    issued_by: date | None = models.CharField('Кем выдан', max_length=255)
    department_code: str = models.CharField('Код подразделения', max_length=32, blank=True)
    expires_on: date | None = models.DateField('Действителен до', null=True, blank=True)

    class Meta:
        verbose_name = 'Паспорт'
        verbose_name_plural = 'Паспорта'
        constraints = [
            SmartUniqueConstraint(
                fields=('series', 'number'),
                name='uq_core_passport_series_number',
                violation_error_message='Паспорт с такой серией и номером уже добавлен.',
            ),
        ]

    @property
    def age(self) -> int | None:
        """Возраст по дате рождения в паспорте"""

        return calculate_age(self.birth_date)

    def clean(self):
        super().clean()
        errors = {}
        if self.issued_on and self.issued_on > timezone.localdate():
            errors['issued_on'] = 'Дата выдачи не может быть в будущем.'
        if self.birth_date and self.issued_on and self.birth_date > self.issued_on:
            errors['birth_date'] = 'Дата рождения не может быть позже даты выдачи.'
        if self.expires_on and self.issued_on and self.expires_on < self.issued_on:
            errors['expires_on'] = 'Срок действия не может заканчиваться раньше даты выдачи.'

        if self.issuing_country_id and self.issuing_country.iso_code == 'RU':
            rules = (
                ('series', r'[0-9]{4}', 'Укажите серию из четырёх цифр.'),
                ('number', r'[0-9]{6}', 'Укажите номер из шести цифр.'),
                ('department_code', r'[0-9]{3}-[0-9]{3}', 'Укажите код в формате 000-000.'),
            )
            errors.update(
                {field: message for field, pattern, message in rules if not fullmatch(pattern, getattr(self, field))}
            )

        if errors:
            raise ValidationError(errors)


class CartItem(OnlyTimeStampedModel):
    """Позиция корзины пользователя или гостевой сессии"""

    user: User = SmartForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='cart_items')
    guest_key: str | None = models.CharField(verbose_name='Гостевой ключ', max_length=32, null=True, blank=True)

    stock_item = SmartForeignKey(to='catalog.ProductStock', on_delete=models.CASCADE, related_name='cart_items')
    quantity: int = models.PositiveIntegerField(verbose_name='Количество', default=1, validators=[MinValueValidator(1)])

    class Meta:
        verbose_name = 'Позиция корзины'
        verbose_name_plural = 'Позиции корзины'
        default_related_name = 'cart_items'
        ordering = ('-updated_at', '-id')
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(user__isnull=False, guest_key__isnull=True)
                    | (models.Q(user__isnull=True, guest_key__isnull=False) & ~models.Q(guest_key=''))
                ),
                name='ck_core_cartitem_owner',
            ),
            models.CheckConstraint(condition=models.Q(quantity__gte=1), name='ck_core_cartitem_quantity_gte_1'),
            SmartUniqueConstraint(
                fields=['user', 'stock_item'],
                condition=models.Q(user__isnull=False),
            ),
            SmartUniqueConstraint(
                fields=['guest_key', 'stock_item'],
                condition=models.Q(guest_key__isnull=False),
            ),
        ]
        indexes = [
            models.Index(fields=['user']),
            models.Index(fields=['guest_key']),
            models.Index(fields=['stock_item']),
        ]

    def __str__(self):
        return f'{self.user or self.guest_key}: {self.stock_item} x {self.quantity}'

    def clean(self):
        super().clean()

        if not self.stock_item_id:
            return

        errors: dict[str, str] = {}

        stock_is_available = (
            self.stock_item.is_active and self.stock_item.product.is_active and self.stock_item.warehouse.is_active
        )
        if not stock_is_available:
            errors['stock_item'] = 'Остаток товара недоступен'

        if self.quantity > self.stock_item.available_qty:
            errors['quantity'] = 'Количество превышает доступный остаток'

        if errors:
            raise ValidationError(errors)


class SharedCart(OnlyTimeStampedModel):
    """Снимок корзины, доступный по публичному UUID"""

    token = models.UUIDField(verbose_name='Публичный токен', primary_key=True, default=uuid4, editable=False)
    user: User = SmartForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='shared_carts')
    guest_key: str | None = models.CharField(verbose_name='Гостевой ключ', max_length=32, null=True, blank=True)
    expires_at = models.DateTimeField(verbose_name='Действует до')

    class Meta:
        verbose_name = 'Общая корзина'
        verbose_name_plural = 'Общие корзины'
        ordering = ('-created_at',)
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(user__isnull=False, guest_key__isnull=True)
                    | (models.Q(user__isnull=True, guest_key__isnull=False) & ~models.Q(guest_key=''))
                ),
                name='ck_core_sharedcart_owner',
            ),
        ]
        indexes = [
            models.Index(fields=['user', 'expires_at']),
            models.Index(fields=['guest_key', 'expires_at']),
        ]

    def __str__(self):
        return str(self.token)


class SharedCartItem(OnlyTimeStampedModel):
    """Позиция снимка общей корзины"""

    shared_cart = SmartForeignKey(SharedCart, on_delete=models.CASCADE, related_name='items')
    stock_item = SmartForeignKey(to='catalog.ProductStock', on_delete=models.CASCADE, related_name='+')
    quantity: int = models.PositiveIntegerField(verbose_name='Количество', validators=[MinValueValidator(1)])

    class Meta:
        verbose_name = 'Позиция общей корзины'
        verbose_name_plural = 'Позиции общей корзины'
        ordering = ('-created_at', '-id')
        constraints = [
            SmartUniqueConstraint(fields=['shared_cart', 'stock_item'], name='uq_core_sharedcartitem_stock'),
            models.CheckConstraint(condition=models.Q(quantity__gte=1), name='ck_core_sharedcartitem_quantity_gte_1'),
        ]

    def __str__(self):
        return f'{self.shared_cart_id}: {self.stock_item} x {self.quantity}'


class FavoriteItem(OnlyTimeStampedModel):
    """Избранный товар пользователя или гостевой сессии"""

    user: User = SmartForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='favorite_items')
    guest_key: str | None = models.CharField(verbose_name='Гостевой ключ', max_length=32, null=True, blank=True)

    product = SmartForeignKey(to='catalog.Product', on_delete=models.CASCADE, related_name='favorite_items')

    class Meta:
        verbose_name = 'Избранный товар'
        verbose_name_plural = 'Избранные товары'
        default_related_name = 'favorite_items'
        ordering = ('-updated_at', '-id')
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(user__isnull=False, guest_key__isnull=True)
                    | (models.Q(user__isnull=True, guest_key__isnull=False) & ~models.Q(guest_key=''))
                ),
                name='ck_core_favoriteitem_owner',
            ),
            SmartUniqueConstraint(
                fields=['user', 'product'],
                condition=models.Q(user__isnull=False),
            ),
            SmartUniqueConstraint(
                fields=['guest_key', 'product'],
                condition=models.Q(guest_key__isnull=False),
            ),
        ]
        indexes = [
            models.Index(fields=['user']),
            models.Index(fields=['guest_key']),
            models.Index(fields=['product']),
        ]

    def __str__(self):
        return f'{self.user or self.guest_key}: {self.product}'

    def clean(self):
        super().clean()

        if self.product_id and not self.product.is_active:
            raise ValidationError({'product': 'Товар недоступен'})


class FavoriteSeller(OnlyTimeStampedModel):
    """Избранный продавец пользователя или гостевой сессии"""

    user: User = SmartForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='favorite_sellers',
    )
    guest_key: str | None = models.CharField(verbose_name='Гостевой ключ', max_length=32, null=True, blank=True)
    seller = SmartForeignKey(to='seller.Seller', on_delete=models.CASCADE, related_name='favorite_seller_items')

    class Meta:
        verbose_name = 'Избранный продавец'
        verbose_name_plural = 'Избранные продавцы'
        ordering = ('-updated_at', '-id')
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(user__isnull=False, guest_key__isnull=True)
                    | (models.Q(user__isnull=True, guest_key__isnull=False) & ~models.Q(guest_key=''))
                ),
                name='ck_core_favoriteseller_owner',
            ),
            SmartUniqueConstraint(
                fields=['user', 'seller'],
                condition=models.Q(user__isnull=False),
            ),
            SmartUniqueConstraint(
                fields=['guest_key', 'seller'],
                condition=models.Q(guest_key__isnull=False),
            ),
        ]
        indexes = [
            models.Index(fields=['user']),
            models.Index(fields=['guest_key']),
            models.Index(fields=['seller']),
        ]

    def __str__(self):
        return f'{self.user or self.guest_key}: {self.seller}'


class RecentlyViewedItem(OnlyTimeStampedModel):
    """Просмотренный товар пользователя или гостевой сессии"""

    user: User = SmartForeignKey(
        User,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='recently_viewed_items',
    )
    guest_key: str | None = models.CharField(verbose_name='Гостевой ключ', max_length=32, null=True, blank=True)
    product = SmartForeignKey(
        to='catalog.Product',
        on_delete=models.CASCADE,
        related_name='recently_viewed_items',
    )

    class Meta:
        verbose_name = 'Просмотренный товар'
        verbose_name_plural = 'Просмотренные товары'
        default_related_name = 'recently_viewed_items'
        ordering = ('-updated_at', '-id')
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(user__isnull=False, guest_key__isnull=True)
                    | (models.Q(user__isnull=True, guest_key__isnull=False) & ~models.Q(guest_key=''))
                ),
                name='ck_core_recentlyvieweditem_owner',
            ),
            SmartUniqueConstraint(
                fields=['user', 'product'],
                condition=models.Q(user__isnull=False),
            ),
            SmartUniqueConstraint(
                fields=['guest_key', 'product'],
                condition=models.Q(guest_key__isnull=False),
            ),
        ]
        indexes = [
            models.Index(fields=['user']),
            models.Index(fields=['guest_key']),
            models.Index(fields=['product']),
        ]

    def __str__(self):
        return f'{self.user or self.guest_key}: {self.product}'


class StaffNewsStatusChoices(BaseTextChoices):
    DRAFT = 'draft', 'Черновик'
    SENDING = 'sending', 'Отправляется'
    SENT = 'sent', 'Опубликована'


class StaffNews(BaseTimeStampedModel):
    """Новость для сотрудников админки (обновления, объявления).

    Доставляется двумя каналами: webpush (сотрудникам с активной подпиской)
    и плашкой в админке — до нажатия кнопки «Прочитано». Плашку видят только
    сотрудники, зарегистрированные до публикации новости.
    """

    title: str = models.CharField(verbose_name='Заголовок', max_length=128)
    body: str = models.TextField(verbose_name='Текст')
    url: str = models.URLField(
        verbose_name='Ссылка',
        max_length=255,
        blank=True,
        default='',
        help_text=(
            'Куда ведёт клик по push-уведомлению и кнопке «Открыть» на плашке. '
            'Полный URL с протоколом (https://…). Необязательно.'
        ),
    )

    send_to_all: bool = models.BooleanField(
        verbose_name='Всем сотрудникам?',
        default=True,
        help_text='Если выключено - новость увидят только выбранные получатели.',
    )
    recipients = models.ManyToManyField(
        'core.User',
        verbose_name='Получатели',
        blank=True,
        limit_choices_to={'is_active': True, 'is_staff': True},
        related_name='staff_news',
    )

    status: str = models.CharField(
        verbose_name='Статус',
        max_length=StaffNewsStatusChoices.get_max_length(),
        choices=StaffNewsStatusChoices,
        default=StaffNewsStatusChoices.DRAFT,
        db_index=True,
    )
    sent_at = models.DateTimeField(verbose_name='Опубликована', null=True, blank=True)
    created_by = SmartForeignKey(
        'core.User',
        verbose_name='Автор',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='created_staff_news',
    )

    push_sent_count: int = models.PositiveIntegerField(verbose_name='Получили push', default=0)
    push_skipped_count: int = models.PositiveIntegerField(verbose_name='Без push-подписки', default=0)

    class Meta:
        verbose_name = 'Новость для сотрудников'
        verbose_name_plural = 'Новости для сотрудников'
        ordering = ('-created_at',)

    def __str__(self):
        return self.title

    def get_recipients_queryset(self):
        """Адресаты новости: активные staff-пользователи (все или выбранные)"""

        users = User.objects.filter(is_staff=True, is_active=True)
        if not self.send_to_all:
            users = users.filter(pk__in=self.recipients.values_list('pk', flat=True))
        return users

    def is_banner_recipient(self, user) -> bool:
        """Показывать ли плашку пользователю: адресат, зарегистрированный до публикации"""

        if not user.is_staff or not user.is_active:
            return False
        if self.sent_at and user.date_joined > self.sent_at:
            return False
        return self.send_to_all or self.recipients.filter(pk=user.pk).exists()


class StaffNewsImage(SortOrderMixin, BaseTimeStampedModel):
    """Изображение новости для сотрудников"""

    news: StaffNews = SmartForeignKey(StaffNews, on_delete=models.CASCADE, related_name='images')
    image = SmartImageField(verbose_name='Изображение', upload_to='staff_news')

    class Meta:
        verbose_name = 'Изображение новости'
        verbose_name_plural = 'Изображения новостей'
        ordering = ('sort_order', 'id')

    def __str__(self):
        return str(self.image)


class StaffNewsRead(BaseTimeStampedModel):
    """Отметка «сотрудник прочитал новость» (кнопка «Прочитано» на плашке)"""

    news: StaffNews = SmartForeignKey(StaffNews, on_delete=models.CASCADE, related_name='reads')
    user: User = SmartForeignKey('core.User', on_delete=models.CASCADE, related_name='staff_news_reads')

    class Meta:
        verbose_name = 'Прочтение новости'
        verbose_name_plural = 'Прочтения новостей'
        constraints = [SmartUniqueConstraint(fields=['news', 'user'])]

    def __str__(self):
        return f'{self.news_id} - {self.user}'


class MailImportStatusChoices(BaseTextChoices):
    RECEIVED = 'received', 'Получено'
    QUEUED = 'queued', 'Поставлено в очередь'
    REJECTED = 'rejected', 'Отклонено'
    SUPERSEDED = 'superseded', 'Заменено новым файлом'
    ERROR = 'error', 'Ошибка'


class MailImportRoute(BaseTimeStampedModel):
    """Правило преобразования входящего почтового вложения в запуск ETL"""

    name: str = models.CharField(verbose_name='Название', max_length=128)
    mailbox = SmartForeignKey(
        'django_mailbox.Mailbox',
        verbose_name='Почтовый ящик',
        on_delete=models.CASCADE,
        related_name='import_routes',
    )
    processor: str = models.CharField(verbose_name='Обработчик', max_length=64)
    allowed_senders: list[str] = models.JSONField(
        verbose_name='Разрешённые отправители',
        default=list,
        blank=True,
        help_text='JSON-массив email-адресов. Пустой массив разрешает любого отправителя.',
    )
    subject_pattern: str = models.CharField(
        verbose_name='Регулярное выражение темы',
        max_length=255,
        blank=True,
        default='',
    )
    attachment_pattern: str = models.CharField(
        verbose_name='Регулярное выражение имени файла',
        max_length=255,
        default=r'(?i).*\.xlsx$',
    )
    config: dict = models.JSONField(verbose_name='Конфигурация обработчика', default=dict, blank=True)
    latest_only: bool = models.BooleanField(
        verbose_name='Обрабатывать только самый новый файл',
        default=True,
        help_text='Ещё не начавшиеся старые запуски этого маршрута будут отменены.',
    )
    retention_days: int = models.PositiveSmallIntegerField(
        verbose_name='Хранить файл, дней',
        default=14,
        validators=[MinValueValidator(1), MaxValueValidator(365)],
    )
    max_attachment_size_mb: int = models.PositiveSmallIntegerField(
        verbose_name='Максимальный размер файла, МБ',
        default=50,
        validators=[MinValueValidator(1), MaxValueValidator(1024)],
    )

    class Meta:
        verbose_name = 'Маршрут почтового импорта'
        verbose_name_plural = 'Маршруты почтового импорта'
        ordering = ('name',)
        indexes = [models.Index(fields=('mailbox', 'is_active'))]

    def __str__(self):
        return self.name

    def clean(self):
        import re

        from .mail_imports import get_mail_import_processor

        super().clean()
        for field_name in ('subject_pattern', 'attachment_pattern'):
            try:
                re.compile(getattr(self, field_name))
            except re.error as error:
                raise ValidationError({field_name: f'Некорректное регулярное выражение: {error}'}) from error

        if not isinstance(self.allowed_senders, list) or not all(
            isinstance(sender, str) for sender in self.allowed_senders
        ):
            raise ValidationError({'allowed_senders': 'Укажите JSON-массив email-адресов'})

        try:
            processor_cls = get_mail_import_processor(self.processor)
        except KeyError as error:
            raise ValidationError({'processor': 'Неизвестный обработчик'}) from error
        processor_cls.validate_config(self.config)


class MailImportRun(OnlyTimeStampedModel):
    """Результат маршрутизации одного входящего письма"""

    route: MailImportRoute = SmartForeignKey(MailImportRoute, on_delete=models.CASCADE, related_name='runs')
    message = SmartForeignKey(
        'django_mailbox.Message',
        verbose_name='Письмо',
        on_delete=models.CASCADE,
        related_name='import_runs',
    )
    attachment = SmartForeignKey(
        'django_mailbox.MessageAttachment',
        verbose_name='Вложение',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='import_runs',
    )
    etl = SmartForeignKey(
        'etl.ETL',
        verbose_name='ETL',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='mail_import_runs',
    )
    status: str = models.CharField(
        verbose_name='Статус',
        max_length=MailImportStatusChoices.get_max_length(),
        choices=MailImportStatusChoices,
        default=MailImportStatusChoices.RECEIVED,
        db_index=True,
    )
    private_storage_name: str = models.CharField(
        verbose_name='Файл в private storage', max_length=512, blank=True, default=''
    )
    checksum: str = models.CharField(verbose_name='SHA-256', max_length=64, blank=True, default='', db_index=True)
    error: str = models.TextField(verbose_name='Ошибка', blank=True, default='')

    class Meta:
        verbose_name = 'Запуск почтового импорта'
        verbose_name_plural = 'Запуски почтового импорта'
        ordering = ('-created_at',)
        constraints = [SmartUniqueConstraint(fields=('route', 'message'))]
        indexes = [models.Index(fields=('route', 'status', 'created_at'))]

    def __str__(self):
        return f'{self.route} — письмо #{self.message_id}'
