from typing import Any

from uuid import uuid4
from pathlib import Path
from itertools import batched
from collections import defaultdict
from dataclasses import asdict, dataclass

from django import forms
from django.db import transaction
from django.db.models import Prefetch
from django.core.exceptions import ValidationError
from django.core.files.storage import storages

import pandas as pd

from constance import config

from etl.wrapper import flow, ETLWrapper, ETLParameter
from etl.registry import register_etl
from common.models import create_or_update_by_id
from catalog.models import ProductStock, normalize_product_sku
from suppliers.pricing import calc_price
from suppliers.common.stocks import upsert_supplier_stocks

from .tasks import parse_autotrade_bool
from .client import AutoTradeClient
from .models import (
    ATCar,
    ATMark,
    ATPart,
    ATUnit,
    ATBrand,
    ATModel,
    ATStock,
    ATCountry,
    ATBodyType,
    ATPartType,
    ATProperty,
    ATWarehouse,
    ATPropertyKey,
    ATPartRelation,
    ATPartRelationTypeChoices,
)
from .publisher import publish_autotrade_parts, get_publishable_parts_queryset, sync_autotrade_product_analogues


AUTOTRADE_BULK_BATCH_SIZE = 1000
AUTOTRADE_RELATION_TYPES = frozenset(ATPartRelationTypeChoices.values)
AUTOTRADE_ANALOGUE_TYPES = frozenset({ATPartRelationTypeChoices.CROSS, ATPartRelationTypeChoices.REPLACE})


AutoTradeItem = dict[str, Any]


@dataclass(frozen=True)
class RelatedModelConfig:
    target_field: str
    source_field: str
    model_cls: type
    id_field: str | None = None


def parse_int(value: Any, default: int | None = 0) -> int | None:
    if value in (None, ''):
        return default

    try:
        return int(float(value))
    except TypeError, ValueError:
        return default


def parse_bool(value: Any) -> bool:
    try:
        return parse_autotrade_bool(value)
    except ValueError:
        return False


def normalize_text(value: Any) -> str | None:
    if value in (None, ''):
        return None

    return str(value).strip() or None


def collect_image_urls(item: AutoTradeItem) -> list[str]:
    urls = []
    for value in (item.get('photo'), item.get('extra_photos'), item.get('photos')):
        if not value:
            continue

        if isinstance(value, str):
            urls.append(value)
            continue

        if isinstance(value, dict):
            urls.extend(str(url) for url in value.values() if url)
            continue

        urls.extend(str(url) for url in value if url)

    return list(dict.fromkeys(urls))


def collect_urls(value: Any) -> list[str]:
    if not value:
        return []

    if isinstance(value, str):
        return [value]

    if isinstance(value, dict):
        return list(dict.fromkeys(str(url) for url in value.values() if url))

    return list(dict.fromkeys(str(url) for url in value if url))


