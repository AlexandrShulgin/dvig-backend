from re import compile as re_compile
from datetime import date

from django.db import models
from django.core.exceptions import ValidationError
from django.db.models.functions import Upper
from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.search import SearchVector, SearchVectorField
from django.contrib.postgres.indexes import OpClass, GinIndex

from common.fields import SmartFileField, SmartForeignKey, SmartImageField
from common.models import MapManager, SlugModelMixin, SortOrderMixin, BaseTimeStampedModel
from common.choices import BaseTextChoices
from suppliers.choices import get_supplier_choices
from common.constraints import SmartUniqueConstraint

from .oem import OemCodesText, parse_oem_codes, normalize_oem_codes, OemElementIContains
from .querysets import ProductStockQuerySet
from .validators import validate_category_svg

from treebeard.mp_tree import MP_Node


SKU_SPECIAL_CHARS_RE = re_compile(r'[\s\-./]+')


def normalize_product_sku(value: str | None) -> str:
    return SKU_SPECIAL_CHARS_RE.sub('', str(value or '')).upper()


class Brand(BaseTimeStampedModel, SlugModelMixin):
    """Бренд"""  # manufacturer?

    name: str = models.CharField(verbose_name='Название', max_length=32, unique=True)
    slug: str = models.SlugField(max_length=32, unique=True)
    is_oem: bool = models.BooleanField(verbose_name='OEM производитель', default=False)

    description: str = models.TextField(verbose_name='Описание', null=True, blank=True)

    image = SmartImageField(verbose_name='Изображение', null=True, blank=True)

    class Meta:
        verbose_name = 'Бренд'
        verbose_name_plural = 'Бренды'
        indexes = [GinIndex(OpClass(Upper('name'), name='gin_trgm_ops'), name='brand_name_upper_trgm_idx')]

    def __str__(self):
        return self.name


class Category(MP_Node, BaseTimeStampedModel, SlugModelMixin):
    """Категория"""

    # Название уникально среди соседей по дереву (проверка в clean),
    # глобальная уникальность мешает одинаковым подкатегориям в разных ветках
    name: str = models.CharField(verbose_name='Название', max_length=128)
    slug: str = models.SlugField(max_length=64)

    code: str | None = models.CharField(verbose_name='Код каталога', max_length=16, unique=True, null=True, blank=True)
    node_type: str = models.CharField(
        verbose_name='Вид узла',
        max_length=8,
        choices=(('section', 'Раздел'), ('product', 'Товарная категория')),
        blank=True,
        default='',
    )
    sort_order: int | None = models.PositiveIntegerField(verbose_name='Порядок в каталоге', null=True, blank=True)

    description: str = models.TextField(verbose_name='Описание', null=True, blank=True)

    image = SmartImageField(verbose_name='Изображение', null=True, blank=True)
    icon = SmartFileField(verbose_name='SVG-иконка', blank=True, validators=[validate_category_svg])

    # Порядок соседей хранится в path и задаётся перемещением в админке
    node_order_by = []

    class Meta:
        verbose_name = 'Категория'
        verbose_name_plural = 'Категории'
        default_related_name = 'categories'
        indexes = [GinIndex(OpClass(Upper('name'), name='gin_trgm_ops'), name='category_name_upper_trgm_idx')]

    def clean(self):
        if self.pk:
            siblings_with_same_name = self.get_siblings().exclude(pk=self.pk).filter(name=self.name)
            if siblings_with_same_name.exists():
                raise ValidationError({'name': 'Категория с таким названием уже есть на этом уровне дерева'})

        super().clean()

    def __str__(self):
        return self.name

    def get_all_ancestors(self) -> list[Category]:
        return [*list(self.get_ancestors()), self]

    def get_all_ancestors_name(self) -> list[str]:
        return [ancestor.name for ancestor in self.get_all_ancestors()]

    def get_full_name(self, divider: str = ' / ') -> str:
        return divider.join(self.get_all_ancestors_name())

    @property
    def icon_url(self) -> str | None:
        return self.icon.url if self.icon else None

    @property
    def image_url(self) -> str | None:
        return self.image.url if self.image else None


class GrammaticalFormChoices(BaseTextChoices):
    MASCULINE = 'masculine', 'Мужской род'
    FEMININE = 'feminine', 'Женский род'
    NEUTER = 'neuter', 'Средний род'
    PLURAL = 'plural', 'Множественное число'


