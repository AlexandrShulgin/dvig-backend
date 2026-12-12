from django.db.models import F

from common.models import MapQuerySet


class ProductStockQuerySet(MapQuerySet):
    def available(self, *, quantity: int = 1):
        """Отбирает активные предложения с достаточным свободным остатком на активном складе"""
        if quantity < 1:
            raise ValueError('Количество должно быть больше нуля')
        return self.filter(
            is_active=True,
            warehouse__is_active=True,
            product__is_active=True,
            product__seller__is_active=True,
            qty__gte=F('reserved_qty') + quantity,
        )
