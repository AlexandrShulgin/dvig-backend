"""Публикация применимостей из источников в каталог."""

from django.db import transaction
from django.core.exceptions import ValidationError

from .models import Product, ProductVehicleFitment, ProductVehicleFitmentSource


def publish_supplier_fitments(*, product, source: str, source_id: str, candidates: list[dict]) -> int:
    """Добавляет подтверждённые применимости, не затрагивая ручные и другие источники"""

    count = 0
    with transaction.atomic():
        Product.objects.select_for_update().get(pk=product.pk)
        for fields in candidates:
            fitment = ProductVehicleFitment(product=product, **fields)
            try:
                fitment.clean()
            except ValidationError:
                continue
            fitment, _ = ProductVehicleFitment.objects.get_or_create(
                product=product,
                generation=fitment.generation,
                body=fitment.body,
                engine=fitment.engine,
                modification=fitment.modification,
                complectation=fitment.complectation,
                defaults={'managed_by_supplier': True},
            )
            ProductVehicleFitmentSource.objects.get_or_create(fitment=fitment, source=source, source_id=str(source_id))
            count += 1
    return count
