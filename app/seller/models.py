from django.db import models, transaction
from django.conf import settings
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.contrib.gis.db import models as gis_models
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.contrib.postgres.fields import ArrayField

from phonenumber_field.modelfields import PhoneNumberField

from common.fields import (
    INNField,
    KPPField,
    AddressField,
    SmartForeignKey,
    SmartImageField,
    OGRNOrOGRNIPField,
)
from common.models import BaseTimeStampedModel, OnlyTimeStampedModel
from common.choices import WeekdayChoices, BaseTextChoices
from suppliers.choices import get_supplier_choices
from common.constraints import SmartUniqueConstraint
from seller.permissions import (
    SellerRoleChoices,
    has_membership_permission,
    get_membership_permissions,
    SellerMembershipStatusChoices,
    get_invalid_seller_permissions,
)


User = get_user_model()


class SellerTypeChoices(BaseTextChoices):
    LEGAL_ENTITY = 'legal_entity', 'Юридическое лицо'
    INDIVIDUAL_ENTREPRENEUR = 'individual_entrepreneur', 'ИП'
    INDIVIDUAL = 'individual', 'Физическое лицо'


class TaxationSystemChoices(BaseTextChoices):
    OSNO = 'osno', 'ОСНО'
    USN_INCOME = 'usn_income', 'УСН Доходы'
    USN_INCOME_EXPENSES = 'usn_income_expenses', 'УСН Доходы-расходы'
    AUSN_INCOME = 'ausn_income', 'АУСН Доходы'
    AUSN_INCOME_EXPENSES = 'ausn_income_expenses', 'АУСН Доходы-расходы'
    ESHN = 'eshn', 'ЕСХН'
    PSN = 'psn', 'ПСН'
    NPD = 'npd', 'НПД'


class VATChoices(models.IntegerChoices):
    VAT_0 = 0, '0%'
    VAT_5 = 5, '5%'
    VAT_7 = 7, '7%'
    VAT_10 = 10, '10%'
    VAT_22 = 22, '22%'

    __empty__ = 'Без НДС'


class SellerTag(BaseTimeStampedModel):
    """Тег продавца для витрины и фильтрации"""

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)
    slug: str = models.SlugField(max_length=64, unique=True)

    class Meta:
        verbose_name = 'Тег продавца'
        verbose_name_plural = 'Теги продавцов'
        ordering = ('name',)

    def __str__(self):
        return self.name