class PartType(BaseTimeStampedModel, SlugModelMixin):
    """Тип запчасти"""

    category: Category = SmartForeignKey(Category, on_delete=models.PROTECT)

    name: str = models.CharField(verbose_name='Название', max_length=128)
    slug: str = models.SlugField(max_length=64)

    aliases: list[str] = ArrayField(
        models.CharField(max_length=128),
        verbose_name='Синонимы и входящие названия',
        default=list,
        blank=True,
    )
    assignment_rule: str = models.TextField(verbose_name='Правило назначения', blank=True, default='')

    grammatical_form: str = models.CharField(
        verbose_name='Грамматическая форма',
        max_length=GrammaticalFormChoices.get_max_length(),
        choices=GrammaticalFormChoices,
        blank=True,
        default='',
        help_text='Используется для согласования места установки в названии товара',
    )

    description: str = models.TextField(verbose_name='Описание', null=True, blank=True)

    image = SmartImageField(verbose_name='Изображение', null=True, blank=True)

    class Meta:
        verbose_name = 'Тип запчасти'
        verbose_name_plural = 'Типы запчастей'
        default_related_name = 'part_types'
        constraints = [SmartUniqueConstraint(fields=['category', 'name'])]
        indexes = [GinIndex(OpClass(Upper('name'), name='gin_trgm_ops'), name='parttype_name_upper_trgm_idx')]

    def __str__(self):
        return self.name


class ProductClassificationSourceChoices(BaseTextChoices):
    SERVICE = 'service', 'Служебное'
    AI = 'ai', 'AI'
    REVIEW = 'review', 'AI (подтверждено вручную)'
    MANUAL = 'manual', 'Вручную'


class Product(BaseTimeStampedModel, SlugModelMixin):
    """Товар"""

    seller = SmartForeignKey(to='seller.Seller', on_delete=models.PROTECT)

    brand: Brand = SmartForeignKey(Brand, on_delete=models.PROTECT, null=True, blank=True)
    category: Category = SmartForeignKey(Category, on_delete=models.PROTECT)
    part_type: PartType = SmartForeignKey(PartType, on_delete=models.PROTECT)

    sku: str = models.CharField(verbose_name='SKU', max_length=64, db_index=True, editable=False)  # Это же артикул
    sku_normalized: str = models.CharField(
        verbose_name='Нормализованный SKU', max_length=64, db_index=True, editable=False, blank=True, default=''
    )

    oem: str = models.CharField(verbose_name='OEM', max_length=32, db_index=True, editable=False, blank=True)
    oem_codes: list[str] = ArrayField(
        models.TextField(), verbose_name='Коды OEM', default=list, db_default=[], editable=False, blank=True
    )

    name: str = models.CharField(verbose_name='Название', max_length=255)
    slug: str = models.SlugField(max_length=255)

    description: str | None = models.TextField(verbose_name='Описание', null=True, blank=True)

    is_original: bool = models.BooleanField(verbose_name='Оригинал?', null=True, blank=True)
    is_discounted: bool = models.BooleanField(verbose_name='Уценка?', null=True, blank=True)
    is_used: bool = models.BooleanField(verbose_name='Б/У?', default=False, help_text='По умолчанию товар новый')
    min_price: int | None = models.PositiveIntegerField(null=True, editable=False)
    in_stock: bool = models.BooleanField(default=False, editable=False)
    classification_locked: bool = models.BooleanField(
        verbose_name='Классификация закреплена',
        default=False,
        help_text='Публикации поставщиков не меняют категорию и тип запчасти',
    )
    classification_source = models.CharField(
        verbose_name='Источник классификации',
        max_length=7,
        choices=ProductClassificationSourceChoices,
        default=ProductClassificationSourceChoices.SERVICE,
        db_index=True,
        editable=False,
    )

    # Материализованный tsvector с русской морфологией: пересчитывается БД автоматически
    search_vector = models.GeneratedField(
        verbose_name='Вектор поиска',
        expression=SearchVector('name', 'description', config='russian'),
        output_field=SearchVectorField(),
        db_persist=True,
    )

    class Meta:
        verbose_name = 'Товар'
        verbose_name_plural = 'Товары'
        default_related_name = 'products'
        constraints = [
            SmartUniqueConstraint(
                fields=['seller', 'brand', 'sku_normalized'],
                condition=models.Q(brand__isnull=False),
            )
        ]
        indexes = [
            models.Index(
                fields=['category', 'brand', 'part_type'],
                include=['id', 'min_price', 'in_stock'],
                condition=models.Q(is_active=True),
                name='product_active_facets_idx',
            ),
            GinIndex(fields=['search_vector'], name='catalog_product_search_gin'),
            GinIndex(fields=['oem_codes'], name='product_oem_codes_gin_idx'),
            GinIndex(
                OpClass(Upper(OemCodesText('oem_codes')), name='gin_trgm_ops'),
                name='product_oem_codes_trgm_idx',
            ),
            # Триграммный индекс для fallback-поиска по похожести названия (pg_trgm)
            GinIndex(fields=['name'], name='catalog_product_name_trgm_idx', opclasses=['gin_trgm_ops']),
            GinIndex(
                OpClass(Upper('name'), name='gin_trgm_ops'),
                name='product_name_upper_trgm_idx',
                condition=models.Q(is_active=True),
            ),
            GinIndex(
                OpClass(Upper('oem'), name='gin_trgm_ops'),
                name='product_oem_upper_trgm_idx',
                condition=models.Q(is_active=True),
            ),
            models.Index(
                fields=['min_price', 'id'],
                condition=models.Q(is_active=True, min_price__isnull=False),
                name='product_active_price_idx',
            ),
            models.Index(
                Upper('oem'),
                condition=models.Q(is_active=True),
                name='product_active_oem_upper_idx',
            ),
            # Для более быстрого поиска брендов в API
            # models.Index(
            #     fields=['brand', 'category'], condition=models.Q(is_active=True), name='product_active_brand_cat_idx',
            # ),
        ]

    def __str__(self):
        return f'{self.brand} {self.sku} - {self.name}'

    @property
    def effective_oem_codes(self) -> list[str]:
        return self.oem_codes or parse_oem_codes(self.oem)

    @property
    def legacy_oem(self) -> str:
        return self.oem or next(iter(self.oem_codes), '')

    def clean(self):
        self.sku_normalized = normalize_product_sku(self.sku)

        super().clean()

        if self.part_type_id and self.category_id and self.part_type.category_id != self.category_id:
            raise ValidationError({'category': 'Категория товара должна совпадать с категорией типа запчасти'})

    def update_if_changed(self, data: dict, force_update_fields: list | None = None, save: bool = True) -> bool:
        """Сохраняет ручную классификацию при обновлениях из публикаций поставщиков"""

        if self.classification_locked or self.classification_source != ProductClassificationSourceChoices.SERVICE:
            data = {
                key: value
                for key, value in data.items()
                if key not in {'category', 'category_id', 'part_type', 'part_type_id'}
            }
        return super().update_if_changed(data=data, force_update_fields=force_update_fields, save=save)

    def save(self, *args, **kwargs):
        self.sku_normalized = normalize_product_sku(self.sku)
        update_fields = kwargs.get('update_fields')
        if (update_fields is None and 'oem_codes' not in self.get_deferred_fields()) or (
            update_fields is not None and 'oem_codes' in update_fields
        ):
            self.oem_codes = normalize_oem_codes(self.oem_codes)
        if update_fields is not None and 'sku' in update_fields:
            kwargs['update_fields'] = {*update_fields, 'sku_normalized'}
        super().save(*args, **kwargs)


