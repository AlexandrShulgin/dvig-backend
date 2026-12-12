from typing import Any

from uuid import uuid4
from decimal import ROUND_HALF_EVEN
from pathlib import Path
from itertools import batched
from concurrent.futures import ThreadPoolExecutor

from django import forms
from django.db import transaction
from django.utils import timezone
from django.core.files.storage import storages

from httpx import Client

from etl.wrapper import flow, ETLWrapper, ETLParameter
from etl.registry import register_etl
from suppliers.common.normalizers import normalize_source_value

from .client import ShateMClient, ShateMAPIError
from .images import get_shatem_images
from .models import SMBrand, SMPrice, SMProduct, SMWarehouse
from .importer import read_shatem_price


BULK_BATCH_SIZE = 1000
ARTICLE_BATCH_SIZE = 100


def enrich_shatem_items(items: list[dict], *, client, image_client, progress_callback=None) -> list[dict]:
    """Получает ID по бренду и артикулу и проверяет ссылки на фото до записи прайса в БД"""
    processed = 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        for batch in batched(items, ARTICLE_BATCH_SIZE, strict=False):
            keys = [{'articleCode': item['article'], 'tradeMarkName': item['brand']} for item in batch]
            articles = {}
            for payload in client.search_articles_batch(keys=keys):
                article = payload.get('article', {})
                article_id = article.get('id')
                if not isinstance(article_id, int) or not 0 < article_id <= 2147483647:
                    raise ShateMAPIError('Шате-М вернул некорректный ID артикула')
                key = (
                    normalize_source_value(article.get('tradeMarkName')),
                    normalize_source_value(article.get('code')),
                )
                if key in articles and articles[key] != article_id:
                    raise ShateMAPIError(f'Неоднозначный артикул Шате-М: {key}')
                articles[key] = article_id
            pending = []
            for item in batch:
                key = (normalize_source_value(item['brand']), normalize_source_value(item['article']))
                if article_id := articles.get(key):
                    item['shatem_id'] = article_id
                    pending.append((item, pool.submit(get_shatem_images, article_id, client=image_client)))
            for item, future in pending:
                item['image_urls'] = future.result()
            processed += len(batch)
            if progress_callback:
                progress_callback(processed, len(items))
    return items


@transaction.atomic
def save_shatem_snapshot(items: list[dict], warehouse_id: int) -> dict[str, int]:
    """Атомарно сохраняет товары и полный снимок цен и остатков выбранного склада"""
    if not items:
        raise ValueError('Пустой снимок Шате-М: остатки не изменены')
    SMWarehouse.objects.select_for_update().get(pk=warehouse_id, is_active=True)
    brand_names = sorted({item['brand'] for item in items})
    SMBrand.objects.bulk_create([SMBrand(name=name) for name in brand_names], ignore_conflicts=True)
    brand_ids = {}
    for batch in batched(brand_names, BULK_BATCH_SIZE, strict=False):
        brand_ids.update(SMBrand.objects.filter(name__in=batch).values_list('name', 'pk'))
    fields = (
        'barcode',
        'customs_code',
        'certificate_required',
        'certificate_url',
        'minimum_order_quantity',
    )
    for batch in batched(items, BULK_BATCH_SIZE, strict=False):
        SMProduct.objects.bulk_create(
            [
                SMProduct(
                    brand_id=brand_ids[item['brand']],
                    article=item['article'],
                    code=item['article'],
                    name=item['description'][:255],
                    description=item['description'],
                    **{field: item[field] for field in fields},
                )
                for item in batch
            ],
            update_conflicts=True,
            unique_fields=['brand', 'article'],
            update_fields=['code', 'name', 'description', *fields, 'updated_at'],
        )
    product_ids = {}
    for batch in batched(items, BULK_BATCH_SIZE, strict=False):
        articles = {item['article'] for item in batch}
        for brand_id, article, pk in SMProduct.objects.filter(
            brand_id__in=brand_ids.values(),
            article__in=articles,
        ).values_list('brand_id', 'article', 'pk'):
            product_ids[(brand_id, article)] = pk
    for batch in batched(items, BULK_BATCH_SIZE, strict=False):
        enriched = [
            SMProduct(
                pk=product_ids[(brand_ids[item['brand']], item['article'])],
                shatem_id=item['shatem_id'],
                image_urls=item['image_urls'],
            )
            for item in batch
            if item.get('shatem_id')
        ]
        if enriched:
            SMProduct.objects.bulk_update(enriched, ['shatem_id', 'image_urls'], batch_size=BULK_BATCH_SIZE)
    incoming_ids = {product_ids[(brand_ids[item['brand']], item['article'])] for item in items}
    zeroed = (
        SMPrice.objects.filter(warehouse_id=warehouse_id, quantity_available__gt=0)
        .exclude(
            product_id__in=incoming_ids,
        )
        .update(quantity_available=0, updated_at=timezone.now())
    )
    for batch in batched(items, BULK_BATCH_SIZE, strict=False):
        SMPrice.objects.bulk_create(
            [
                SMPrice(
                    product_id=product_ids[(brand_ids[item['brand']], item['article'])],
                    warehouse_id=warehouse_id,
                    price_value=int(item['price'].to_integral_value(rounding=ROUND_HALF_EVEN)),
                    currency_code='RUB',
                    quantity_available=item['quantity'],
                    quantity_type=item['quantity_type'],
                    multiplicity=item['minimum_order_quantity'],
                    minimum=item['minimum_order_quantity'],
                )
                for item in batch
            ],
            update_conflicts=True,
            unique_fields=['product', 'warehouse'],
            update_fields=[
                'price_value',
                'currency_code',
                'quantity_available',
                'quantity_type',
                'multiplicity',
                'minimum',
                'updated_at',
            ],
        )
    return {
        'saved': len(items),
        'zeroed': zeroed,
        'identified': sum(bool(item.get('shatem_id')) for item in items),
        'images': sum(len(item.get('image_urls', [])) for item in items),
    }