class Seller(BaseTimeStampedModel):
    """Продавцы"""

    owner: User = SmartForeignKey(User, verbose_name='Владелец', on_delete=models.PROTECT)

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)
    slug: str = models.SlugField(max_length=64, unique=True)
    description: str = models.TextField(verbose_name='Описание', null=True, blank=True)
    tags = models.ManyToManyField(
        SellerTag,
        verbose_name='Теги',
        related_name='sellers',
        blank=True,
        limit_choices_to={'is_active': True},
    )

    logo = SmartImageField(verbose_name='Логотип', null=True, blank=True)
    cdek_packaging_price = models.PositiveIntegerField('СДЭК: упаковка за заказ, ₽', default=0)
    cdek_terminal_delivery_price = models.PositiveIntegerField('СДЭК: довоз до терминала за заказ, ₽', default=0)
    dellin_packaging_price = models.PositiveIntegerField('ДЛ: упаковка за заказ, ₽', default=0)
    dellin_terminal_delivery_price = models.PositiveIntegerField('ДЛ: довоз до терминала за заказ, ₽', default=0)
    phone: str = PhoneNumberField(verbose_name='Телефон')
    email: str = models.EmailField(verbose_name='Email', blank=True, default='')
    legal_address: str = AddressField(verbose_name='Юридический адрес', blank=True)

    type: str = models.CharField(
        verbose_name='Тип продавца',
        max_length=SellerTypeChoices.get_max_length(),
        choices=SellerTypeChoices,
        default=SellerTypeChoices.LEGAL_ENTITY,
    )

    inn: str = INNField(verbose_name='ИНН')
    kpp: str = KPPField(verbose_name='КПП', null=True, blank=True)
    ogrn: str | None = OGRNOrOGRNIPField(verbose_name='ОГРН / ОГРНИП', unique=True, null=True, blank=True)

    taxation_system: str = models.CharField(
        verbose_name='Система налогообложения',
        max_length=TaxationSystemChoices.get_max_length(),
        choices=TaxationSystemChoices,
        default=TaxationSystemChoices.OSNO,
        null=True,
        blank=True,
    )

    vat: int | None = models.PositiveSmallIntegerField(
        verbose_name='Ставка НДС', choices=VATChoices, default=VATChoices.VAT_22, null=True, blank=True
    )

    class Meta:
        verbose_name = 'Продавец'
        verbose_name_plural = 'Продавцы'
        constraints = [
            # ИНН может быть один, а вот КПП нескольких филиалов разные
            SmartUniqueConstraint(fields=['inn', 'kpp']),
        ]

    def clean(self):
        super().clean()

        errors: dict = {}

        if self.is_individual:
            self._clean_individual(errors)
        elif not self.legal_address:
            errors['legal_address'] = 'Для юридического лица и ИП юридический адрес обязателен'

        if self.type == SellerTypeChoices.LEGAL_ENTITY:
            self._clean_legal_entity(errors)

        if self.type == SellerTypeChoices.INDIVIDUAL_ENTREPRENEUR:
            self._clean_individual_entrepreneur(errors)

        self._clean_taxation_system(errors)
        self._clean_vat(errors)

        if errors:
            raise ValidationError(errors)

    def _clean_legal_entity(self, errors: dict):
        if self.inn and len(self.inn) != 10:
            errors['inn'] = 'Для юридического лица ИНН должен содержать 10 цифр'

        if not self.kpp:
            errors['kpp'] = 'Для юридического лица КПП обязателен'

        if not self.ogrn or len(self.ogrn) != 13:
            errors['ogrn'] = 'Для юридического лица должен быть указан ОГРН из 13 цифр'

    def _clean_individual_entrepreneur(self, errors: dict):
        if self.inn and len(self.inn) != 12:
            errors['inn'] = 'Для ИП ИНН должен содержать 12 цифр'

        # У ИП нет КПП: КПП присваивается организациям, а ИП идентифицируется через ИНН и ОГРНИП.
        # Поэтому поле лучше хранить пустым.
        if self.kpp:
            errors['kpp'] = 'У ИП не должно быть КПП'

        if not self.ogrn or len(self.ogrn) != 15:
            errors['ogrn'] = 'Для ИП должен быть указан ОГРНИП из 15 цифр'

    def _clean_individual(self, errors: dict):
        if not self.inn or len(self.inn) != 12:
            errors['inn'] = 'Для физического лица ИНН должен содержать 12 цифр'
        if self.kpp:
            errors['kpp'] = 'У физического лица не должно быть КПП'
        if self.ogrn:
            errors['ogrn'] = 'У физического лица не должно быть ОГРН / ОГРНИП'
        self.kpp = None
        self.ogrn = None
        self.taxation_system = None
        self.vat = None

    def _clean_taxation_system(self, errors: dict):
        if self.is_individual:
            return
        legal_entity_allowed: set[str] = {
            TaxationSystemChoices.OSNO,
            TaxationSystemChoices.USN_INCOME,
            TaxationSystemChoices.USN_INCOME_EXPENSES,
            TaxationSystemChoices.AUSN_INCOME,
            TaxationSystemChoices.AUSN_INCOME_EXPENSES,
            TaxationSystemChoices.ESHN,
        }

        individual_entrepreneur_allowed: set[str] = {
            TaxationSystemChoices.OSNO,
            TaxationSystemChoices.USN_INCOME,
            TaxationSystemChoices.USN_INCOME_EXPENSES,
            TaxationSystemChoices.AUSN_INCOME,
            TaxationSystemChoices.AUSN_INCOME_EXPENSES,
            TaxationSystemChoices.ESHN,
            TaxationSystemChoices.PSN,
            # Для магазина автозапчастей НПД обычно не подходит, потому что НПД нельзя применять при перепродаже.
            # Оставь, только если продавец может продавать собственные товары/услуги.
            # TaxationSystem.NPD,
        }

        if self.type == SellerTypeChoices.LEGAL_ENTITY:
            allowed = legal_entity_allowed
        else:
            allowed = individual_entrepreneur_allowed

        if self.taxation_system not in allowed:
            errors['taxation_system'] = 'Эта система налогообложения недоступна для выбранного типа продавца'

    def _clean_vat(self, errors: dict):
        if self.is_individual:
            return
        if self.taxation_system == TaxationSystemChoices.OSNO:
            allowed_rates: set[VATChoices] = {
                VATChoices.VAT_0,
                VATChoices.VAT_10,
                VATChoices.VAT_22,
            }

        elif self.taxation_system in {
            TaxationSystemChoices.USN_INCOME,
            TaxationSystemChoices.USN_INCOME_EXPENSES,
        }:
            allowed_rates: set[VATChoices | None] = {
                None,  # Без НДС
                VATChoices.VAT_0,
                VATChoices.VAT_5,
                VATChoices.VAT_7,
                VATChoices.VAT_10,
                VATChoices.VAT_22,
            }

        elif self.taxation_system in {
            TaxationSystemChoices.AUSN_INCOME,
            TaxationSystemChoices.AUSN_INCOME_EXPENSES,
            TaxationSystemChoices.PSN,
            TaxationSystemChoices.NPD,
        }:
            allowed_rates: set[VATChoices | None] = {
                None,  # Без НДС
            }

        elif self.taxation_system == TaxationSystemChoices.ESHN:
            allowed_rates: set[VATChoices | None] = {
                None,  # Без НДС
                VATChoices.VAT_0,
                VATChoices.VAT_10,
                VATChoices.VAT_22,
            }

        else:
            allowed_rates = set()

        if self.vat not in allowed_rates:
            errors['vat'] = 'Эта ставка НДС недоступна для выбранной системы налогообложения'

    @property
    def vat_display(self) -> str:
        return 'Без НДС' if self.vat is None else self.get_vat_display()

    @property
    def is_legal_entity(self) -> bool:
        return self.type == SellerTypeChoices.LEGAL_ENTITY

    @property
    def is_individual(self) -> bool:
        return self.type == SellerTypeChoices.INDIVIDUAL

    @property
    def yookassa_available(self) -> bool:
        return not self.is_individual

    @property
    def is_individual_entrepreneur(self) -> bool:
        return self.type == SellerTypeChoices.INDIVIDUAL_ENTREPRENEUR

    @property
    def is_vat_payer(self) -> bool:
        return self.vat is not None

    def __str__(self):
        return self.name


