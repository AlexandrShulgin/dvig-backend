from django.db import models
from django.conf import settings
from django.contrib.gis.db import models as gis_models
from django.contrib.gis.geos import Point

from common.fields import SmartForeignKey, SmartImageField
from common.models import SortOrderMixin, BaseTimeStampedModel
from common.constraints import SmartUniqueConstraint
from suppliers.common.models import (
    BaseVehicleMark,
    BaseVehicleModel,
    BaseSupplierProduct,
    BaseSupplierPartType,
    BaseSupplierWarehouse,
)


class JCCountry(BaseTimeStampedModel):
    """Страны на JC"""

    name: str = models.CharField(verbose_name='Название', max_length=64)

    class Meta:
        verbose_name = 'Страна'
        verbose_name_plural = 'Страны'

    def __str__(self):
        return self.name


class JCRegion(BaseTimeStampedModel):
    """Регионы на JC"""

    name: str = models.CharField(verbose_name='Название', max_length=64)

    class Meta:
        verbose_name = 'Регион'
        verbose_name_plural = 'Регионы'

    def __str__(self):
        return self.name


class JCTown(BaseTimeStampedModel):
    """Города на JC"""

    region: JCRegion = SmartForeignKey(JCRegion, on_delete=models.PROTECT)

    name: str = models.CharField(verbose_name='Название', max_length=64)

    location: Point = gis_models.PointField(verbose_name='Координаты', srid=settings.SRID)

    class Meta:
        verbose_name = 'Город'
        verbose_name_plural = 'Города'

    def __str__(self):
        return self.name


class JCSeller(BaseSupplierWarehouse):
    """Продавцы на JC (разборки; «склад поставщика» = продавец площадки)"""

    town: JCTown = SmartForeignKey(JCTown, on_delete=models.PROTECT)
    region: JCRegion = SmartForeignKey(JCRegion, on_delete=models.PROTECT)

    name: str = models.CharField(verbose_name='Название', max_length=64)

    class Meta:
        verbose_name = 'Продавец'
        verbose_name_plural = 'Продавцы'

    def __str__(self):
        return self.name


# class JCPartTypeGroup(BaseTimeStampedModel):
#     """Группа типа запчасти на JC"""
#
#     name: str = models.CharField(verbose_name='Название группы', max_length=4)
#
#     class Meta:
#         verbose_name = 'Группа типа запчасти'
#         verbose_name_plural = 'Группы типов запчастей'
#
#     def __str__(self):
#         return self.name


class JCPartType(BaseSupplierPartType):
    """Типы запчастей на JC"""

    class Meta(BaseSupplierPartType.Meta):
        pass


class JCMark(BaseVehicleMark):
    """Марки (производители)"""

    # name унаследован от базы  # TODO: переименовать в code
    name_format: str = models.CharField(verbose_name='Название', max_length=64)  # TODO: переименовать в name
    brand = SmartForeignKey(
        'catalog.Brand',
        verbose_name='Бренд оригинальных запчастей',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        help_text='Производитель оригинальных OEM-запчастей для публикации в каталоге',
    )

    class Meta(BaseVehicleMark.Meta):
        pass

    @classmethod
    def filter_marks_by_seller(cls, seller: JCSeller, only_found: bool = False):
        if only_found:
            return (
                cls.objects.filter(parts__seller_id=seller.id)
                .annotate(parts_count=models.Count('parts'))
                .order_by('-parts_count')
            )
        return JCMark.objects.annotate(
            parts_count=models.Count(
                models.Case(
                    models.When(parts__seller_id=seller.id, then=1),
                    output_field=models.IntegerField(),
                )
            )
        ).order_by('-parts_count', 'name')


class JCModel(BaseVehicleModel):
    """Модели"""

    mark: JCMark = SmartForeignKey(JCMark, on_delete=models.PROTECT)

    class Meta(BaseVehicleModel.Meta):
        pass

    @classmethod
    def filter_models_by_seller_and_marks(cls, seller: JCSeller, mark: JCMark, only_found: bool = False):
        if only_found:
            return (
                cls.objects.filter(parts__seller_id=seller.id, mark_id=mark.id)
                .annotate(parts_count=models.Count('parts'))
                .order_by('-parts_count')
            )
        return (
            JCModel.objects.filter(mark_id=mark.id)
            .annotate(
                parts_count=models.Count(
                    models.Case(
                        models.When(parts__seller_id=seller.id, then=1),
                        output_field=models.IntegerField(),
                    )
                )
            )
            .order_by('-parts_count', 'name')
        )


class JCBody(BaseTimeStampedModel):
    """Кузов"""

    vehicle_body = SmartForeignKey(to='vehicle.Body', on_delete=models.PROTECT, null=True, blank=True)

    code: str = models.CharField(verbose_name='Код', max_length=32)

    mark: JCMark = SmartForeignKey(JCMark, on_delete=models.PROTECT)
    model: JCModel = SmartForeignKey(JCModel, on_delete=models.PROTECT)

    class Meta:
        verbose_name = 'Кузов'
        verbose_name_plural = 'Кузова'
        constraints = [
            SmartUniqueConstraint(
                fields=['mark', 'model', 'code'],
            )
        ]

    def __str__(self):
        return self.code


class JCEngine(BaseTimeStampedModel):
    """Двигатель, может использоваться в разных брендах и моделях"""

    vehicle_engine = SmartForeignKey(to='vehicle.Engine', on_delete=models.PROTECT, null=True, blank=True)

    code: str = models.CharField(verbose_name='Код', max_length=32)

    mark: JCMark = SmartForeignKey(JCMark, on_delete=models.PROTECT)
    model: JCModel = SmartForeignKey(JCModel, on_delete=models.PROTECT)

    class Meta:
        verbose_name = 'Двигатель'
        verbose_name_plural = 'Двигатели'
        constraints = [
            SmartUniqueConstraint(
                fields=['mark', 'model', 'code'],
            )
        ]

    def __str__(self):
        return self.code


class JCProduct(BaseSupplierProduct):
    """Товары"""

    # Б/у запчасти разборок не имеют артикулов - базовое поле article не используется
    article = None

    seller: JCSeller = SmartForeignKey(JCSeller, on_delete=models.PROTECT)
    part_type: JCPartType = SmartForeignKey(JCPartType, on_delete=models.PROTECT)

    mark: JCMark = SmartForeignKey(JCMark, on_delete=models.PROTECT)
    model: JCModel | None = SmartForeignKey(JCModel, on_delete=models.PROTECT, null=True, blank=True)

    bodies = models.ManyToManyField(JCBody, verbose_name='Кузова')
    engines = models.ManyToManyField(JCEngine, verbose_name='Двигатели')

    marking: str = models.CharField(verbose_name='Маркировка', max_length=32, null=True, blank=True)
    price: int = models.PositiveIntegerField(verbose_name='Цена', db_index=True)
    photos_count: int = models.PositiveSmallIntegerField(verbose_name='Количество фото', null=True, blank=True)

    data: dict = models.JSONField(verbose_name='Данные', default=dict)

    class Meta(BaseSupplierProduct.Meta):
        pass


class JCPicture(SortOrderMixin, BaseTimeStampedModel):
    product = SmartForeignKey(JCProduct, on_delete=models.CASCADE, related_name='pictures')
    image = SmartImageField(verbose_name='Фотография', max_length=255)
    checksum = models.CharField(max_length=64, blank=True, default='')

    class Meta:
        verbose_name = 'Фотография JapanCar'
        verbose_name_plural = 'Фотографии JapanCar'
        ordering = ('sort_order', 'pk')