Product._meta.get_field('oem_codes').register_lookup(OemElementIContains)


class PartTypePredictionStatusChoices(BaseTextChoices):
    SUGGESTED = 'suggested', 'Предложено'
    REVIEW = 'review', 'Нужна проверка'
    APPLIED = 'applied', 'Применено'
    CANCELLED = 'cancelled', 'Применение отменено'
    ERROR = 'error', 'Ошибка'


class PartTypePredictionDecisionChoices(BaseTextChoices):
    MATCH = 'match', 'Соответствие найдено'
    UNCERTAIN = 'uncertain', 'Нет уверенного соответствия'


class PartTypePredictionCertaintyChoices(BaseTextChoices):
    HIGH = 'high', 'Высокая'
    MEDIUM = 'medium', 'Средняя'
    LOW = 'low', 'Низкая'


class PartTypeBatchStatusChoices(BaseTextChoices):
    VALIDATING = 'validating', 'Проверяется OpenAI'
    FAILED = 'failed', 'Ошибка'
    IN_PROGRESS = 'in_progress', 'Выполняется'
    FINALIZING = 'finalizing', 'Завершается'
    COMPLETED = 'completed', 'Завершён'
    EXPIRED = 'expired', 'Истёк'
    CANCELLING = 'cancelling', 'Отменяется'
    CANCELLED = 'cancelled', 'Отменён'


class CatalogPartTypeBatch(BaseTimeStampedModel):
    """Пакет классификации товаров каталога в OpenAI Batch API"""

    openai_batch_id = models.CharField(verbose_name='OpenAI batch ID', max_length=128, unique=True)
    input_file_id = models.CharField(verbose_name='Входной файл OpenAI', max_length=128)
    output_file_id = models.CharField(verbose_name='Файл результатов OpenAI', max_length=128, blank=True)
    error_file_id = models.CharField(verbose_name='Файл ошибок OpenAI', max_length=128, blank=True)
    status = models.CharField(
        verbose_name='Статус',
        max_length=16,
        choices=PartTypeBatchStatusChoices,
        default=PartTypeBatchStatusChoices.VALIDATING,
        db_index=True,
    )
    auto_apply = models.BooleanField(verbose_name='Применять уверенные ответы', default=False)
    taxonomy_fingerprint = models.CharField(verbose_name='Версия справочника', max_length=64)
    request_data = models.JSONField(verbose_name='Данные запросов', default=dict, editable=False)
    request_count = models.PositiveIntegerField(verbose_name='Запросов', default=0)
    completed_count = models.PositiveIntegerField(verbose_name='Выполнено', default=0)
    failed_count = models.PositiveIntegerField(verbose_name='Ошибок', default=0)
    prompt_tokens = models.PositiveBigIntegerField(verbose_name='Входных токенов', default=0)
    completion_tokens = models.PositiveBigIntegerField(verbose_name='Выходных токенов', default=0)
    error_message = models.TextField(verbose_name='Ошибка', blank=True, default='')
    finished_at = models.DateTimeField(verbose_name='Завершён', null=True, blank=True)

    class Meta:
        verbose_name = 'Пакет AI-классификации товаров'
        verbose_name_plural = 'Пакеты AI-классификации товаров'
        ordering = ('-created_at',)

    def __str__(self):
        return self.openai_batch_id