class SellerFollow(BaseTimeStampedModel):
    """Подписка пользователя на продавца"""

    user: User = SmartForeignKey(User, on_delete=models.PROTECT, related_name='seller_follows')
    seller: Seller = SmartForeignKey(Seller, on_delete=models.PROTECT, related_name='followers')

    class Meta:
        verbose_name = 'Подписка на продавца'
        verbose_name_plural = 'Подписки на продавцов'
        constraints = [SmartUniqueConstraint(fields=['user', 'seller'])]

    def __str__(self):
        return f'{self.user} -> {self.seller}'


class SellerImage(BaseTimeStampedModel):
    seller = SmartForeignKey(Seller, on_delete=models.CASCADE, related_name='images')
    image = SmartImageField('Изображение')
    sort_order = models.PositiveSmallIntegerField('Порядок', default=0)

    class Meta:
        ordering = ('sort_order', 'id')
        verbose_name = 'Фото шапки продавца'
        verbose_name_plural = 'Фото шапки продавца'

    def _validate_image_limit(self):
        if self.seller_id and SellerImage.objects.filter(seller_id=self.seller_id).exclude(pk=self.pk).count() >= 5:
            raise ValidationError('Можно добавить не больше 5 изображений продавца')

    def save(self, *args, **kwargs):
        with transaction.atomic():
            Seller.objects.select_for_update().get(pk=self.seller_id)
            self._validate_image_limit()
            return super().save(*args, **kwargs)