def chunked(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def normalize_autotrade_item_fields(item: AutoTradeItem) -> AutoTradeItem:
    if article := normalize_text(item.get('article')):
        item.setdefault('vendor_code', article)

    if brand_name := normalize_text(item.get('brand')):
        item.setdefault('brand_name', brand_name)

    if part_type_name := normalize_text(item.get('part_type_name')):
        item.setdefault('part_type', part_type_name)

    if country_name := normalize_text(item.get('country')):
        item.setdefault('country_of_origin', country_name)

    return item


def normalize_api_items(result: Any) -> list[AutoTradeItem]:
    if not isinstance(result, dict):
        return []

    raw_items = result.get('items') or []

    if isinstance(raw_items, dict):
        items: list[AutoTradeItem] = []
        for vendor_code, item_or_items in raw_items.items():
            if isinstance(item_or_items, dict):
                items.append(normalize_autotrade_item_fields({'vendor_code': vendor_code, **item_or_items}))
                continue

            if isinstance(item_or_items, list):
                items.extend(
                    normalize_autotrade_item_fields({'vendor_code': vendor_code, **item})
                    for item in item_or_items
                    if isinstance(item, dict)
                )

        return items

    if isinstance(raw_items, list):
        return [normalize_autotrade_item_fields(dict(item)) for item in raw_items if isinstance(item, dict)]

    return []


def filter_autotrade_relation_items(
    items: list[AutoTradeItem] | None, relation_types: frozenset[str] = AUTOTRADE_RELATION_TYPES
) -> list[AutoTradeItem]:
    if not isinstance(items, list):
        return []

    return [item for item in items if normalize_text(item.get('type')) in relation_types]


def sync_autotrade_catalog_analogues_for_part_ids(part_ids: list[int] | set[int]) -> int:
    parts = list(
        ATPart.objects.filter(id__in=part_ids, product__isnull=False)
        .prefetch_related(
            Prefetch(
                'outgoing_relations',
                queryset=ATPartRelation.objects.filter(
                    to_part__product__isnull=False,
                ).select_related('to_part'),
            )
        )
        .only('id', 'product')
    )
    return sync_autotrade_product_analogues(parts, delete_incoming=False)


def fill_item_from_part(item: AutoTradeItem, part: ATPart) -> AutoTradeItem:
    item.setdefault('id', part.id)
    item.setdefault('inside_id_in', part.vendor_id)
    item.setdefault('vendor_id', part.vendor_id)
    item.setdefault('vendor_code', part.vendor_code)
    item.setdefault('name', part.name)
    item.setdefault('description', part.description)
    item.setdefault('discounted', part.discounted)
    item.setdefault('applicability_exists', part.applicability_exists)
    item.setdefault('brand_id', part.brand_id)
    item.setdefault('brand_name', part.brand.name)
    item.setdefault('part_type_id', part.part_type_id)
    item.setdefault('part_type', part.part_type.name)
    item.setdefault('unit_id', part.unit_id)
    item.setdefault('unit', part.unit.name)
    item.setdefault('country_of_origin_id', part.country_of_origin_id)
    item.setdefault('country_of_origin', part.country_of_origin.name)
    item.setdefault('image_urls', part.image_urls)
    return item


def transform_related_items(items: list[AutoTradeItem], logger) -> list[AutoTradeItem]:
    def map_by_name(config: RelatedModelConfig, item: AutoTradeItem, objects_map: dict[str, Any]) -> None:
        field_value = normalize_text(item.get(config.source_field))
        if not field_value:
            return

        if related_object := objects_map.get(field_value):
            item[f'{config.target_field}_id'] = related_object.id
            return

        related_object = config.model_cls.objects.create(name=field_value)
        objects_map[related_object.name] = related_object
        item[f'{config.target_field}_id'] = related_object.id

        logger.info('Create new %s #%s %s', config.source_field, related_object.id, related_object.name)

    def map_by_id(config: RelatedModelConfig, item: AutoTradeItem, objects_map: dict[int, Any]) -> None:
        if not config.id_field:
            return

        object_id = parse_int(item.get(config.id_field))
        field_value = normalize_text(item.get(config.source_field))
        if not object_id or not field_value:
            return

        related_object = create_or_update_by_id(
            objects_map=objects_map,
            model_cls=config.model_cls,
            object_id=object_id,
            data={'name': field_value, 'is_active': True},
        )
        item[f'{config.target_field}_id'] = related_object.id

    id_configs = (
        RelatedModelConfig('brand', 'brand_name', ATBrand, 'brand_id'),
        RelatedModelConfig('part_type', 'part_type', ATPartType, 'part_type_id'),
    )
    name_configs = (
        RelatedModelConfig('country_of_origin', 'country_of_origin', ATCountry),
        RelatedModelConfig('unit', 'unit', ATUnit),
    )

    id_maps = {related_config.target_field: related_config.model_cls.objects.get_map() for related_config in id_configs}
    name_maps = {
        related_config.target_field: related_config.model_cls.objects.get_map('name') for related_config in name_configs
    }

    for item in items:
        normalize_autotrade_item_fields(item)
        for related_config in id_configs:
            map_by_id(related_config, item, id_maps[related_config.target_field])
        for related_config in name_configs:
            map_by_name(related_config, item, name_maps[related_config.target_field])

    return items


def deduplicate_autotrade_items(items: list[AutoTradeItem]) -> list[AutoTradeItem]:
    item_by_id: dict[int, AutoTradeItem] = {}

    for item in items:
        if part_id := parse_int(item.get('id')):
            item_by_id[part_id] = item

    return list(item_by_id.values())


def get_autotrade_item_lookup_key(item: AutoTradeItem) -> tuple[str, str] | None:
    brand_name = normalize_text(item.get('brand_name') or item.get('brand'))
    vendor_code = normalize_text(item.get('vendor_code') or item.get('article'))
    if not brand_name or not vendor_code:
        return None

    return brand_name, normalize_product_sku(vendor_code)


def get_existing_part_map(items: list[AutoTradeItem]) -> dict[tuple[str, str], ATPart]:
    brand_names = {
        brand_name for item in items if (brand_name := normalize_text(item.get('brand_name') or item.get('brand')))
    }
    if not brand_names:
        return {}

    part_by_key: dict[tuple[str, str], ATPart] = {}
    ambiguous_keys: set[tuple[str, str]] = set()
    parts = (
        ATPart.objects.filter(is_active=True, brand__name__in=brand_names)
        .select_related('brand')
        .only('id', 'vendor_code', 'brand__name')
    )
    for part in parts:
        key = (part.brand.name, normalize_product_sku(part.vendor_code))
        if key in ambiguous_keys:
            continue
        if key in part_by_key:
            ambiguous_keys.add(key)
            del part_by_key[key]
            continue

        part_by_key[key] = part

    return part_by_key


def mark_existing_autotrade_items(items: list[AutoTradeItem]) -> list[AutoTradeItem]:
    part_by_key = get_existing_part_map(items)
    for item in items:
        lookup_key = get_autotrade_item_lookup_key(item)
        existing_part = part_by_key.get(lookup_key) if lookup_key else None
        item['_is_existing_part'] = existing_part is not None
        if existing_part is not None:
            item['_existing_part_id'] = existing_part.id

    return items


def build_autotrade_part(item: AutoTradeItem) -> ATPart | None:
    normalize_autotrade_item_fields(item)

    part_id = parse_int(item.get('id'))
    vendor_id = normalize_text(item.get('inside_id_in') or item.get('vendor_id') or part_id)
    vendor_code = normalize_text(item.get('vendor_code') or item.get('article'))
    raw_name = normalize_text(item.get('name') or item.get('title') or vendor_code)
    name = raw_name

    brand_id = parse_int(item.get('brand_id'))
    unit_id = parse_int(item.get('unit_id'))
    part_type_id = parse_int(item.get('part_type_id'))
    country_of_origin_id = parse_int(item.get('country_of_origin_id'))

    if not all((part_id, vendor_id, vendor_code, name, brand_id, unit_id, part_type_id, country_of_origin_id)):
        return None

    return ATPart(
        id=part_id,
        vendor_id=vendor_id,
        vendor_code=vendor_code,
        name=name,
        description=normalize_text(item.get('description')),
        brand_id=brand_id,
        unit_id=unit_id,
        part_type_id=part_type_id,
        country_of_origin_id=country_of_origin_id,
        discounted=parse_bool(item.get('discounted')),
        applicability_exists=parse_bool(item.get('applicability_exists')),
        image_urls=item.get('image_urls') or collect_image_urls(item),
    )


def validate_autotrade_part(part: ATPart) -> dict[str, list[str]]:
    try:
        part.full_clean(
            exclude=[
                'product',
                'brand',
                'unit',
                'part_type',
                'country_of_origin',
                'applicability',
            ],
            validate_unique=False,
            validate_constraints=False,
        )
    except ValidationError as error:
        return error.message_dict

    return {}


def save_autotrade_parts(items: list[AutoTradeItem], logger) -> dict[str, int]:
    parts: list[ATPart] = []
    skipped_count = 0

    for item in items:
        part = build_autotrade_part(item)
        if part is None:
            skipped_count += 1
            continue

        validation_errors = validate_autotrade_part(part)
        if validation_errors:
            logger.warning('AutoTrade товар %s пропущен: %s', item.get('id'), validation_errors)
            skipped_count += 1
            continue

        parts.append(part)

    if parts:
        ATPart.objects.bulk_create(
            parts,
            batch_size=AUTOTRADE_BULK_BATCH_SIZE,
            update_conflicts=True,
            unique_fields=['id'],
            update_fields=[
                'vendor_id',
                'vendor_code',
                'name',
                'description',
                'brand',
                'unit',
                'country_of_origin',
                'part_type',
                'discounted',
                'applicability_exists',
                'image_urls',
                'updated_at',
            ],
        )

    logger.info('Сохранено товаров AutoTrade: %s, пропущено: %s', len(parts), skipped_count)
    return {'saved': len(parts), 'skipped': skipped_count}


def iter_item_stocks(item: AutoTradeItem, warehouse_id: int | None = None):
    stocks = item.get('stocks') or {}
    if not isinstance(stocks, dict):
        stocks = {}

    if warehouse_id is not None:
        stock_data = stocks.get(str(warehouse_id)) or stocks.get(warehouse_id)
        if isinstance(stock_data, dict):
            if parse_bool(stock_data.get('only_with_install')):
                stock_data = {
                    **stock_data,
                    'quantity_packed': 0,
                    'quantity_unpacked': 0,
                    'balance': 0,
                    'only_with_install': '0',
                }
            yield warehouse_id, stock_data
        else:
            yield (
                warehouse_id,
                {
                    'price': item.get('whole_price') or item.get('price'),
                    'quantity_packed': 0,
                    'quantity_unpacked': 0,
                    'balance': 0,
                    'only_with_install': '0',
                },
            )
        return

    for stock_warehouse_id, raw_stock in stocks.items():
        if isinstance(raw_stock, dict):
            stock_data = raw_stock
            if parse_bool(raw_stock.get('only_with_install')):
                stock_data = {
                    **raw_stock,
                    'quantity_packed': 0,
                    'quantity_unpacked': 0,
                    'balance': 0,
                    'only_with_install': '0',
                }
            yield parse_int(stock_warehouse_id), stock_data


def iter_confirmed_item_stocks(item, warehouse_id, confirmed_warehouse_ids):
    """Различает частичный ответ и подтверждённый снимок запрошенных складов"""

    if confirmed_warehouse_ids is None:
        yield from iter_item_stocks(item, warehouse_id)
        return
    stocks = item.get('stocks')
    if not isinstance(stocks, dict) or any(
        not parse_int(key) or not isinstance(value, dict) for key, value in stocks.items()
    ):
        raise ValueError(f'AutoTrade: товар #{item.get("id")} не содержит корректного снимка stocks')
    scope = set(confirmed_warehouse_ids)
    present = {parse_int(key) for key in stocks}
    for missing_id in scope - present:
        yield missing_id, {'quantity_packed': 0, 'quantity_unpacked': 0}
    for stock_id, stock in iter_item_stocks(item, warehouse_id):
        if stock_id in scope:
            yield stock_id, stock


def format_id_sample(ids: set[int], limit: int = 10) -> str:
    sorted_ids = sorted(ids)
    sample = ', '.join(str(item_id) for item_id in sorted_ids[:limit])
    remaining_count = len(sorted_ids) - limit
    if remaining_count > 0:
        return f'{sample} и ещё {remaining_count}'

    return sample


def sync_catalog_stocks_from_autotrade(stocks: list[ATStock]) -> int:
    if not stocks:
        return 0

    part_ids = {stock.part_id for stock in stocks}
    warehouse_ids = {stock.warehouse_id for stock in stocks}
    product_id_by_part_id = dict(
        ATPart.objects.filter(id__in=part_ids, product__isnull=False).values_list('id', 'product_id')
    )
    catalog_warehouse_id_by_at_warehouse_id = dict(
        ATWarehouse.objects.filter(
            id__in=warehouse_ids,
            warehouse__isnull=False,
            warehouse__supplier_code='autotrade',
        ).values_list('id', 'warehouse_id')
    )

    catalog_stock_by_key: dict[tuple[int, int], ProductStock] = {}
    for stock in stocks:
        product_id = product_id_by_part_id.get(stock.part_id)
        warehouse_id = catalog_warehouse_id_by_at_warehouse_id.get(stock.warehouse_id)
        if not product_id or not warehouse_id:
            continue

        price = calc_price(stock.whole_price).price
        catalog_stock_by_key[(product_id, warehouse_id)] = ProductStock(
            product_id=product_id,
            warehouse_id=warehouse_id,
            qty=stock.quantity_unpacked,
            price=price,
            wholesale_price=stock.whole_price,
            is_active=True,
        )

    catalog_stocks = list(catalog_stock_by_key.values())
    if not catalog_stocks:
        return 0

    upsert_supplier_stocks(
        catalog_stocks,
        batch_size=AUTOTRADE_BULK_BATCH_SIZE,
    )
    return len(catalog_stocks)


@transaction.atomic
def save_autotrade_stocks(
    items: list[AutoTradeItem],
    logger,
    *,
    warehouse_id: int | None = None,
    confirmed_warehouse_ids: list[int] | None = None,
) -> dict[str, int]:
    """Применяет остатки и снимает исчезнувшие склады только в подтверждённой области ответа API"""

    stock_rows: list[tuple[int, int, AutoTradeItem, AutoTradeItem]] = []
    saved_count = 0
    skipped_count = 0
    missing_part_ids: set[int] = set()
    missing_warehouse_ids: set[int] = set()

    for item in items:
        part_id = parse_int(item.get('id'))
        if not part_id:
            skipped_count += 1
            continue

        for stock_warehouse_id, stock_data in iter_confirmed_item_stocks(item, warehouse_id, confirmed_warehouse_ids):
            if not stock_warehouse_id or parse_bool(stock_data.get('only_with_install')):
                skipped_count += 1
                continue

            stock_rows.append((part_id, stock_warehouse_id, item, stock_data))

    for rows_batch in chunked(stock_rows, AUTOTRADE_BULK_BATCH_SIZE):
        existing_part_ids = set(
            ATPart.objects.filter(id__in={part_id for part_id, _, _, _ in rows_batch}).values_list('id', flat=True)
        )
        existing_warehouse_ids = set(
            ATWarehouse.objects.filter(id__in={warehouse_id for _, warehouse_id, _, _ in rows_batch}).values_list(
                'id', flat=True
            )
        )
        stocks: list[ATStock] = []

        for part_id, stock_warehouse_id, item, stock_data in rows_batch:
            if part_id not in existing_part_ids:
                missing_part_ids.add(part_id)
                skipped_count += 1
                continue

            if stock_warehouse_id not in existing_warehouse_ids:
                missing_warehouse_ids.add(stock_warehouse_id)
                skipped_count += 1
                continue

            stocks.append(
                ATStock(
                    part_id=part_id,
                    warehouse_id=stock_warehouse_id,
                    whole_price=parse_int(
                        item.get('whole_price'),
                        parse_int(stock_data.get('price'), parse_int(item.get('price'))),
                    ),
                    quantity_packed=parse_int(stock_data.get('quantity_packed')),
                    quantity_unpacked=parse_int(
                        stock_data.get('quantity_unpacked'),
                        parse_int(stock_data.get('balance')),
                    ),
                    delivery_period=parse_int(stock_data.get('delivery_period')) or None,
                    in_way=parse_bool(stock_data.get('in_way')),
                )
            )

        if not stocks:
            continue

        ATStock.objects.bulk_create(
            stocks,
            batch_size=AUTOTRADE_BULK_BATCH_SIZE,
            update_conflicts=True,
            unique_fields=['part', 'warehouse'],
            update_fields=[
                'whole_price',
                'quantity_packed',
                'quantity_unpacked',
                'delivery_period',
                'in_way',
                'updated_at',
            ],
        )
        saved_count += len(stocks)
        catalog_synced_count = sync_catalog_stocks_from_autotrade(stocks)
        if catalog_synced_count:
            logger.info('Синхронизировано остатков AutoTrade в каталог: %s', catalog_synced_count)

    if missing_part_ids:
        logger.warning(
            'Пропущены остатки AutoTrade для отсутствующих товаров: %s',
            format_id_sample(missing_part_ids),
        )

    if missing_warehouse_ids:
        logger.warning(
            'Пропущены остатки AutoTrade для отсутствующих складов: %s',
            format_id_sample(missing_warehouse_ids),
        )

    logger.info('Сохранено остатков AutoTrade: %s, пропущено: %s', saved_count, skipped_count)
    return {'saved': saved_count, 'skipped': skipped_count}


@register_etl
class AutoTradeWarehouseETL(ETLWrapper):
    """Загрузка доступных складов"""

    def start(self, *args, **kwargs):
        return self.run()

    @flow(step=1)
    def flow_load(self, items):
        """Загрузка доступных складов"""

        with AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client:
            return client.getStoragesList()

    @flow(step=2)
    def flow_save(self, warehouses: dict):
        """Сохранение доступных складов"""

        warehouse_ids: set[int] = set()
        warehouses_map = ATWarehouse.objects.get_map()

        for warehouse_data in warehouses.values():
            warehouse_id: int = int(warehouse_data['id'])
            warehouse_name: str = warehouse_data['name']
            warehouse_legend: str = warehouse_data['legend']
            warehouse_for_stocks: bool = parse_autotrade_bool(warehouse_data['for_stocks'])
            warehouse_for_realization: bool = parse_autotrade_bool(warehouse_data['for_realization'])
            warehouse_for_delivery: bool = parse_autotrade_bool(warehouse_data['for_delivery'])

            warehouse_ids.add(warehouse_id)

            create_or_update_by_id(
                objects_map=warehouses_map,
                model_cls=ATWarehouse,
                object_id=warehouse_id,
                data={
                    'name': warehouse_name,
                    'legend': warehouse_legend,
                    'for_stocks': warehouse_for_stocks,
                    'for_realization': warehouse_for_realization,
                    'for_delivery': warehouse_for_delivery,
                    'is_active': True,
                },
            )

        deactivated_count: int = (
            ATWarehouse.objects.filter(is_active=True).exclude(id__in=warehouse_ids).update(is_active=False)
        )
        if deactivated_count:
            self.logger.info('Deactivated missing AutoTrade warehouses: %s', deactivated_count)

        return {
            'loaded': len(warehouse_ids),
            'deactivated': deactivated_count,
        }


@register_etl
class AutoTradeExcelETL(ETLWrapper):
    """Обновление товаров из excel файла"""

    EXCEL_COL_VENDOR_CODE = 'Артикул'
    EXCEL_COL_TITLE = 'ТМЦ'
    EXCEL_COL_BRAND = 'Бренд'
    EXCEL_COL_PRICE = 'Цена (RUB)'

    file_path: str | None = None
    file_storage_name: str | None = None
    warehouse_id: int | None = None
    update_all_products: bool = False
    input_parameters = (
        ETLParameter(
            name='file',
            field_class=forms.FileField,
            label='Excel файл',
            help_text='Файл с колонками: Артикул, ТМЦ, Бренд, Цена (RUB).',
        ),
        ETLParameter(
            name='warehouse',
            field_class=forms.ModelChoiceField,
            label='Склад',
            help_text='Склад AutoTrade, для которого будут загружены остатки и цены.',
            field_kwargs={
                'queryset': ATWarehouse.objects.filter(is_active=True).order_by('name'),
                'empty_label': None,
            },
        ),
        ETLParameter(
            name='update_all_products',
            field_class=forms.BooleanField,
            label='Обновить все товары',
            help_text='Если выключено, API будет запрошен только для новых пар бренд + нормализованный артикул.',
            field_kwargs={'required': False, 'initial': False},
        ),
    )

    def start(self, *args, **kwargs):
        self.file_path = kwargs.get('file_path')
        self.file_storage_name = kwargs.get('file_storage_name')
        self.warehouse_id = int(kwargs['warehouse_id'])
        self.update_all_products = bool(kwargs.get('update_all_products', False))
        return self.run()

    @classmethod
    def serialize_run_parameters(cls, parameters: dict) -> dict:
        uploaded_file = parameters['file']
        warehouse = parameters['warehouse']
        suffix = Path(uploaded_file.name).suffix or '.xlsx'
        storage_name = storages['private'].save(name=f'etl/autotrade/{uuid4().hex}{suffix}', content=uploaded_file)

        return {
            # TODO: Может стоит добавить "оригинальное" название файла?
            'file_storage_name': storage_name,
            'warehouse_id': warehouse.pk,
            'update_all_products': bool(parameters.get('update_all_products', False)),
        }

    @classmethod
    def cleanup_serialized_run_parameters(cls, parameters: dict):
        if storage_name := parameters.get('file_storage_name'):
            storages['private'].delete(storage_name)

    def start_with_parameters(self, **parameters):
        if 'file' in parameters:
            parameters = self.serialize_run_parameters(parameters)
            try:
                return self.start(**self._get_start_kwargs(parameters))
            finally:
                self.cleanup_serialized_run_parameters(parameters)

        return self.start(**self._get_start_kwargs(parameters))

    @staticmethod
    def _get_start_kwargs(parameters: dict) -> dict:
        start_kwargs = {
            'file_storage_name': parameters.get('file_storage_name'),
            'warehouse_id': parameters['warehouse_id'],
            'update_all_products': parameters.get('update_all_products', False),
        }
        for parameter_name in ('update_all_properties', 'update_all_applicability'):
            if parameter_name in parameters:
                start_kwargs[parameter_name] = parameters.get(parameter_name, False)

        return start_kwargs

    @staticmethod
    def _clean_excel_value(value: Any) -> Any:
        if pd.isna(value):
            return None

        return value

    @flow(step=1)
    def flow_load_excel(self, items) -> list[AutoTradeItem]:
        """Загрузка товаров из Excel файла"""

        if not self.file_path and not self.file_storage_name:
            raise ValueError('file_path or file_storage_name is required')

        if self.warehouse_id is None:
            raise ValueError('warehouse_id is required')

        if self.file_path:
            df = pd.read_excel(self.file_path)
        else:
            with storages['private'].open(self.file_storage_name, mode='rb') as file:
                df = pd.read_excel(file)

        items: list[AutoTradeItem] = []
        for _, row in df.iterrows():
            vendor_code = normalize_text(self._clean_excel_value(row[self.EXCEL_COL_VENDOR_CODE]))
            if not vendor_code:
                continue

            item: AutoTradeItem = {
                'warehouse_id': self.warehouse_id,
                'vendor_code': vendor_code,
                'title': self._clean_excel_value(row[self.EXCEL_COL_TITLE]),
                'brand': self._clean_excel_value(row[self.EXCEL_COL_BRAND]),
                'whole_price': self._clean_excel_value(row[self.EXCEL_COL_PRICE]),
                'location': self._clean_excel_value(row.iloc[4]),
            }
            items.append(item)

        return items

    @flow(step=2)
    def flow_skipping_loaded(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Пропуск уже загруженных товаров"""

        items = mark_existing_autotrade_items(items)
        existing_count = sum(1 for item in items if item.get('_is_existing_part'))
        if self.update_all_products:
            self.logger.info('AutoTrade Excel: к обновлению отправлены все строки: %s', len(items))
            return items

        if existing_count:
            self.logger.info(
                'AutoTrade Excel: пропущено уже загруженных товаров: %s из %s. '
                'Для обновления всех включите "Обновить все товары".',
                existing_count,
                len(items),
            )

        return [item for item in items if not item.get('_is_existing_part')]

    @flow(step=3)
    def flow_data_saturation(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Насыщение данными из API"""

        if not items:
            return []

        len_items: int = len(items)
        enriched_items: list[AutoTradeItem] = []

        with AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client:
            for i, item in enumerate(items, start=1):
                if self.current_step:
                    self.current_step.update_progress((i / len_items) * 100)

                title = item.get('title')
                brand = item.get('brand')
                vendor_code = item.get('vendor_code')
                self.logger.debug('%s/%s #%s "%s"...', i, len_items, vendor_code, title)

                try:
                    result = client.getItemsByQuery(
                        q=[vendor_code],
                        storages=item.get('warehouse_ids') or [item['warehouse_id']],
                        with_stocks_and_prices=1,
                        strict=1,
                        replace=0,
                        cross=0,
                        discount=0,
                        related=0,
                    )
                except Exception as error:
                    self.logger.warning('AutoTrade item loading failed for #%s: %s', vendor_code, error)
                    continue

                found_items = result.get('items') or []

                if not found_items:
                    self.logger.info('AutoTrade item #%s was not found', vendor_code)
                    continue

                for part in found_items:
                    if normalize_text(part.get('article')) != vendor_code:
                        continue

                    if normalize_text(part.get('brand_name')) != brand:
                        continue

                    enriched_items.append({**item, **part})

        return enriched_items

    @flow(step=4)
    def flow_related_transformation(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Преобразование связанных полей"""

        return transform_related_items(items, self.logger)

    @flow(step=5)
    def flow_removing_duplicates(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Удаление дубликатов"""

        return deduplicate_autotrade_items(items)

    @flow(step=6)
    def flow_save_product(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение товаров"""

        save_autotrade_parts(items, self.logger)

        return items

    @flow(step=7)
    def flow_save_availability(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение наличия товаров"""

        save_autotrade_stocks(items, self.logger, warehouse_id=self.warehouse_id)

        return items

    @flow(step=8)
    def flow_publish_to_catalog(self, items: list[AutoTradeItem]) -> dict[str, int]:
        """Публикация новых товаров в каталог"""

        part_ids = [part_id for item in items if (part_id := parse_int(item.get('id')))]
        parts = get_publishable_parts_queryset().filter(id__in=part_ids, product__isnull=True)
        stats = publish_autotrade_parts(parts)
        self.logger.info(
            'Новых товаров AutoTrade опубликовано в каталог: %s, пропущено: %s',
            stats.published,
            stats.skipped,
        )
        return asdict(stats)


@register_etl
class AutoTradeExcelPriceStockUpdateETL(ETLWrapper):
    """Обновление цен и остатков AutoTrade из excel файла (без запросов к API)"""

    file_path: str | None = None
    file_storage_name: str | None = None
    warehouse_id: int | None = None
    input_parameters = (
        ETLParameter(
            name='file',
            field_class=forms.FileField,
            label='Excel файл',
            help_text='Файл с колонками: Артикул, ТМЦ, Бренд, Цена (RUB).',
        ),
        ETLParameter(
            name='warehouse',
            field_class=forms.ModelChoiceField,
            label='Склад',
            help_text='Склад AutoTrade, для которого будут загружены остатки и цены.',
            field_kwargs={
                'queryset': ATWarehouse.objects.filter(is_active=True).order_by('name'),
                'empty_label': None,
            },
        ),
    )

    def start(self, *args, **kwargs):
        self.file_path = kwargs.get('file_path')
        self.file_storage_name = kwargs.get('file_storage_name')
        self.warehouse_id = int(kwargs['warehouse_id'])
        return self.run()

    @classmethod
    def serialize_run_parameters(cls, parameters: dict) -> dict:
        uploaded_file = parameters['file']
        warehouse = parameters['warehouse']
        suffix = Path(uploaded_file.name).suffix or '.xlsx'
        storage_name = storages['private'].save(name=f'etl/autotrade/{uuid4().hex}{suffix}', content=uploaded_file)
        return {
            'file_storage_name': storage_name,
            'warehouse_id': warehouse.pk,
        }

    @classmethod
    def cleanup_serialized_run_parameters(cls, parameters: dict):
        if storage_name := parameters.get('file_storage_name'):
            storages['private'].delete(storage_name)

    def start_with_parameters(self, **parameters):
        if 'file' in parameters:
            parameters = self.serialize_run_parameters(parameters)
            try:
                return self.start(
                    file_storage_name=parameters.get('file_storage_name'),
                    warehouse_id=parameters['warehouse_id'],
                )
            finally:
                self.cleanup_serialized_run_parameters(parameters)

        return self.start(
            file_storage_name=parameters.get('file_storage_name'),
            warehouse_id=parameters['warehouse_id'],
        )

    @staticmethod
    def _clean_excel_value(value: Any) -> Any:
        if pd.isna(value):
            return None
        return value

    @flow(step=1)
    def flow_load_excel(self, items) -> list[AutoTradeItem]:
        """Загрузка товаров из Excel файла"""

        if not self.file_path and not self.file_storage_name:
            raise ValueError('file_path or file_storage_name is required')
        if self.warehouse_id is None:
            raise ValueError('warehouse_id is required')

        if self.file_path:
            df = pd.read_excel(self.file_path)
        else:
            with storages['private'].open(self.file_storage_name, mode='rb') as file:
                df = pd.read_excel(file)

        items: list[AutoTradeItem] = []
        for _, row in df.iterrows():
            vendor_code = normalize_text(self._clean_excel_value(row[AutoTradeExcelETL.EXCEL_COL_VENDOR_CODE]))
            if not vendor_code:
                continue

            item: AutoTradeItem = {
                'warehouse_id': self.warehouse_id,
                'vendor_code': vendor_code,
                'title': self._clean_excel_value(row[AutoTradeExcelETL.EXCEL_COL_TITLE]),
                'brand': self._clean_excel_value(row[AutoTradeExcelETL.EXCEL_COL_BRAND]),
                'whole_price': self._clean_excel_value(row[AutoTradeExcelETL.EXCEL_COL_PRICE]),
                # 5-я колонка — наличие по складу (название колонки = название склада).
                # Если значение не числовое (локация, метка) — сохраняем None,
                # чтобы fallback на 1 сработал при накоплении.
                'quantity_excel': parse_int(self._clean_excel_value(row.iloc[4]), None),
            }
            items.append(item)

        return items

    @flow(step=2)
    def flow_match_existing_parts(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Поиск существующих товаров"""

        if not items:
            return []

        brand_names = {brand for item in items if (brand := normalize_text(item.get('brand')))}

        parts = (
            ATPart.objects.filter(is_active=True, brand__name__in=brand_names)
            .select_related('brand')
            .only('id', 'vendor_code', 'brand__name')
            .order_by('id')
        )
        part_by_key: dict[tuple[str, str], ATPart] = {}
        ambiguous_keys: set[tuple[str, str]] = set()
        for part in parts:
            key = (part.brand.name, normalize_product_sku(part.vendor_code))
            if key in part_by_key:
                ambiguous_keys.add(key)
                continue
            part_by_key[key] = part

        result_by_part_id: dict[int, AutoTradeItem] = {}
        skipped_count = 0
        ambiguous_count = 0

        for item in items:
            vendor_code = normalize_text(item.get('vendor_code'))
            brand_name = normalize_text(item.get('brand'))
            if not vendor_code or not brand_name:
                skipped_count += 1
                continue

            key = (brand_name, normalize_product_sku(vendor_code))
            if key in ambiguous_keys:
                ambiguous_count += 1
                continue

            part = part_by_key.get(key)
            if not part:
                skipped_count += 1
                continue

            price = parse_int(item.get('whole_price'), parse_int(item.get('price')))
            if not price:
                skipped_count += 1
                continue

            result_item = result_by_part_id.get(part.id)
            if not result_item:
                result_item = {
                    **item,
                    'id': part.id,
                    'vendor_code': part.vendor_code,
                    'brand_name': part.brand.name,
                    'price': price,
                    'whole_price': price,
                    'stocks': {
                        str(self.warehouse_id): {
                            'quantity_packed': 0,
                            'quantity_unpacked': 0,
                            'only_with_install': '0',
                        }
                    },
                }
                result_by_part_id[part.id] = result_item

            result_item['price'] = price
            result_item['whole_price'] = price
            # Берём фактическое количество из Excel (5-я колонка); fallback = 1 для обратной совместимости
            result_item['stocks'][str(self.warehouse_id)]['quantity_unpacked'] += parse_int(
                item.get('quantity_excel'), 1
            )

        if ambiguous_count:
            self.logger.warning('Пропущено неоднозначных строк Excel AutoTrade: %s', ambiguous_count)

        self.logger.info(
            'Найдено товаров AutoTrade для обновления: %s, пропущено строк: %s',
            len(result_by_part_id),
            skipped_count + ambiguous_count,
        )
        return list(result_by_part_id.values())

    @flow(step=3)
    def flow_save_prices(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Цены сохраняются в ATStock.whole_price на шаге остатков"""

        self.logger.info('Цены AutoTrade будут сохранены в остатках: %s', len(items))
        return items

    @flow(step=4)
    def flow_save_availability(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение наличия товаров"""

        save_autotrade_stocks(items, self.logger, warehouse_id=self.warehouse_id)
        return items


@register_etl
class AutoTradeAvailabilityUpdateETL(ETLWrapper):
    """ETL для обновления остатков из API с сохранением каждого пакета"""

    batch_size = 60
    concurrency_key = 'supplier:autotrade'
    concurrency_timeout = 60 * 60 * 12

    def start(self, *args, parts: list[ATPart] | None = None, **kwargs):
        return self.run(items=parts)

    def get_parts_queryset(self):
        return (
            ATPart.objects.filter(is_active=True)
            .select_related('brand')
            .only('id', 'vendor_code', 'brand_id', 'brand__name', 'updated_at')
            .order_by('updated_at', 'id')
        )

    @flow(step=1)
    def flow_load(self, parts):
        """Подготовка товаров без загрузки всего каталога в память"""
        if parts is None:
            parts = self.get_parts_queryset()
            total = parts.count()
            batches = batched(parts.iterator(chunk_size=self.batch_size), self.batch_size, strict=False)
        else:
            total = len(parts)
            batches = batched(parts, self.batch_size, strict=False)
        self.logger.info('Будет обновлено %s товаров!', total)
        return {'batches': batches, 'total': total}

    @flow(step=2)
    def flow_data_saturation(self, plan) -> dict[str, int]:
        """Получение и сохранение остатков пакетами без накопления ответов API в памяти"""
        totals = {'processed': 0, 'saved': 0, 'skipped': 0}
        total = plan['total']
        if not total:
            return totals

        warehouse_ids = list(ATWarehouse.objects.filter(is_active=True).values_list('id', flat=True))
        if not warehouse_ids:
            self.mark_partial('Нет активных складов AutoTrade для обновления остатков')
            return totals

        with AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client:
            for parts_batch in plan['batches']:
                self._raise_if_cancelled()
                items = []
                part_by_id = {part.id: part for part in parts_batch}
                parts_by_key = defaultdict(list)
                items_param = {}
                for part in parts_batch:
                    parts_by_key[(part.vendor_code, part.brand.name)].append(part)
                    items_param.setdefault(part.vendor_code, {})[part.brand.name] = part.brand_id

                result = client.getStocksAndPrices(
                    storages=warehouse_ids,
                    items=items_param,
                    with_stocks_and_prices=1,
                    strict=1,
                )

                received_ids = set()
                for item in normalize_api_items(result):
                    vendor_code = normalize_text(item.get('vendor_code') or item.get('article'))
                    # ID ответа имеет приоритет. Без него нужен полный ключ бренд/артикул;
                    # неоднозначный ответ не привязывается к случайной локальной карточке.
                    part = part_by_id.get(parse_int(item.get('id'))) if item.get('id') is not None else None
                    if part is None and item.get('id') is None:
                        key = (vendor_code, normalize_text(item.get('brand_name')))
                        candidates = parts_by_key.get(key, [])
                        part = candidates[0] if len(candidates) == 1 else None
                    if part is None or not isinstance(item.get('stocks'), dict):
                        self.mark_partial('AutoTrade: пропущен ответ без однозначного товара или корректного stocks')
                        continue
                    received_ids.add(part.id)
                    item['id'] = part.id
                    items.append(item)
                missing_ids = set(part_by_id) - received_ids
                if missing_ids:
                    self.mark_partial(
                        f'AutoTrade: наличие не подтверждено для товаров {format_id_sample(missing_ids)}; '
                        'остатки сохранены'
                    )

                stats = save_autotrade_stocks(
                    deduplicate_autotrade_items(items), self.logger, confirmed_warehouse_ids=warehouse_ids
                )
                totals['saved'] += stats['saved']
                totals['skipped'] += stats['skipped']
                totals['processed'] += len(parts_batch)
                if self.current_step:
                    self.current_step.update_processed_count(totals['processed'])
                    self.current_step.update_progress(totals['processed'] / total * 100)

        return totals


@register_etl
class AutoTradeAvailabilityFastUpdateETL(AutoTradeAvailabilityUpdateETL):
    """ETL для быстрого обновление товаров из API"""

    batch_size = 55

    def get_parts_queryset(self):
        return super().get_parts_queryset().filter(atstock__quantity_unpacked__in=[0, 1, 2, 3, 4, 5]).distinct()


@register_etl
class AutoTradePropertyAPIETL(ETLWrapper):
    """ETL для обновления характеристик товаров из API"""

    def start(self, *args, parts: list[ATPart] | None = None, **kwargs):
        return self.run(items=parts)

    @flow(step=1)
    def flow_load(self, parts: list[ATPart] | None) -> list[ATPart]:
        """Получение всех товаров"""

        if parts is None:
            parts = list(
                ATPart.objects.filter(is_active=True)
                .select_related('brand')
                .only('id', 'vendor_code', 'brand__name')
                .order_by('updated_at')
            )

        self.logger.info('Будет обновлено %s товаров!', len(parts))

        return parts

    @flow(step=2)
    def flow_data_saturation(self, parts: list[ATPart]) -> list[AutoTradeItem]:
        """Насыщение данными из API"""

        items: list[AutoTradeItem] = []
        len_parts = len(parts)
        if not len_parts:
            return items

        with AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client:
            for i, part in enumerate(parts, start=1):
                if self.current_step:
                    self.current_step.update_progress((i / len_parts) * 100)

                self.logger.debug('[%s/%s] %s #%s', i, len_parts, part.brand.name, part.vendor_code)

                try:
                    result = client.getTechInfo(article=part.vendor_code, brand=part.brand.name)
                except Exception as error:
                    self.logger.warning('AutoTrade tech info loading failed for #%s: %s', part.vendor_code, error)
                    continue

                if properties := result.get('items'):
                    items.append({'id': part.id, 'properties': properties})

        return items

    @flow(step=3)
    def flow_related_transformation(self, parts: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Преобразование связанных полей"""

        key_map = ATPropertyKey.objects.get_map('name')

        for part in parts:
            for item in part.get('properties', []):
                field_name = normalize_text(item.get('key'))
                if not field_name:
                    continue

                if property_key := key_map.get(field_name):
                    item['key_id'] = property_key.id
                else:
                    property_key = ATPropertyKey.objects.create(name=field_name)
                    key_map[property_key.name] = property_key

                    item['key_id'] = property_key.id

                    self.logger.info('Create new ATPropertyKey #%s %s', property_key.id, property_key.name)

        return parts

    @flow(step=4)
    def flow_save_properties(self, parts: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение свойств товаров"""

        properties: list[ATProperty] = []

        for part in parts:
            for item in part.get('properties', []):
                value = normalize_text(item.get('value'))
                if not value or not item.get('key_id'):
                    continue

                properties.append(
                    ATProperty(
                        part_id=part.get('id'),
                        key_id=item.get('key_id'),
                        value=value[:64],
                    )
                )

        if properties:
            ATProperty.objects.bulk_create(
                properties,
                batch_size=AUTOTRADE_BULK_BATCH_SIZE,
                update_conflicts=True,
                unique_fields=['part', 'key'],
                update_fields=['value', 'updated_at'],
            )

        self.logger.info('Сохранено свойств AutoTrade: %s', len(properties))
        return parts


@register_etl
class AutoTradeApplicabilityAPIETL(ETLWrapper):
    """ETL для обновления применимости товара к моделям авто из API"""

    def start(self, *args, parts: list[ATPart] | None = None, **kwargs):
        return self.run(items=parts)

    @flow(step=1)
    def flow_load(self, parts: list[ATPart] | None) -> list[ATPart]:
        """Получение всех товаров"""

        if parts is None:
            parts = list(
                ATPart.objects.filter(is_active=True, applicability_exists=True)
                .select_related('brand')
                .only('id', 'vendor_code', 'brand__name', 'applicability_exists')
                .order_by('updated_at')
            )

        self.logger.info('Будет обновлено %s товаров!', len(parts))

        return parts

    @flow(step=2)
    def flow_data_saturation(self, parts: list[ATPart]) -> list[AutoTradeItem]:
        """Насыщение данными из API"""

        items: list[AutoTradeItem] = []
        len_parts = len(parts)
        if not len_parts:
            return items

        with AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client:
            for i, part in enumerate(parts, start=1):
                if self.current_step:
                    self.current_step.update_progress((i / len_parts) * 100)

                self.logger.info('[%s/%s] %s #%s', i, len_parts, part.brand.name, part.vendor_code)

                try:
                    result = client.getApplicabilityV2(article=part.vendor_code, brand=part.brand.name)
                except Exception as error:
                    self.logger.warning('AutoTrade applicability loading failed for #%s: %s', part.vendor_code, error)
                    continue

                if applicability_items := result.get('items'):
                    items.append({'part_id': part.id, 'applicability_items': applicability_items})

        return items

    @flow(step=3)
    def flow_save_related_fields(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение связанных полей"""

        marks: dict[int, ATMark] = {}
        models: dict[int, ATModel] = {}
        body_types: dict[int, ATBodyType] = {}

        self.logger.info('Собираем связанные поля...')
        for item in items:
            for applicability in item.get('applicability_items', []):
                mark_id = parse_int(applicability.get('mark_id'))
                mark_name = normalize_text(applicability.get('mark_name'))
                model_id = parse_int(applicability.get('model_id'))
                model_name = normalize_text(applicability.get('model_name'))
                body_type_id = parse_int(applicability.get('body_type_id'))
                body_type_name = normalize_text(applicability.get('body_type_name'))

                if mark_id and mark_name:
                    marks[mark_id] = ATMark(id=mark_id, name=mark_name)
                if model_id and model_name and mark_id:
                    models[model_id] = ATModel(id=model_id, mark_id=mark_id, name=model_name)
                if body_type_id and body_type_name:
                    body_types[body_type_id] = ATBodyType(id=body_type_id, name=body_type_name)

        self.logger.info('Сохраняем все марки...')
        ATMark.objects.bulk_create(
            marks.values(),
            update_conflicts=True,
            unique_fields=['id'],
            update_fields=['name', 'updated_at'],
            batch_size=AUTOTRADE_BULK_BATCH_SIZE,
        )

        self.logger.info('Сохраняем все модели...')
        ATModel.objects.bulk_create(
            models.values(),
            update_conflicts=True,
            unique_fields=['id'],
            update_fields=['name', 'mark', 'updated_at'],
            batch_size=AUTOTRADE_BULK_BATCH_SIZE,
        )

        self.logger.info('Сохраняем все типы кузовов...')
        ATBodyType.objects.bulk_create(
            body_types.values(),
            update_conflicts=True,
            unique_fields=['id'],
            update_fields=['name', 'updated_at'],
            batch_size=AUTOTRADE_BULK_BATCH_SIZE,
        )

        return items

    @flow(step=4)
    def flow_save_automobile(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение автомобилей"""

        cars: dict[int, ATCar] = {}

        for item in items:
            for applicability in item.get('applicability_items', []):
                applicability_id = parse_int(applicability.get('id'))
                mark_id = parse_int(applicability.get('mark_id'))
                model_id = parse_int(applicability.get('model_id'))
                body_type_id = parse_int(applicability.get('body_type_id'))
                year_from = parse_int(applicability.get('year_from'))
                extra_name = normalize_text(applicability.get('extra_name'))

                if not all((applicability_id, mark_id, model_id, body_type_id, year_from, extra_name)):
                    continue

                cars[applicability_id] = ATCar(
                    id=applicability_id,
                    extra_name=extra_name,
                    mark_id=mark_id,
                    model_id=model_id,
                    body_type_id=body_type_id,
                    restyling=normalize_text(applicability.get('restyling')),
                    generation=normalize_text(applicability.get('generation')),
                    year_from=year_from,
                    year_to=parse_int(applicability.get('year_to')) or None,
                    photos=collect_urls(applicability.get('photos')),
                )

        if cars:
            ATCar.objects.bulk_create(
                cars.values(),
                update_conflicts=True,
                unique_fields=['id'],
                update_fields=[
                    'extra_name',
                    'mark',
                    'model',
                    'body_type',
                    'restyling',
                    'generation',
                    'year_from',
                    'year_to',
                    'photos',
                    'updated_at',
                ],
            )

        self.logger.info('Сохранено автомобилей AutoTrade: %s', len(cars))
        return items

    @flow(step=5)
    def flow_save_applicability(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение применяемости к моделям"""

        through_model = ATPart.applicability.through
        part_ids = [item['part_id'] for item in items if item.get('part_id')]
        car_ids = {
            parse_int(applicability.get('id'))
            for item in items
            for applicability in item.get('applicability_items', [])
            if parse_int(applicability.get('id'))
        }
        existing_car_ids = set(ATCar.objects.filter(id__in=car_ids).values_list('id', flat=True))
        through_instances = []

        for item in items:
            part_id = item.get('part_id')
            if not part_id:
                continue

            applicability_ids = [
                parse_int(applicability.get('id'))
                for applicability in item.get('applicability_items', [])
                if parse_int(applicability.get('id')) in existing_car_ids
            ]
            through_instances.extend(
                through_model(atpart_id=part_id, atcar_id=applicability_id) for applicability_id in applicability_ids
            )

        self.logger.info('Удаляем старые связи...')
        with transaction.atomic():
            through_model.objects.filter(atpart_id__in=part_ids).delete()

            self.logger.info('Создаём новые связи...')
            through_model.objects.bulk_create(through_instances, ignore_conflicts=True)

        return items


@register_etl
class AutoTradeCatalogFitmentsETL(ETLWrapper):
    """Публикация сопоставленных применимостей AutoTrade в каталог"""

    def start(self, **kwargs):
        return self.run()

    @flow(step=1)
    def flow_sync(self, items):
        """Сопоставление автомобилей и публикация применимостей"""

        from .publisher import link_autotrade_vehicles, sync_autotrade_fitments

        self._raise_if_cancelled()
        links = link_autotrade_vehicles()
        stats = sync_autotrade_fitments(
            ATPart.objects.filter(is_active=True, product__isnull=False, product__is_active=True)
        )
        return {**links, **stats}


@register_etl
class AutoTradeImagesETL(ETLWrapper):
    """ETL для нормализации ссылок на изображения"""

    def start(self, *args, **kwargs):
        return self.run()

    @flow(step=1)
    def flow_load(self, items) -> list[ATPart]:
        """Получение товаров с фото"""

        parts = list(ATPart.objects.exclude(image_urls=[]).only('id', 'image_urls'))
        self.logger.info('Будет обработано %s товаров с фото...', len(parts))
        return parts

    @flow(step=2)
    def flow_normalize(self, parts: list[ATPart]) -> dict[str, int]:
        """Нормализация ссылок на фото"""

        updated_parts: list[ATPart] = []
        for part in parts:
            image_urls = collect_urls(part.image_urls)
            if image_urls == part.image_urls:
                continue

            part.image_urls = image_urls
            updated_parts.append(part)

        if updated_parts:
            ATPart.objects.bulk_update(updated_parts, fields=['image_urls', 'updated_at'], batch_size=1000)

        self.logger.info('Нормализовано товаров с фото: %s', len(updated_parts))

        return {'processed': len(parts), 'updated': len(updated_parts)}


@register_etl
class AutoTradeAnaloguesAPIETL(ETLWrapper):
    """ETL для обновления аналогов/замен товаров из API AutoTrade (getReplacesAndCrosses)"""

    def start(self, *args, parts: list[ATPart] | None = None, **kwargs):
        return self.run(items=parts)

    @flow(step=1)
    def flow_load(self, parts: list[ATPart] | None) -> list[ATPart]:
        """Получение всех активных товаров"""

        if parts is None:
            parts = list(
                ATPart.objects.filter(is_active=True)
                .select_related('brand')
                .only('id', 'vendor_code', 'brand__name')
                .order_by('id')
            )

        self.logger.info('Загружаем аналоги для %s товаров', len(parts))
        return parts

    @flow(step=2)
    def flow_data_saturation(self, parts: list[ATPart]) -> dict[str, int]:
        """Загрузка связей из API с немедленным сохранением"""

        stats = AutoTradeAnaloguesAPIETL._empty_analogue_stats()
        len_parts = len(parts)
        if not len_parts:
            return stats

        with AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client:
            for i, part in enumerate(parts, start=1):
                if self.current_step:
                    self.current_step.update_progress((i / len_parts) * 100)

                self.logger.debug('[%s/%s] %s #%s', i, len_parts, part.brand.name, part.vendor_code)

                try:
                    result = client.getReplacesAndCrosses(
                        article=part.vendor_code,
                        brand=part.brand.name,
                        discount=0,
                    )
                except Exception as error:
                    self.logger.warning('AutoTrade analogues loading failed for #%s: %s', part.vendor_code, error)
                    continue

                raw_analogues = filter_autotrade_relation_items(result.get('items'))
                item = {'part_id': part.id, 'raw_analogues': raw_analogues}
                save_result = AutoTradeAnaloguesAPIETL.flow_save_analogues(self, [item], log=False)
                for key, value in save_result.items():
                    stats[key] += value

                stats['analogues_synced'] += sync_autotrade_catalog_analogues_for_part_ids([part.id])

        self.logger.info(
            'Обновлены связи AutoTrade из API: %s связей (%s cross, %s replace, %s related), %s связей каталога',
            stats['relation_pairs'],
            stats['cross_pairs'],
            stats['replace_pairs'],
            stats['related_pairs'],
            stats['analogues_synced'],
        )
        return stats

    @staticmethod
    def _empty_analogue_stats() -> dict[str, int]:
        return {
            'parts_with_relations': 0,
            'relation_pairs': 0,
            'cross_pairs': 0,
            'replace_pairs': 0,
            'related_pairs': 0,
            'parts_with_analogues': 0,
            'analogue_pairs': 0,
            'analogues_synced': 0,
        }

    def flow_save_analogues(self, items: list[AutoTradeItem], *, log: bool = True) -> dict[str, int]:
        """Синхронизация связей AutoTrade из getReplacesAndCrosses"""

        if not items:
            return AutoTradeAnaloguesAPIETL._empty_analogue_stats()

        # Собираем все (brand_name, article) пары для bulk-resolve
        all_raw = [raw for item in items for raw in filter_autotrade_relation_items(item.get('raw_analogues'))]
        part_by_key = get_existing_part_map(all_raw)

        # Строим желаемые связи: source_part_id → set[(target_part_id, relation_type)]
        desired: dict[int, set[tuple[int, str]]] = {}
        for item in items:
            part_id = item['part_id']
            relation_items: set[tuple[int, str]] = set()
            for raw in filter_autotrade_relation_items(item.get('raw_analogues')):
                key = get_autotrade_item_lookup_key(raw)
                relation_type = normalize_text(raw.get('type'))
                if key and (target := part_by_key.get(key)) and target.id != part_id:
                    relation_items.add((target.id, relation_type))
            if relation_items:
                desired[part_id] = relation_items

        queried_ids = {item['part_id'] for item in items}
        relation_rows = [
            ATPartRelation(from_part_id=part_id, to_part_id=target_id, relation_type=relation_type)
            for part_id, relation_items in desired.items()
            for target_id, relation_type in relation_items
        ]

        with transaction.atomic():
            ATPartRelation.objects.filter(from_part_id__in=queried_ids).delete()
            if relation_rows:
                ATPartRelation.objects.bulk_create(relation_rows, ignore_conflicts=True)

        type_counts = {
            relation_type: sum(1 for row in relation_rows if row.relation_type == relation_type)
            for relation_type in AUTOTRADE_RELATION_TYPES
        }
        analogue_pairs = type_counts[ATPartRelationTypeChoices.CROSS] + type_counts[ATPartRelationTypeChoices.REPLACE]
        if log:
            self.logger.info(
                'Обновлены связи AutoTrade: %s товаров со связями, %s связей (%s cross, %s replace, %s related)',
                len(desired),
                len(relation_rows),
                type_counts[ATPartRelationTypeChoices.CROSS],
                type_counts[ATPartRelationTypeChoices.REPLACE],
                type_counts[ATPartRelationTypeChoices.RELATED],
            )
        return {
            'parts_with_relations': len(desired),
            'relation_pairs': len(relation_rows),
            'cross_pairs': type_counts[ATPartRelationTypeChoices.CROSS],
            'replace_pairs': type_counts[ATPartRelationTypeChoices.REPLACE],
            'related_pairs': type_counts[ATPartRelationTypeChoices.RELATED],
            'parts_with_analogues': sum(
                any(relation_type in AUTOTRADE_ANALOGUE_TYPES for _, relation_type in relation_items)
                for relation_items in desired.values()
            ),
            'analogue_pairs': analogue_pairs,
            'analogues_synced': 0,
        }


@register_etl
class AutoTradeCatalogPublishETL(ETLWrapper):
    """Публикация товаров AutoTrade в каталог"""

    def start(self, *args, parts: list[ATPart] | None = None, **kwargs):
        return self.run(items=parts)

    @flow(step=1)
    def flow_load(self, parts: list[ATPart] | None) -> list[int]:
        """Получение товаров для публикации"""

        if parts is None:
            part_ids = list(get_publishable_parts_queryset().values_list('id', flat=True))
        else:
            part_ids = [part.id for part in parts]

        self.logger.info('Будет обработано %s товаров AutoTrade', len(part_ids))
        return part_ids

    @flow(step=2)
    def flow_publish(self, part_ids: list[int]) -> dict[str, int]:
        """Публикация товаров в каталог"""

        def update_publish_progress(processed: int, total: int):
            if self.current_step and total:
                self.current_step.update_progress((processed / total) * 100)

        parts = get_publishable_parts_queryset().filter(id__in=part_ids)
        stats = publish_autotrade_parts(parts, progress_callback=update_publish_progress)
        self.logger.info(
            'Публикация AutoTrade завершена: опубликовано %s, пропущено %s',
            stats.published,
            stats.skipped,
        )
        return asdict(stats)

    @flow(step=3)
    def flow_sync_analogues(self, stats: dict[str, int]) -> dict[str, int]:
        """Синхронизация связей AutoTrade → catalog.ProductAnalogue"""

        parts_with_product = list(
            ATPart.objects.filter(product__isnull=False)
            .prefetch_related(
                Prefetch(
                    'outgoing_relations',
                    queryset=ATPartRelation.objects.filter(
                        to_part__product__isnull=False,
                    ).select_related('to_part'),
                )
            )
            .only('id', 'product')
        )
        synced_count = sync_autotrade_product_analogues(parts_with_product)
        self.logger.info('Синхронизировано аналогов AutoTrade в каталог: %s', synced_count)
        return {**stats, 'analogues_synced': synced_count}


@register_etl
class AutoTradeFullExcelETL(AutoTradeExcelETL):
    """Полная загрузка товаров AutoTrade из excel файла"""

    part_ids: list[int]
    new_part_ids: list[int]
    existing_excel_part_ids: list[int]
    update_all_properties: bool = False
    update_all_applicability: bool = False
    publish_to_catalog: bool = True

    input_parameters = (
        *AutoTradeExcelETL.input_parameters,
        ETLParameter(
            name='update_all_properties',
            field_class=forms.BooleanField,
            label='Обновить характеристики у всех',
            help_text='Если выключено, характеристики обновятся только для новых товаров текущего запуска.',
            field_kwargs={'required': False, 'initial': False},
        ),
        ETLParameter(
            name='update_all_applicability',
            field_class=forms.BooleanField,
            label='Обновить применимости у всех',
            help_text='Если выключено, применимости обновятся только для новых товаров текущего запуска.',
            field_kwargs={'required': False, 'initial': False},
        ),
        ETLParameter(
            name='publish_to_catalog',
            field_class=forms.BooleanField,
            label='Выполнить публикацию в каталог',
            help_text='Если выключено, товары не будут опубликованы в общий каталог.',
            field_kwargs={'required': False, 'initial': True},
        ),
    )

    def start(self, *args, **kwargs):
        self.update_all_properties = bool(kwargs.get('update_all_properties', False))
        self.update_all_applicability = bool(kwargs.get('update_all_applicability', False))
        self.publish_to_catalog = bool(kwargs.get('publish_to_catalog', True))
        return super().start(*args, **kwargs)

    @classmethod
    def serialize_run_parameters(cls, parameters: dict) -> dict:
        result = super().serialize_run_parameters(parameters)
        result['update_all_properties'] = bool(parameters.get('update_all_properties', False))
        result['update_all_applicability'] = bool(parameters.get('update_all_applicability', False))
        result['publish_to_catalog'] = bool(parameters.get('publish_to_catalog', True))
        return result

    @flow(step=2)
    def flow_skipping_loaded(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Подготовка товаров к загрузке"""

        items = mark_existing_autotrade_items(items)
        self.existing_excel_part_ids = [
            int(item['_existing_part_id']) for item in items if item.get('_existing_part_id')
        ]
        existing_count = len(self.existing_excel_part_ids)
        if self.update_all_products:
            self.logger.info('Полный AutoTrade Excel: к обновлению отправлены все строки: %s', len(items))
            return items

        if existing_count:
            self.logger.info(
                'Полный AutoTrade Excel: пропущено уже загруженных товаров: %s из %s. '
                'Для обновления всех включите "Обновить все товары".',
                existing_count,
                len(items),
            )

        return [item for item in items if not item.get('_is_existing_part')]

    def _load_parts_by_ids(self, *, only_with_applicability: bool = False, only_new: bool = False) -> list[ATPart]:
        part_ids = getattr(self, 'new_part_ids', []) if only_new else getattr(self, 'part_ids', [])
        queryset = (
            ATPart.objects.filter(id__in=part_ids, is_active=True)
            .select_related('brand', 'part_type', 'unit', 'country_of_origin')
            .order_by('id')
        )
        if only_with_applicability:
            queryset = queryset.filter(applicability_exists=True)

        return list(queryset)

    @flow(step=8)
    def flow_load_saved_parts(self, items: list[AutoTradeItem]) -> list[ATPart]:
        """Получение сохранённых товаров"""

        saved_part_ids = [parse_int(item.get('id')) for item in items if parse_int(item.get('id'))]
        new_part_ids = [
            parse_int(item.get('id'))
            for item in items
            if parse_int(item.get('id')) and not item.get('_is_existing_part')
        ]
        extra_existing_ids = (
            getattr(self, 'existing_excel_part_ids', [])
            if self.update_all_properties or self.update_all_applicability
            else []
        )

        self.part_ids = list(dict.fromkeys([*saved_part_ids, *extra_existing_ids]))
        self.new_part_ids = list(dict.fromkeys(new_part_ids))
        parts = self._load_parts_by_ids()
        self.logger.info(
            'Найдено сохранённых товаров AutoTrade: %s, новых: %s',
            len(parts),
            len(self.new_part_ids),
        )
        return parts

    @flow(step=9)
    def flow_property_data_saturation(self, parts: list[ATPart]) -> list[AutoTradeItem]:
        """Загрузка характеристик из API"""

        if not self.update_all_properties:
            new_part_ids = set(getattr(self, 'new_part_ids', []))
            parts = [part for part in parts if part.id in new_part_ids]

        return AutoTradePropertyAPIETL.flow_data_saturation(self, parts)

    @flow(step=10)
    def flow_property_related_transformation(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Преобразование характеристик"""

        return AutoTradePropertyAPIETL.flow_related_transformation(self, items)

    @flow(step=11)
    def flow_save_properties(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение характеристик"""

        return AutoTradePropertyAPIETL.flow_save_properties(self, items)

    @flow(step=12)
    def flow_load_parts_for_applicability(self, items: list[AutoTradeItem]) -> list[ATPart]:
        """Получение товаров с применимостью"""

        parts = self._load_parts_by_ids(
            only_with_applicability=True,
            only_new=not self.update_all_applicability,
        )
        self.logger.info('Найдено товаров AutoTrade с применимостью: %s', len(parts))
        return parts

    @flow(step=13)
    def flow_applicability_data_saturation(self, parts: list[ATPart]) -> list[AutoTradeItem]:
        """Загрузка применимости из API"""

        return AutoTradeApplicabilityAPIETL.flow_data_saturation(self, parts)

    @flow(step=14)
    def flow_save_applicability_related_fields(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение справочников применимости"""

        return AutoTradeApplicabilityAPIETL.flow_save_related_fields(self, items)

    @flow(step=15)
    def flow_save_automobile(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение автомобилей"""

        return AutoTradeApplicabilityAPIETL.flow_save_automobile(self, items)

    @flow(step=16)
    def flow_save_applicability(self, items: list[AutoTradeItem]) -> list[AutoTradeItem]:
        """Сохранение применяемости к моделям"""

        return AutoTradeApplicabilityAPIETL.flow_save_applicability(self, items)

    @flow(step=17)
    def flow_load_parts_for_catalog(self, items: list[AutoTradeItem]) -> list[int]:
        """Получение товаров для публикации"""

        candidate_queryset = ATPart.objects.filter(id__in=self.part_ids)
        part_ids = list(get_publishable_parts_queryset().filter(id__in=self.part_ids).values_list('id', flat=True))
        candidate_count = candidate_queryset.count()
        skipped_count = candidate_count - len(part_ids)

        if skipped_count:
            self.logger.info(
                'К публикации AutoTrade подготовлено %s из %s товаров. Не готовы: без связи бренда каталога %s, '
                'без связи типа запчасти каталога %s, неактивные %s.',
                len(part_ids),
                candidate_count,
                candidate_queryset.filter(brand__brand__isnull=True).count(),
                candidate_queryset.filter(part_type__part_type__isnull=True).count(),
                candidate_queryset.filter(is_active=False).count(),
            )

        return part_ids

    @flow(step=18)
    def flow_publish_to_catalog(self, part_ids: list[int]) -> dict[str, int]:
        """Публикация товаров в каталог"""

        if not self.publish_to_catalog:
            self.logger.info('Публикация в каталог отключена флагом publish_to_catalog')
            return {'published': 0, 'skipped': len(part_ids)}

        def update_publish_progress(processed: int, total: int):
            if self.current_step and total:
                self.current_step.update_progress((processed / total) * 100)

        parts = get_publishable_parts_queryset().filter(id__in=part_ids)
        stats = publish_autotrade_parts(parts, progress_callback=update_publish_progress)
        self.logger.info(
            'Полная загрузка AutoTrade завершена: опубликовано %s, пропущено %s',
            stats.published,
            stats.skipped,
        )
        return asdict(stats)

    @flow(step=19)
    def flow_sync_analogues(self, stats: dict[str, int]) -> dict[str, int]:
        """Загрузка аналогов из API и синхронизация с каталогом"""

        parts_for_analogues = self._load_parts_by_ids()
        analogue_result = AutoTradeAnaloguesAPIETL.flow_data_saturation(self, parts_for_analogues)

        return {**stats, **analogue_result}


@register_etl
class AutoTradeAllProductsAPIUpdateETL(AutoTradeFullExcelETL):
    """Обновление всех активных товаров AutoTrade через API"""

    input_parameters = ()
    concurrency_key = 'supplier:autotrade'
    concurrency_timeout = 60 * 60 * 48

    @classmethod
    def serialize_run_parameters(cls, parameters: dict) -> dict:
        return parameters

    def start_with_parameters(self, **parameters):
        return self.start(**parameters)

    def start(self, *args, **kwargs):
        self.warehouse_id = None
        self.update_all_products = True
        self.update_all_properties = True
        self.update_all_applicability = True
        self.publish_to_catalog = True
        return self.run()

    @flow(step=1)
    def flow_load_excel(self, items) -> list[AutoTradeItem]:
        """Подготовка всех товаров БД для полного обновления через API"""

        warehouse_ids = list(ATWarehouse.objects.filter(is_active=True).values_list('id', flat=True))
        if not warehouse_ids:
            raise ValueError('Нет активных складов AutoTrade для обновления товаров')

        parts = ATPart.objects.filter(is_active=True).select_related('brand').order_by('id')
        return [
            {
                'warehouse_ids': warehouse_ids,
                'vendor_code': part.vendor_code,
                'brand': part.brand.name,
                'title': part.name,
            }
            for part in parts
        ]