class CatalogPartTypePrediction(BaseTimeStampedModel):
    """Предложение AI по типу запчасти опубликованного товара"""

    product = models.OneToOneField(
        Product,
        verbose_name='Товар каталога',
        on_delete=models.CASCADE,
        related_name='classification_prediction',
    )
    suggested_part_type = SmartForeignKey(
        PartType,
        verbose_name='Предложенный тип',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='+',
    )
    decision = models.CharField(
        verbose_name='Решение',
        max_length=PartTypePredictionDecisionChoices.get_max_length(),
        choices=PartTypePredictionDecisionChoices,
        default=PartTypePredictionDecisionChoices.UNCERTAIN,
    )
    certainty = models.CharField(
        verbose_name='Уверенность',
        max_length=PartTypePredictionCertaintyChoices.get_max_length(),
        choices=PartTypePredictionCertaintyChoices,
        blank=True,
        default='',
    )
    status = models.CharField(
        verbose_name='Статус',
        max_length=PartTypePredictionStatusChoices.get_max_length(),
        choices=PartTypePredictionStatusChoices,
        default=PartTypePredictionStatusChoices.SUGGESTED,
        db_index=True,
    )
    reason = models.TextField(verbose_name='Обоснование', blank=True, default='')
    model_name = models.CharField(verbose_name='AI-модель', max_length=64, blank=True, default='')
    input_hash = models.CharField(verbose_name='Хеш входных данных', max_length=64, db_index=True)
    taxonomy_fingerprint = models.CharField(verbose_name='Версия справочника', max_length=64, blank=True, default='')
    manual_override = models.BooleanField(verbose_name='Исправлено вручную', default=False)
    attempt_count = models.PositiveSmallIntegerField(verbose_name='Попыток AI', default=0)
    next_retry_at = models.DateTimeField(verbose_name='Повторить после', null=True, blank=True)
    last_batch_id = models.PositiveBigIntegerField(verbose_name='Последний пакет AI', null=True, blank=True)
    applied_by = SmartForeignKey(
        'core.User',
        verbose_name='Применил',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='+',
    )

    class Meta:
        verbose_name = 'AI-классификация товара'
        verbose_name_plural = 'AI-классификации товаров'

    def __str__(self):
        return str(self.product)


class ProductAnalogueSource(BaseTextChoices):
    MANUAL = 'manual', 'Ручной'
    AUTOTRADE = 'autotrade', 'AutoTrade'
    ROSSKO = 'rossko', 'Rossko'


class ProductRelationTypeChoices(BaseTextChoices):
    CROSS = 'cross', 'Кросс'
    REPLACE = 'replace', 'Замена'
    RELATED = 'related', 'Сопутствующий товар'
    PAIR = 'pair', 'Парная деталь'


class ProductAnalogue(BaseTimeStampedModel):
    """Связь товаров каталога"""

    product: Product = SmartForeignKey(
        Product, on_delete=models.CASCADE, related_name='analogue_entries', verbose_name='Товар'
    )
    analogue: Product = SmartForeignKey(
        Product, on_delete=models.CASCADE, related_name='analogue_of_entries', verbose_name='Аналог'
    )
    source: str = models.CharField(
        max_length=32,
        choices=ProductAnalogueSource,
        db_index=True,
        verbose_name='Источник',
    )
    relation_type: str = models.CharField(
        max_length=ProductRelationTypeChoices.get_max_length(),
        choices=ProductRelationTypeChoices,
        default=ProductRelationTypeChoices.CROSS,
        db_index=True,
        verbose_name='Тип связи',
    )

    class Meta:
        verbose_name = 'Связь товара'
        verbose_name_plural = 'Связи товаров'
        constraints = [SmartUniqueConstraint(fields=['product', 'analogue', 'source', 'relation_type'])]
        indexes = [models.Index(fields=['product', 'source', 'relation_type'])]

    def __str__(self):
        return f'{self.product} → {self.analogue} ({self.get_relation_type_display()}, {self.source})'