class ReviewSourceChoices(BaseTextChoices):
    DROM = 'drom', 'Дром'
    YANDEX_MAPS = 'yandex_maps', 'ЯКарты'
    TWO_GIS = '2gis', '2ГИС'


def get_review_order_filters():
    from order.models import OrderStatusChoices

    return {'is_active': True, 'status__in': (OrderStatusChoices.COMPLETED, OrderStatusChoices.CANCELED)}


class SellerReview(BaseTimeStampedModel):
    """Отзыв покупателя о продавце по завершённому или отменённому заказу"""

    created_at = models.DateTimeField('Создан', default=timezone.now)
    updated_at = models.DateTimeField('Обновлён', default=timezone.now)
    source = models.CharField(
        'Источник',
        max_length=ReviewSourceChoices.get_max_length(),
        choices=ReviewSourceChoices,
        blank=True,
        default='',
        help_text='Пустое значение — отзыв оставлен на сайте',
    )
    is_active = models.BooleanField('Одобрен', default=True)

    order = SmartForeignKey(
        'order.Order',
        verbose_name='Заказ',
        on_delete=models.PROTECT,
        related_name='seller_reviews',
        limit_choices_to=get_review_order_filters,
    )
    rating: int = models.PositiveSmallIntegerField(
        verbose_name='Оценка',
        validators=[MinValueValidator(1), MaxValueValidator(5)],
    )
    text: str = models.TextField(verbose_name='Текст', max_length=2048, blank=True)

    class Meta:
        verbose_name = 'Отзыв о продавце'
        verbose_name_plural = 'Отзывы о продавцах'
        ordering = ('-created_at',)
        constraints = [
            SmartUniqueConstraint(fields=['order']),
            models.CheckConstraint(
                condition=models.Q(rating__range=(1, 5)),
                name='seller_review_rating_range',
            ),
            models.CheckConstraint(
                condition=models.Q(updated_at__gte=models.F('created_at')),
                name='seller_review_updated_after_created',
            ),
        ]

    def __str__(self):
        return f'{self.order}: {self.rating}/5'

    def clean(self):
        super().clean()

        if self.created_at and self.updated_at and self.updated_at < self.created_at:
            self.updated_at = self.created_at

        if self.order_id:
            filters = get_review_order_filters()
            if not self.order.is_active or self.order.status not in filters['status__in']:
                raise ValidationError({'order': 'Выберите активный завершённый или отменённый заказ'})

    def save(self, *args, **kwargs):
        if self.created_at and self.updated_at and self.updated_at < self.created_at:
            self.updated_at = self.created_at
            if kwargs.get('update_fields'):
                kwargs['update_fields'] = {*kwargs['update_fields'], 'updated_at'}
        super().save(*args, **kwargs)


class SellerReviewImage(BaseTimeStampedModel):
    review = SmartForeignKey(SellerReview, on_delete=models.CASCADE, related_name='images')
    image = SmartImageField('Фотография')
    sort_order = models.PositiveSmallIntegerField('Порядок', default=0)

    class Meta:
        ordering = ('sort_order', 'id')
        verbose_name = 'Фото отзыва'
        verbose_name_plural = 'Фото отзыва'

    def _validate_image_limit(self):
        if (
            self.review_id
            and SellerReviewImage.objects.filter(review_id=self.review_id).exclude(pk=self.pk).count() >= 5
        ):
            raise ValidationError('Можно добавить не больше 5 фотографий к отзыву')

    def save(self, *args, **kwargs):
        with transaction.atomic():
            SellerReview.objects.select_for_update().get(pk=self.review_id)
            self._validate_image_limit()
            return super().save(*args, **kwargs)


