from django.db import models
from django.core.exceptions import ValidationError

from common.fields import SmartForeignKey, SmartImageField
from common.models import BaseTimeStampedModel
from common.constraints import SmartUniqueConstraint
from suppliers.common.models import BaseSupplierBrand, BaseSupplierProduct, BaseSupplierWarehouse


class FAWarehouse(BaseSupplierWarehouse):
    """Склад ForumAuto"""

    name: str = models.CharField(verbose_name='Название', max_length=64, unique=True)

    class Meta(BaseSupplierWarehouse.Meta):
        pass

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.warehouse_id and (
            self.warehouse.supplier_code != 'forum_auto' or self.warehouse.warehouse_type != 'virtual'
        ):
            raise ValidationError({'warehouse': 'Выберите виртуальный склад поставщика ForumAuto'})


class FABrand(BaseSupplierBrand):
    """Бренд ForumAuto"""

    class Meta(BaseSupplierBrand.Meta):
        pass


class FAProduct(BaseSupplierProduct):
    """Товар ForumAuto"""

    name: str = models.CharField(verbose_name='Название', max_length=255, blank=True)
    brand: FABrand = SmartForeignKey(FABrand, on_delete=models.PROTECT)
    part_type = SmartForeignKey(
        to='catalog.PartType',
        verbose_name='Тип запчасти каталога',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        default=1,
    )

    external_id: int = models.PositiveBigIntegerField(verbose_name='Код ForumAuto', unique=True)
    applicability: str = models.TextField(verbose_name='Применимость', blank=True, default='')
    minimum_order_quantity: int = models.PositiveIntegerField(verbose_name='Минимальное количество заказа', default=1)
    is_returnable: bool = models.BooleanField(verbose_name='Возможен возврат?', default=True)
    images_checked_at = models.DateTimeField(verbose_name='Фото проверены', null=True, blank=True, editable=False)

    class Meta(BaseSupplierProduct.Meta):
        indexes = [models.Index(fields=['brand', 'article'], name='fa_product_brand_article_idx')]

    def __str__(self):
        return f'{self.brand.name} {self.article}'


class FAPicture(BaseTimeStampedModel):
    product = SmartForeignKey(FAProduct, on_delete=models.CASCADE, related_name='pictures')
    image = SmartImageField(verbose_name='Фотография')

    class Meta:
        verbose_name = 'Фотография ForumAuto'
        verbose_name_plural = 'Фотографии ForumAuto'
        ordering = ('pk',)


class FAStock(BaseTimeStampedModel):
    """Цена и наличие товара ForumAuto на складе"""

    product: FAProduct = SmartForeignKey(FAProduct, on_delete=models.PROTECT)
    warehouse: FAWarehouse = SmartForeignKey(FAWarehouse, on_delete=models.PROTECT)

    wholesale_price = models.DecimalField(verbose_name='Закупочная цена за штуку', max_digits=10, decimal_places=2)
    quantity: int = models.PositiveIntegerField(verbose_name='Количество')

    class Meta:
        verbose_name = 'Цена и наличие'
        verbose_name_plural = 'Цены и наличие'
        constraints = [
            SmartUniqueConstraint(
                fields=['product', 'warehouse'],
                name='uq_forum_auto_stock_product_warehouse',
            )
        ]

    def __str__(self):
        return f'{self.product} — {self.quantity} шт. по {self.wholesale_price} руб.'