class ProductVehicleFitment(BaseTimeStampedModel):
    """Совместимость товара с автомобилями."""

    product: Product = SmartForeignKey(Product, on_delete=models.CASCADE, related_name='vehicle_fitments')

    generation = SmartForeignKey(to='vehicle.Generation', on_delete=models.PROTECT, related_name='product_fitments')
    body = SmartForeignKey(
        to='vehicle.Body', on_delete=models.PROTECT, null=True, blank=True, related_name='product_fitments'
    )
    engine = SmartForeignKey(
        to='vehicle.Engine', on_delete=models.PROTECT, null=True, blank=True, related_name='product_fitments'
    )
    modification = SmartForeignKey(
        to='vehicle.Modification', on_delete=models.PROTECT, null=True, blank=True, related_name='product_fitments'
    )
    complectation = SmartForeignKey(
        to='vehicle.Complectation', on_delete=models.PROTECT, null=True, blank=True, related_name='product_fitments'
    )

    comment: str = models.CharField(verbose_name='Комментарий', max_length=255, blank=True)
    managed_by_supplier = models.BooleanField(verbose_name='Создана поставщиком', default=False)

    class Meta:
        verbose_name = 'Совместимость товара с авто'
        verbose_name_plural = 'Совместимость товаров с авто'
        default_related_name = 'vehicle_fitments'
        ordering = ('product', 'generation', 'body', 'engine', 'modification', 'complectation')
        constraints = [
            SmartUniqueConstraint(
                fields=['product', 'generation', 'body', 'engine', 'modification', 'complectation'],
                nulls_distinct=False,
            )
        ]
        indexes = [
            models.Index(fields=['product']),
            models.Index(fields=['generation', 'body', 'engine']),
            models.Index(fields=['modification']),
            models.Index(fields=['complectation']),
        ]

    @property
    def accuracy_level(self) -> str:
        if self.complectation_id:
            return 'Комплектация'
        if self.modification_id:
            return 'Модификация'
        if self.engine_id:
            return 'Двигатель'
        if self.body_id:
            return 'Кузов'
        return 'Поколение'

    def clean(self):  # noqa: C901
        super().clean()

        errors = {}
        self._fill_vehicle_ancestors()
        generation_id = self.generation_id

        def add_error(field: str, message: str):
            errors.setdefault(field, []).append(message)

        if self.generation_id and not self.generation.is_active:
            add_error(field='generation', message='Поколение должно быть активным')

        if self.body_id:
            if not self.body.is_active:
                add_error(field='body', message='Кузов должен быть активным')
            if self.body.generation_id != generation_id:
                add_error(field='body', message='Кузов должен относиться к выбранному поколению')
            elif not self.body.modifications.filter(stage__generation_id=generation_id, is_active=True).exists():
                add_error(field='body', message='В выбранном поколении нет активных модификаций с этим кузовом')

        if self.engine_id:
            if not self.engine.is_active:
                add_error(field='engine', message='Двигатель должен быть активным')
            elif generation_id:
                from vehicle.models import Modification

                engine_modifications = Modification.objects.filter(
                    stage__generation_id=generation_id,
                    engine_id=self.engine_id,
                    is_active=True,
                )
                if self.body_id and self.body.generation_id == generation_id:
                    engine_modifications = engine_modifications.filter(body_id=self.body_id)

                if not engine_modifications.exists():
                    add_error(field='engine', message='Двигатель должен встречаться в выбранном поколении и кузове')

        if self.modification_id:
            if not self.modification.is_active:
                add_error(field='modification', message='Модификация должна быть активной')
            if not self.modification.stage.is_active:
                add_error(field='modification', message='Период поколения у модификации должен быть активным')
            modification_generation_id = self.modification.stage.generation_id
            if modification_generation_id != generation_id:
                add_error(field='modification', message='Модификация должна относиться к выбранному поколению')
            if self.body_id and self.modification.body_id != self.body_id:
                add_error(field='modification', message='Модификация должна относиться к выбранному кузову')
            if self.engine_id and self.modification.engine_id != self.engine_id:
                add_error(field='modification', message='Модификация должна относиться к выбранному двигателю')

        if self.complectation_id:
            if not self.complectation.is_active:
                add_error(field='complectation', message='Комплектация должна быть активной')
            complectation_modification = self.complectation.modification
            if complectation_modification.stage.generation_id != generation_id:
                add_error(field='complectation', message='Комплектация должна относиться к выбранному поколению')
            if self.modification_id and self.complectation.modification_id != self.modification_id:
                add_error(field='complectation', message='Комплектация должна относиться к выбранной модификации')
            if self.body_id and complectation_modification.body_id != self.body_id:
                add_error(field='complectation', message='Комплектация должна относиться к выбранному кузову')
            if self.engine_id and complectation_modification.engine_id != self.engine_id:
                add_error(field='complectation', message='Комплектация должна относиться к выбранному двигателю')

        if errors:
            raise ValidationError(errors)

    def _fill_vehicle_ancestors(self):
        if self.complectation_id and not self.modification_id:
            self.modification = self.complectation.modification

        if self.modification_id:
            if not self.generation_id:
                self.generation = self.modification.stage.generation
            if not self.body_id:
                self.body = self.modification.body
            if not self.engine_id:
                self.engine = self.modification.engine

    def __str__(self):
        return f'{self.product} / {self.generation} / {self.accuracy_level}'