class SellerMembership(BaseTimeStampedModel):
    """Доступ пользователя к конкретному продавцу"""

    seller: Seller = SmartForeignKey(Seller, on_delete=models.PROTECT, related_name='memberships')
    user: User = SmartForeignKey(User, on_delete=models.PROTECT, related_name='seller_memberships')

    role: str = models.CharField(
        verbose_name='Роль',
        max_length=SellerRoleChoices.get_max_length(),
        choices=SellerRoleChoices,
        default=SellerRoleChoices.VIEWER,
    )
    status: str = models.CharField(
        verbose_name='Статус',
        max_length=SellerMembershipStatusChoices.get_max_length(),
        choices=SellerMembershipStatusChoices,
        default=SellerMembershipStatusChoices.ACTIVE,
    )

    # Override поверх роли: добавляем точечные права и/или исключаем права роли.
    extra_permissions: list[str] = ArrayField(
        models.CharField(max_length=64),
        verbose_name='Дополнительные права',
        default=list,
        blank=True,
    )
    denied_permissions: list[str] = ArrayField(
        models.CharField(max_length=64),
        verbose_name='Запрещённые права',
        default=list,
        blank=True,
    )

    invited_by: User = SmartForeignKey(
        User,
        verbose_name='Пригласил',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )
    accepted_at = models.DateTimeField(verbose_name='Принято', null=True, blank=True)
    last_used_at = models.DateTimeField(verbose_name='Последнее использование', null=True, blank=True)

    class Meta:
        verbose_name = 'Сотрудник продавца'
        verbose_name_plural = 'Сотрудники продавцов'
        constraints = [SmartUniqueConstraint(fields=['seller', 'user'])]
        indexes = [
            models.Index(fields=['user', 'status']),
            models.Index(fields=['seller', 'status']),
        ]

    def __str__(self):
        return f'{self.user} -> {self.seller} ({self.get_role_display()})'

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}

        invalid_extra = get_invalid_seller_permissions(self.extra_permissions or [])
        invalid_denied = get_invalid_seller_permissions(self.denied_permissions or [])
        duplicated_permissions = set(self.extra_permissions or []) & set(self.denied_permissions or [])

        if invalid_extra:
            errors['extra_permissions'] = f'Неизвестные права: {", ".join(sorted(invalid_extra))}'
        if invalid_denied:
            errors['denied_permissions'] = f'Неизвестные права: {", ".join(sorted(invalid_denied))}'
        if duplicated_permissions:
            errors['extra_permissions'] = 'Одно право нельзя одновременно добавить и запретить'

        if self.role == SellerRoleChoices.OWNER and self.denied_permissions:
            errors['denied_permissions'] = 'Нельзя урезать права владельца'

        if errors:
            raise ValidationError(errors)

    @property
    def permissions(self) -> set[str]:
        return get_membership_permissions(self)

    def has_permission(self, permission: str) -> bool:
        return has_membership_permission(self, permission)


class SellerInvite(BaseTimeStampedModel):
    """Приглашение сотрудника продавца"""

    seller: Seller = SmartForeignKey(Seller, on_delete=models.PROTECT, related_name='invites')
    email: str = models.EmailField(verbose_name='EMail')
    role: str = models.CharField(
        verbose_name='Роль',
        max_length=SellerRoleChoices.get_max_length(),
        choices=SellerRoleChoices,
        default=SellerRoleChoices.VIEWER,
    )

    token_hash: str = models.CharField(verbose_name='Хеш токена', max_length=128, unique=True)
    invited_by: User = SmartForeignKey(User, verbose_name='Пригласил', on_delete=models.PROTECT, related_name='+')

    expires_at = models.DateTimeField(verbose_name='Истекает')
    accepted_at = models.DateTimeField(verbose_name='Принято', null=True, blank=True)
    accepted_by: User = SmartForeignKey(
        User,
        verbose_name='Принял',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )

    class Meta:
        verbose_name = 'Приглашение сотрудника продавца'
        verbose_name_plural = 'Приглашения сотрудников продавцов'
        indexes = [
            models.Index(fields=['seller', 'email']),
            models.Index(fields=['expires_at']),
        ]

    def __str__(self):
        return f'{self.email} -> {self.seller} ({self.get_role_display()})'

    def clean(self):
        super().clean()

        if self.role == SellerRoleChoices.OWNER:
            raise ValidationError({'role': 'Передачу владения лучше делать отдельным сценарием'})

    def save(self, *args, **kwargs):
        if self.email:
            self.email = self.email.strip().lower()

        super().save(*args, **kwargs)