@register_etl
class ShateMWarehouseETL(ETLWrapper):
    """Загрузка названий, кодов и городов доступных складов Шате-М"""

    concurrency_key = 'supplier:shatem'

    def start(self, **kwargs):
        return self.run()

    @flow(step=1)
    def flow_load(self, items):
        """Получение доступных складов через API с ключом из constance"""
        with ShateMClient.from_constance() as client:
            return client.get_locations()

    @flow(step=2)
    @transaction.atomic
    def flow_save(self, locations):
        """Проверка полного ответа и обновление справочника по коду склада"""
        warehouses = []
        codes = set()
        for location in locations:
            if not isinstance(location, dict):
                raise ValueError('Шате-М вернул некорректный склад')
            values = {}
            for field in ('code', 'name', 'city'):
                value = location.get(field)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f'Шате-М вернул некорректное поле склада: {field}')
                values[field] = value.strip()
            warehouse = SMWarehouse(**values)
            warehouse.full_clean(validate_unique=False, validate_constraints=False)
            if warehouse.code in codes:
                raise ValueError(f'Шате-М вернул повторный код склада: {warehouse.code}')
            codes.add(warehouse.code)
            warehouses.append(warehouse)
        for warehouse in warehouses:
            SMWarehouse.objects.update_or_create(
                code=warehouse.code, defaults={'name': warehouse.name, 'city': warehouse.city}
            )
        self.logger.info('Загружено складов Шате-М: %s', len(warehouses))
        return {'loaded': len(warehouses)}


