from django.db import models
from django.core.exceptions import ValidationError

from common.fields import SmartForeignKey
from common.models import SlugModelMixin, BaseTimeStampedModel
from common.constraints import SmartUniqueConstraint

from treebeard.mp_tree import MP_Node


class AvitoCategory(MP_Node, BaseTimeStampedModel, SlugModelMixin):
    """Категория Avito Autoload"""

    name: str = models.CharField(verbose_name='Название', max_length=128)
    slug: str = models.SlugField(verbose_name='Slug', max_length=128, db_index=True)
    full_name: str = models.CharField(verbose_name='Полный путь', max_length=512, db_index=True)

    show_fields: bool = models.BooleanField(verbose_name='Есть поля?', default=False)
    is_support_rus_label: bool = models.BooleanField(verbose_name='Поддерживает русские названия?', default=False)

    raw_data: dict = models.JSONField(verbose_name='Сырые данные', default=dict, blank=True)

    node_order_by = ['name']

    class Meta:
        verbose_name = 'Категория Авито'
        verbose_name_plural = 'Категории Авито'
        ordering = ('path',)

    def __str__(self):
        return self.full_name or self.name


class AvitoField(BaseTimeStampedModel):
    """Поле XML-фида Avito Autoload для категории"""

    category: AvitoCategory = SmartForeignKey(AvitoCategory, on_delete=models.CASCADE, related_name='fields')

    parent = SmartForeignKey(
        to='self',
        verbose_name='Родительское поле',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='children',
    )

    tag: str = models.CharField(verbose_name='XML тег', max_length=64, db_index=True)
    label: str = models.CharField(verbose_name='Название', max_length=255, blank=True)
    field_type: str = models.CharField(verbose_name='Тип', max_length=32, blank=True)

    is_required: bool = models.BooleanField(verbose_name='Обязательное?', default=False, db_index=True)
    values: list = models.JSONField(verbose_name='Значения', default=list, blank=True)
    values_link: str = models.CharField(verbose_name='Ссылка на значения', max_length=255, blank=True)
    values_range: dict = models.JSONField(verbose_name='Диапазон', default=dict, blank=True)
    dependency: list = models.JSONField(verbose_name='Условия', default=list, blank=True)

    raw_data: dict = models.JSONField(verbose_name='Сырые данные', default=dict, blank=True)

    class Meta:
        verbose_name = 'Поле Авито'
        verbose_name_plural = 'Поля Авито'
        ordering = ('category', 'parent_id', 'tag')
        constraints = [SmartUniqueConstraint(fields=['category', 'parent', 'tag'], nulls_distinct=False)]
        indexes = [models.Index(fields=['category', 'tag'])]

    def __str__(self):
        return f'{self.category}: {self.tag}'


class AvitoPartTypeMapping(BaseTimeStampedModel):
    """Связь нашего типа запчасти с категорией и обязательными полями Avito"""

    catalog_category = SmartForeignKey(
        to='catalog.Category',
        verbose_name='Категория каталога',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='avito_mappings',
    )
    part_type = SmartForeignKey(
        to='catalog.PartType',
        verbose_name='Тип запчасти',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='avito_mappings',
    )
    avito_category: AvitoCategory = SmartForeignKey(
        AvitoCategory, on_delete=models.PROTECT, related_name='part_type_mappings', verbose_name='Категория Авито'
    )

    field_values: dict = models.JSONField(
        verbose_name='Значения полей Авито',
        default=dict,
        blank=True,
        help_text='Например: {"SparePartType": "Кузов", "BodySparePartType": "Бамперы"}',
    )
    require_compatible_cars: bool = models.BooleanField(verbose_name='Требовать применимость?', default=True)

    class Meta:
        verbose_name = 'Маппинг типа запчасти Авито'
        verbose_name_plural = 'Маппинги типов запчастей Авито'
        constraints = [
            SmartUniqueConstraint(fields=['part_type'], condition=models.Q(part_type__isnull=False)),
            SmartUniqueConstraint(fields=['catalog_category'], condition=models.Q(catalog_category__isnull=False)),
        ]

    def clean(self):
        super().clean()

        if not self.catalog_category_id and not self.part_type_id:
            raise ValidationError('Укажите категорию каталога или тип запчасти')

        if self.part_type_id and self.catalog_category_id and self.part_type.category_id != self.catalog_category_id:
            raise ValidationError({'catalog_category': 'Категория должна совпадать с категорией типа запчасти'})

    def __str__(self):
        return f'{self.part_type or self.catalog_category} -> {self.avito_category}'