class SellerBranch(BaseTimeStampedModel):
    """Филиал продавца"""

    city = SmartForeignKey(to='geo.City', on_delete=models.PROTECT)
    seller: Seller = SmartForeignKey(Seller, on_delete=models.PROTECT)

    class Meta:
        verbose_name = 'Филиал продавца'
        verbose_name_plural = 'Филиалы продавцов'
        default_related_name = 'branches'
        constraints = [
            SmartUniqueConstraint(fields=['city', 'seller']),
        ]

    def __str__(self):
        return f'{self.seller.name} {self.city.name_loct}'


class WarehouseTypeChoices(BaseTextChoices):
    OWN = 'own', 'Собственный'
    VIRTUAL = 'virtual', 'Виртуальный'


class Warehouse(BaseTimeStampedModel):
    """Склад

    Может быть собственным (привязан к продавцу через seller_branch)
    или виртуальным (привязан к поставщику через supplier_code,
    seller_branch при этом не обязателен)
    """

    preparation_minutes = models.PositiveIntegerField('Комплектация, рабочих минут', null=True, blank=True)
    calendar_exceptions = models.JSONField(
        'Исключения графика',
        default=dict,
        blank=True,
        help_text='Дата ISO → null (выходной) или ["09:00", "18:00"]',
    )
    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    organization_name: str = models.CharField(
        verbose_name='Название организации', max_length=255, default='', blank=True
    )
    organization_inn: str = INNField(verbose_name='ИНН организации / владельца', default='', blank=True)

    warehouse_type: str = models.CharField(
        verbose_name='Тип',
        max_length=WarehouseTypeChoices.get_max_length(),
        choices=WarehouseTypeChoices,
        default=WarehouseTypeChoices.OWN,
    )
    seller_branch: SellerBranch | None = SmartForeignKey(
        SellerBranch,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        help_text='Обязателен для собственных складов, для виртуальных — опционален',
    )
    city = SmartForeignKey(
        'geo.City',
        verbose_name='Город склада',
        on_delete=models.PROTECT,
        related_name='located_warehouses',
    )
    supplier_code: str | None = models.CharField(
        verbose_name='Поставщик',
        max_length=32,
        choices=get_supplier_choices,
        null=True,
        blank=True,
        help_text='Указывается только для виртуальных складов поставщика',
    )

    address: str = AddressField(verbose_name='Адрес', max_length=255, geo_field='location')

    location = gis_models.PointField(verbose_name='Координаты', srid=settings.SRID)

    class Meta:
        verbose_name = 'Склад'
        verbose_name_plural = 'Склады'
        default_related_name = 'warehouses'

    def __str__(self):
        if self.supplier_code:
            return f'{self.get_supplier_code_display()} - {self.name}'
        if self.seller_branch_id:
            return f'{self.seller_branch} - {self.name}'
        return self.name

    def clean(self):
        """Проверяет реквизиты, календарь и связь склада с продавцом или поставщиком"""
        super().clean()

        errors: dict[str, str] = {}
        is_individual = self.seller_branch_id and self.seller_branch.seller.is_individual
        if not is_individual:
            if not self.organization_name:
                errors['organization_name'] = 'Укажите название организации'
            if not self.organization_inn:
                errors['organization_inn'] = 'Укажите ИНН организации'
        from datetime import date, time

        try:
            for day, window in self.calendar_exceptions.items():
                date.fromisoformat(day)
                if window is not None:
                    opens, closes = (time.fromisoformat(value) for value in window)
                    if opens >= closes:
                        raise ValueError
        except AttributeError, TypeError, ValueError:
            errors['calendar_exceptions'] = 'Укажите даты ISO и null либо [время открытия, время закрытия]'

        if self.warehouse_type == WarehouseTypeChoices.VIRTUAL and not self.supplier_code:
            errors['supplier_code'] = 'Для виртуального склада необходимо указать поставщика'

        if self.warehouse_type == WarehouseTypeChoices.OWN:
            if self.supplier_code:
                errors['supplier_code'] = 'Для собственного склада поставщик не указывается'
            if not self.seller_branch_id:
                errors['seller_branch'] = 'Для собственного склада необходимо указать филиал продавца'

        if errors:
            raise ValidationError(errors)


