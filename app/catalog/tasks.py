from django.db.models import Count
from django.core.cache import cache

from celery import shared_task

from catalog.models import ProductStock
from catalog.showcase import city_offers_cache_key, CITY_OFFERS_CACHE_TTL
from catalog.classification import collect_catalog_part_type_batches


@shared_task(ignore_result=True)
def collect_openai_part_type_batches_task():
    """Забирает готовые результаты классификации товаров каталога"""

    return collect_catalog_part_type_batches()


@shared_task(ignore_result=True)
def refresh_showcase_city_offers_task(city_id: int):
    """Сохраняет число уникальных доступных товаров на складах города"""

    count = (
        ProductStock.objects.available()
        .filter(warehouse__city_id=city_id)
        .aggregate(total=Count('product_id', distinct=True))['total']
    )
    cache.set(city_offers_cache_key(city_id), count, timeout=CITY_OFFERS_CACHE_TTL)