class ProductVehicleFitmentSource(models.Model):
    fitment = SmartForeignKey(ProductVehicleFitment, on_delete=models.CASCADE, related_name='sources')
    source = models.CharField(verbose_name='Источник', max_length=32)
    source_id = models.CharField(verbose_name='ID товара источника', max_length=64)

    class Meta:
        verbose_name = 'Источник применимости'
        verbose_name_plural = 'Источники применимости'
        constraints = [SmartUniqueConstraint(fields=['fitment', 'source', 'source_id'])]
        indexes = [models.Index(fields=['source', 'source_id'])]

    def __str__(self):
        return f'{self.source}: {self.source_id} / {self.fitment_id}'


class ProductStock(BaseTimeStampedModel):
    """Остаток товара на складе"""

    objects = MapManager.from_queryset(ProductStockQuerySet)()

    product: Product = SmartForeignKey(Product, on_delete=models.PROTECT)
    warehouse = SmartForeignKey(to='seller.Warehouse', on_delete=models.PROTECT)

    qty: int = models.PositiveIntegerField(verbose_name='Остаток', null=True, blank=True)
    reserved_qty: int = models.PositiveIntegerField(verbose_name='В резерве', default=0)

    price: int = models.PositiveIntegerField(verbose_name='Цена')
    old_price: int | None = models.PositiveIntegerField(
        verbose_name='Старая цена',
        null=True,
        blank=True,
        help_text='Цена до скидки, зачёркнутая на витрине; должна быть больше текущей цены',
    )
    wholesale_price: int = models.PositiveIntegerField(verbose_name='Оптовая цена')

    class Meta:
        verbose_name = 'Остаток товара'
        verbose_name_plural = 'Остатки товаров'
        default_related_name = 'stock_items'
        constraints = [
            SmartUniqueConstraint(fields=['product', 'warehouse']),
            # Старая цена (до скидки) обязана быть больше текущей — на уровне БД,
            # потому что импорты пишут остатки через bulk_create мимо clean()
            models.CheckConstraint(
                condition=models.Q(old_price__isnull=True) | models.Q(old_price__gt=models.F('price')),
                name='productstock_old_price_gt_price',
            ),
        ]

    def __str__(self):
        return f'{self.product} @ {self.warehouse}'

    @property
    def available_qty(self) -> int:
        if self.qty is None:
            return 0

        return max(self.qty - self.reserved_qty, 0)

    def clean(self):
        super().clean()

        from seller.models import WarehouseTypeChoices

        if self.old_price is not None and self.price is not None and self.old_price <= self.price:
            raise ValidationError({'old_price': 'Старая цена должна быть больше текущей'})

        if not self.product_id or not self.warehouse_id:
            return
        # Для виртуальных складов продавец товара не важен — склад принадлежит поставщику
        if self.warehouse.warehouse_type == WarehouseTypeChoices.VIRTUAL:
            return
        if self.warehouse.seller_branch_id and self.product.seller_id != self.warehouse.seller_branch.seller_id:
            raise ValidationError({'warehouse': 'Склад должен принадлежать тому же продавцу, что и товар'})


class Picture(SortOrderMixin, BaseTimeStampedModel):
    """Изображения товаров"""

    product: Product = SmartForeignKey(Product, on_delete=models.PROTECT)

    source: str = models.CharField(verbose_name='Источник', max_length=32, choices=get_supplier_choices, db_index=True)

    image = SmartImageField(verbose_name='Изображение')

    class Meta:
        verbose_name = 'Изображение товара'
        verbose_name_plural = 'Изображения товаров'
        default_related_name = 'pictures'

    def __str__(self):
        return str(self.image)


class Unit(BaseTimeStampedModel):
    """Единицы измерений"""

    name: str = models.CharField(
        verbose_name='Название',
        max_length=32,
        unique=True,
        help_text='Например: "Кельвин", "миллиметр", "штука"',
    )
    symbol: str = models.CharField(
        verbose_name='Обозначение',
        max_length=10,
        blank=True,
        default='',
        help_text='Краткий символ: "К", "мм", "шт."',
    )
    description: str = models.TextField(
        verbose_name='Описание',
        blank=True,
        default='',
        help_text='Когда и для чего используется единица измерения',
    )

    class Meta:
        verbose_name = 'Единица измерения'
        verbose_name_plural = 'Единицы измерения'

    def __str__(self):
        return f'{self.name} ({self.symbol})' if self.symbol else self.name