class Store(BaseTimeStampedModel):
    """Магазин продавца"""

    pickup_price = models.PositiveIntegerField('Получение заказа в магазине, ₽', default=0)

    seller_branch: SellerBranch = SmartForeignKey(SellerBranch, on_delete=models.PROTECT, null=True, blank=True)
    warehouse: Warehouse = SmartForeignKey(
        Warehouse,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        help_text='Указывается если склад является и пунктом выдачи',
    )

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    address: str = AddressField(verbose_name='Адрес', max_length=255, geo_field='location')

    location = gis_models.PointField(verbose_name='Координаты', srid=settings.SRID)

    class Meta:
        verbose_name = 'Магазин'
        verbose_name_plural = 'Магазины'
        default_related_name = 'stores'
        constraints = [
            SmartUniqueConstraint(fields=['seller_branch', 'address']),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()

        if not self.seller_branch.id:
            raise ValidationError({'seller_branch': 'Для магазина необходимо указать филиал продавца'})
        # Проверка seller склада только для собственных складов
        if (
            self.warehouse_id
            and self.warehouse.warehouse_type == WarehouseTypeChoices.OWN
            and self.warehouse.seller_branch_id
            and self.warehouse.seller_branch.seller_id != self.seller_branch.seller_id
        ):
            raise ValidationError({'warehouse': 'Склад должен принадлежать выбранному продавцу'})


class StoreWorkingHours(OnlyTimeStampedModel):
    """График работы магазина"""

    store: Store = SmartForeignKey(Store, on_delete=models.PROTECT)

    weekday: int = models.PositiveSmallIntegerField(verbose_name='День недели', choices=WeekdayChoices)

    opens_at = models.TimeField(verbose_name='Открытие', null=True, blank=True)
    closes_at = models.TimeField(verbose_name='Закрытие', null=True, blank=True)

    is_closed: bool = models.BooleanField(verbose_name='Выходной', default=False)

    class Meta:
        verbose_name = 'График работы магазина'
        verbose_name_plural = 'Графики работы магазинов'
        default_related_name = 'working_hours'
        constraints = [
            SmartUniqueConstraint(fields=['store', 'weekday']),
        ]

    def __str__(self):
        return f'{self.store}: {self.get_weekday_display()}'

    def clean(self):
        super().clean()

        if not self.store.id or not self.weekday:
            return

        if StoreWorkingHours.objects.filter(store_id=self.store.id, weekday=self.weekday).exclude(pk=self.pk).exists():
            raise ValidationError({'weekday': 'Для магазина этот день недели уже указан'})


class WarehouseStoreRoute(BaseTimeStampedModel):
    """Маршрут склад → магазин"""

    warehouse: Warehouse = SmartForeignKey(Warehouse, on_delete=models.PROTECT)
    store: Store = SmartForeignKey(Store, on_delete=models.PROTECT)

    transit_minutes: int = models.PositiveIntegerField(verbose_name='Время доставки (мин)')

    class Meta:
        verbose_name = 'Маршрут склад → магазин'
        verbose_name_plural = 'Маршруты склад → магазины'
        default_related_name = 'pickup_routes'
        constraints = [
            SmartUniqueConstraint(fields=['warehouse', 'store']),
        ]

    def __str__(self):
        return f'{self.warehouse} -> {self.store}'

    def clean(self):
        super().clean()

        if not self.warehouse_id or not self.store_id:
            return
        # Проверка seller только для собственных складов
        if (
            self.warehouse.warehouse_type == WarehouseTypeChoices.OWN
            and self.warehouse.seller_branch_id
            and self.store.seller_branch_id
            and self.warehouse.seller_branch.seller_id != self.store.seller_branch.seller_id
        ):
            raise ValidationError({'store': 'Магазин должен принадлежать тому же продавцу, что и склад'})


class WarehouseWorkingHours(OnlyTimeStampedModel):
    """График работы склада"""

    warehouse: Warehouse = SmartForeignKey(Warehouse, on_delete=models.PROTECT)

    weekday: int = models.PositiveSmallIntegerField(verbose_name='День недели', choices=WeekdayChoices)

    opens_at = models.TimeField(verbose_name='Открытие', null=True, blank=True)
    closes_at = models.TimeField(verbose_name='Закрытие', null=True, blank=True)

    is_closed: bool = models.BooleanField(verbose_name='Выходной', default=False)

    class Meta:
        verbose_name = 'График работы склада'
        verbose_name_plural = 'Графики работы складов'
        default_related_name = 'working_hours'
        constraints = [
            SmartUniqueConstraint(fields=['warehouse', 'weekday']),
        ]

    def __str__(self):
        return f'{self.warehouse}: {self.get_weekday_display()}'

    def clean(self):
        super().clean()

        if not self.warehouse.id or not self.weekday:
            return

        if (
            WarehouseWorkingHours.objects.filter(warehouse_id=self.warehouse.id, weekday=self.weekday)
            .exclude(pk=self.pk)
            .exists()
        ):
            raise ValidationError({'weekday': 'Для склада этот день недели уже указан'})


class WarehouseDeliverySchedule(BaseTimeStampedModel):
    """График доставки: склад → сетевой ПВЗ

    Определяет окна доставки и дедлайны заказов для каждой связки
    склад-ПВЗ по дням недели. Один день может иметь несколько окон.
    """

    warehouse: Warehouse = SmartForeignKey(Warehouse, on_delete=models.PROTECT)
    pickup_point = SmartForeignKey(to='pickup.PickupPoint', on_delete=models.PROTECT)

    weekday: int = models.PositiveSmallIntegerField(verbose_name='День недели', choices=WeekdayChoices)

    delivery_window_start = models.TimeField(verbose_name='Начало окна доставки')
    delivery_window_end = models.TimeField(verbose_name='Конец окна доставки')

    order_cutoff_time = models.TimeField(
        verbose_name='Дедлайн заказа',
        help_text='Крайнее время размещения заказа для попадания в это окно',
    )
    order_cutoff_day_offset: int = models.SmallIntegerField(
        verbose_name='Смещение дня дедлайна',
        default=0,
        help_text='0 — дедлайн сегодня, -1 — вчера, -2 — позавчера и т.д.',
    )

    supports_urgent: bool = models.BooleanField(verbose_name='Срочная доставка', default=False)
    urgent_cutoff_time = models.TimeField(
        verbose_name='Дедлайн срочной доставки',
        null=True,
        blank=True,
        help_text='Крайнее время для срочной доставки в этот день',
    )
    urgent_delivery_minutes: int | None = models.PositiveIntegerField(
        verbose_name='Срок срочной доставки (мин)',
        null=True,
        blank=True,
        help_text='Максимальное время доставки при срочном заказе',
    )

    class Meta:
        verbose_name = 'График доставки'
        verbose_name_plural = 'Графики доставки'
        default_related_name = 'delivery_schedules'
        constraints = [
            SmartUniqueConstraint(fields=['warehouse', 'pickup_point', 'weekday', 'delivery_window_start']),
        ]
        ordering = ('warehouse', 'pickup_point', 'weekday', 'delivery_window_start')

    def __str__(self):
        return (
            f'{self.warehouse} → {self.pickup_point}: '
            f'{self.get_weekday_display()} {self.delivery_window_start}-{self.delivery_window_end}'
        )

    def clean(self):
        super().clean()

        errors: dict[str, str] = {}

        if (
            self.delivery_window_start
            and self.delivery_window_end
            and self.delivery_window_start >= self.delivery_window_end
        ):
            errors['delivery_window_end'] = 'Конец окна доставки должен быть позже начала'

        if self.supports_urgent:
            if not self.urgent_cutoff_time:
                errors['urgent_cutoff_time'] = 'Для срочной доставки укажите дедлайн'
            if not self.urgent_delivery_minutes:
                errors['urgent_delivery_minutes'] = 'Для срочной доставки укажите срок'
        else:
            # Если срочная доставка выключена — сбрасываем связанные поля
            if self.urgent_cutoff_time:
                self.urgent_cutoff_time = None
            if self.urgent_delivery_minutes:
                self.urgent_delivery_minutes = None

        if errors:
            raise ValidationError(errors)