@register_etl
class ShateMPriceETL(ETLWrapper):
    """Загрузка полного прайс-листа Шате-М из CSV или ZIP"""

    concurrency_key = 'supplier:shatem'
    input_parameters = (
        ETLParameter(
            name='file',
            field_class=forms.FileField,
            label='Прайс CSV или ZIP',
            help_text='Windows-1251, разделитель «;». В ZIP должен быть один CSV.',
        ),
        ETLParameter(
            name='warehouse',
            field_class=forms.ModelChoiceField,
            label='Склад Шате-М',
            field_kwargs={'queryset': SMWarehouse.objects.filter(is_active=True).order_by('name'), 'empty_label': None},
        ),
    )

    @classmethod
    def serialize_run_parameters(cls, parameters: dict[str, Any]) -> dict[str, Any]:
        uploaded = parameters['file']
        suffix = Path(uploaded.name).suffix.lower()
        if suffix not in {'.csv', '.zip'}:
            raise ValueError('Выберите CSV или ZIP с CSV')
        name = storages['private'].save(f'etl/shatem/{uuid4().hex}{suffix}', uploaded)
        return {'file_storage_name': name, 'warehouse_id': parameters['warehouse'].pk}

    @classmethod
    def cleanup_serialized_run_parameters(cls, parameters: dict[str, Any]):
        if name := parameters.get('file_storage_name'):
            storages['private'].delete(name)

    def start_with_parameters(self, **parameters):
        if 'file' in parameters:
            parameters = self.serialize_run_parameters(parameters)
            try:
                return self.start(**parameters)
            finally:
                self.cleanup_serialized_run_parameters(parameters)
        return self.start(**parameters)

    def start(self, *, warehouse_id, file_path=None, file_storage_name=None, **kwargs):
        self.warehouse_id = int(warehouse_id)
        self.file_path = file_path
        self.file_storage_name = file_storage_name
        return self.run()

    @flow(step=1)
    def flow_read_price(self, items):
        """Чтение и полная проверка прайса"""
        if self.file_path:
            return read_shatem_price(self.file_path)
        if not self.file_storage_name:
            raise ValueError('Не задан файл прайса')
        with storages['private'].open(self.file_storage_name, 'rb') as source:
            return read_shatem_price(source, filename=self.file_storage_name)

    @flow(step=2)
    def flow_enrich_products(self, items):
        """Получение ID Шате-М и ссылок на фотографии через API и CDN"""

        def progress(processed, total):
            self._raise_if_cancelled()
            if self.current_step and total:
                self.current_step.update_progress(processed / total * 100)

        with ShateMClient.from_constance() as client, Client(timeout=10, follow_redirects=True) as image_client:
            enrich_shatem_items(items, client=client, image_client=image_client, progress_callback=progress)
        missing = [f'{item["brand"]} {item["article"]}' for item in items if not item.get('shatem_id')]
        if missing:
            self.logger.warning(
                'Не найдены в API Шате-М: %s товаров; примеры: %s', len(missing), ', '.join(missing[:10])
            )
        return items

    @flow(step=3)
    def flow_save_snapshot(self, items):
        """Сохранение товаров и замена остатков выбранного склада"""
        stats = save_shatem_snapshot(items, self.warehouse_id)
        from .publisher import sync_catalog_stocks

        warehouse = SMWarehouse.objects.get(pk=self.warehouse_id)
        if warehouse.warehouse_id:
            sync_catalog_stocks(warehouse_ids=[warehouse.warehouse_id])
        self.logger.info('Импорт прайса Шате-М: %s', stats)
        return stats


@register_etl
class ShateMCatalogPublishETL(ETLWrapper):
    """Публикация товаров Шате-М в каталог и загрузка недостающих фотографий"""

    concurrency_key = 'supplier:shatem'
    concurrency_timeout = 60 * 60 * 48

    def start(self, *, product_ids=None, **kwargs):
        self.product_ids = product_ids
        return self.run()

    def start_with_parameters(self, **parameters):
        return self.start(**parameters)

    def update_progress(self, processed, total):
        self._raise_if_cancelled()
        if self.current_step and total:
            self.current_step.update_progress(processed / total * 100)

    @flow(step=1)
    def flow_publish(self, items):
        """Публикация карточек и обновление остатков до скачивания фото"""
        from .publisher import publish_products

        stats = publish_products(product_ids=self.product_ids, progress_callback=self.update_progress)
        self.logger.info('Публикация Шате-М: %s', stats)
        return stats

    @flow(step=2)
    def flow_images(self, items):
        """Загрузка фото без блокировки актуальных остатков при ошибке отдельной карточки"""
        from .images import copy_catalog_pictures

        products = SMProduct.objects.filter(is_active=True, product__seller_id=1).select_related('product', 'brand')
        if self.product_ids is not None:
            products = products.filter(pk__in=self.product_ids)
        total = products.count()
        stats = {'pictures': 0, 'errors': 0}
        with Client(timeout=10, follow_redirects=False) as client:
            for processed, source in enumerate(products.iterator(chunk_size=1000), start=1):
                self._raise_if_cancelled()
                try:
                    stats['pictures'] += copy_catalog_pictures(source, client=client)
                except Exception:
                    stats['errors'] += 1
                    self.logger.warning('Не удалось загрузить фото Шате-М товара %s', source.pk, exc_info=True)
                self.update_progress(processed, total)
        self.logger.info('Фотографии Шате-М: %s', stats)
        return stats