class DataTypeChoices(BaseTextChoices):
    STRING = 'string', 'Строка'
    INTEGER = 'integer', 'Целое число'
    FLOAT = 'float', 'Число с плавающей точкой'
    BOOLEAN = 'boolean', 'Да/Нет'
    DATE = 'date', 'Дата'
    ENUM = 'enum', 'Выбор из списка'


class Attribute(SortOrderMixin, BaseTimeStampedModel):
    """Справочник атрибутов (характеристик)"""

    unit: Unit = SmartForeignKey(Unit, on_delete=models.PROTECT)

    name: str = models.CharField(verbose_name='Название атрибута', max_length=128, unique=True)
    data_type: str = models.CharField(
        verbose_name='Тип данных', max_length=DataTypeChoices.get_max_length(), choices=DataTypeChoices
    )

    is_global: bool = models.BooleanField(verbose_name='Доступен для всех категорий?', default=False, db_index=True)
    is_required: bool = models.BooleanField(verbose_name='Обязательное поле?', default=False, db_index=True)
    is_filterable: bool = models.BooleanField(verbose_name='Использовать в фильтрации?', default=False, db_index=True)

    class Meta:
        verbose_name = 'Атрибут'
        verbose_name_plural = 'Атрибуты'
        ordering = ('sort_order', 'name')

    def __str__(self):
        return self.name


class AttributeChoice(SortOrderMixin, models.Model):
    """Варианты значений для атрибута с типом 'enum'"""

    attribute: Attribute = SmartForeignKey(Attribute, on_delete=models.PROTECT)

    value: str = models.CharField(verbose_name='Значение', max_length=64)

    class Meta:
        verbose_name = 'Вариант значения'
        verbose_name_plural = 'Варианты значений'
        default_related_name = 'choices'
        ordering = ('sort_order', 'value')
        constraints = [SmartUniqueConstraint(fields=['attribute', 'value'])]

    def __str__(self):
        return f'{self.attribute.name}: {self.value}'

    def clean(self):
        super().clean()

        if self.attribute.data_type != DataTypeChoices.ENUM:
            raise ValidationError(
                {'attribute': 'Вариант значения аттрибута можно создать только для аттрибута с типом ENUM'}
            )


class CategoryAttribute(SortOrderMixin, models.Model):
    """Привязка атрибутов к категориям (какие атрибуты доступны для категории).

    Синхронизация атрибутов родительских категорий выполняется явно:
    из админки (хуки save/delete) или management-командой
    `catalog_sync_category_attributes`, без сигналов.
    """

    category: Category = SmartForeignKey(Category, on_delete=models.PROTECT)
    attribute: Attribute = SmartForeignKey(Attribute, on_delete=models.PROTECT)

    is_required_in_category: bool = models.BooleanField(verbose_name='Обязателен в этой категории?', default=False)

    class Meta:
        verbose_name = 'Атрибут категории'
        verbose_name_plural = 'Атрибуты категорий'
        default_related_name = 'category_attributes'
        ordering = ('sort_order',)
        constraints = [SmartUniqueConstraint(fields=['category', 'attribute'])]

    def __str__(self):
        return f'{self.category} - {self.attribute}'

    def clean(self):
        super().clean()

        if not self.category_id or not self.attribute_id:
            return

        if self.attribute.is_global:
            raise ValidationError({'attribute': 'Глобальный атрибут доступен всем категориям без явной привязки'})

        category = self.category
        if category.numchild == 0:
            return

        has_descendant_attribute = self.__class__.objects.filter(
            category__in=category.get_descendants().filter(numchild=0), attribute_id=self.attribute_id
        ).exists()
        if not has_descendant_attribute:
            raise ValidationError(
                {
                    'attribute': (
                        'Атрибут родительской категории должен быть привязан хотя бы к одной конечной подкатегории'
                    )
                }
            )

    @classmethod
    def sync_category_and_ancestors(cls, category: Category):
        """Синхронизирует атрибуты родительских категорий с конечными подкатегориями"""

        for tree_category in [category, *category.get_ancestors()]:
            cls.sync_category_from_descendant_leaves(tree_category)

    @classmethod
    def sync_category_from_descendant_leaves(cls, category: Category):
        if category.numchild == 0:
            return

        descendant_leaves = category.get_descendants().filter(numchild=0)
        leaf_count = descendant_leaves.count()
        if not leaf_count:
            cls.objects.filter(category=category).delete()
            return

        descendant_attribute_stats = (
            cls.objects.filter(category__in=descendant_leaves, attribute__is_global=False)
            .values('attribute_id')
            .annotate(
                sort_order=models.Min('sort_order'),
                required_count=models.Count('id', filter=models.Q(is_required_in_category=True)),
            )
        )
        desired_by_attribute = {
            row['attribute_id']: {
                'sort_order': row['sort_order'] or 0,
                'is_required_in_category': row['required_count'] == leaf_count,
            }
            for row in descendant_attribute_stats
        }

        existing_by_attribute = {
            category_attribute.attribute_id: category_attribute
            for category_attribute in cls.objects.filter(category=category)
        }

        stale_attribute_ids = set(existing_by_attribute) - set(desired_by_attribute)
        if stale_attribute_ids:
            cls.objects.filter(category=category, attribute_id__in=stale_attribute_ids).delete()

        category_attributes_to_create = [
            cls(category=category, attribute_id=attribute_id, **values)
            for attribute_id, values in desired_by_attribute.items()
            if attribute_id not in existing_by_attribute
        ]
        if category_attributes_to_create:
            cls.objects.bulk_create(category_attributes_to_create)

        category_attributes_to_update = []
        for attribute_id, values in desired_by_attribute.items():
            category_attribute = existing_by_attribute.get(attribute_id)
            if not category_attribute:
                continue

            has_changes = False
            for field_name, value in values.items():
                if getattr(category_attribute, field_name) != value:
                    setattr(category_attribute, field_name, value)
                    has_changes = True

            if has_changes:
                category_attributes_to_update.append(category_attribute)

        if category_attributes_to_update:
            cls.objects.bulk_update(
                category_attributes_to_update,
                fields=['sort_order', 'is_required_in_category'],
            )


class ProductAttributeValue(models.Model):
    """Значение атрибута для конкретного товара"""

    product: Product = SmartForeignKey(Product, on_delete=models.PROTECT)
    attribute: Attribute = SmartForeignKey(Attribute, on_delete=models.PROTECT)

    value_choice: AttributeChoice = SmartForeignKey(AttributeChoice, blank=True, null=True, on_delete=models.SET_NULL)

    # Полиморфное хранение значения в зависимости от типа атрибута
    value_string: str = models.CharField(max_length=128, blank=True, null=True)
    value_integer: int = models.IntegerField(blank=True, null=True)
    value_float: float = models.FloatField(blank=True, null=True)
    value_boolean: bool = models.BooleanField(blank=True, null=True)
    value_date: date = models.DateField(blank=True, null=True)

    class Meta:
        verbose_name = 'Значение атрибута товара'
        verbose_name_plural = 'Значения атрибутов товаров'
        default_related_name = 'attribute_values'
        constraints = [SmartUniqueConstraint(fields=['product', 'attribute'])]
        indexes = [
            models.Index(
                fields=['attribute', 'value_choice'],
                include=['product'],
                condition=models.Q(value_choice__isnull=False),
                name='attr_value_facets_idx',
            )
        ]

    def __str__(self):
        return f'{self.product} - {self.attribute.name}: {self.get_value()}'

    def clean(self):
        errors = {}

        def add_error(field: str, message: str):
            errors.setdefault(field, []).append(message)

        if self.product_id and self.attribute_id and self.product.category_id:
            attribute_is_available = (
                self.attribute.is_global
                or CategoryAttribute.objects.filter(
                    category_id=self.product.category_id,
                    attribute_id=self.attribute_id,
                ).exists()
            )
            if not attribute_is_available:
                add_error('attribute', 'Атрибут недоступен для категории товара')

        # Валидация: значение должно соответствовать типу атрибута
        if self.attribute.data_type == 'string' and self.value_string is None:
            add_error('value_string', 'Для строкового атрибута необходимо указать value_string')
        if self.attribute.data_type == 'integer' and self.value_integer is None:
            add_error('value_integer', 'Для числового атрибута необходимо указать value_integer')
        if self.attribute.data_type == 'float' and self.value_float is None:
            add_error('value_float', 'Для дробного атрибута необходимо указать value_float')
        if self.attribute.data_type == 'boolean' and self.value_boolean is None:
            add_error('value_boolean', 'Для булева атрибута необходимо указать value_boolean')
        if self.attribute.data_type == 'date' and self.value_date is None:
            add_error('value_date', 'Для временного атрибута необходимо указать value_date')
        if self.attribute.data_type == 'enum':
            if self.value_choice_id is None:
                add_error('value_choice', 'Для атрибута с выбором из списка необходимо указать value_choice')
            elif self.value_choice.attribute_id != self.attribute_id:
                add_error('value_choice', 'Вариант значения должен относиться к выбранному атрибуту')

        if errors:
            raise ValidationError(errors)

    def get_value(self):
        """Возвращает значение в виде Python-объекта"""

        if self.attribute.data_type == 'string':
            return self.value_string
        if self.attribute.data_type == 'integer':
            return self.value_integer
        if self.attribute.data_type == 'float':
            return self.value_float
        if self.attribute.data_type == 'boolean':
            return self.value_boolean
        if self.attribute.data_type == 'date':
            return self.value_date
        if self.attribute.data_type == 'enum':
            return self.value_choice.value if self.value_choice else None
        return None
