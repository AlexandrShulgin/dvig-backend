from typing import Any

from time import sleep
from uuid import uuid4
from decimal import Decimal, InvalidOperation
from pathlib import Path
from itertools import batched
from threading import Lock, local
from dataclasses import asdict
from urllib.parse import urlsplit
from collections.abc import Sized, Iterable
from concurrent.futures import as_completed, ThreadPoolExecutor

from django import forms
from django.db import transaction, close_old_connections
from django.utils import timezone
from django.db.models import Q
from django.utils.dateparse import parse_datetime
from django.core.files.storage import storages

import pandas as pd

from etl.wrapper import flow, ETLWrapper, ETLParameter
from etl.registry import register_etl
from suppliers.common.excel import open_excel_source

from .client import RosskoClient, ROSSKO_DEFAULT_AUTHORIZATION_DOMAIN
from .models import (
    RSMark,
    RSUnit,
    RSBrand,
    RSCross,
    RSModel,
    RSStock,
    RSCarType,
    RSProduct,
    RSWarehouse,
    RSMarketGroup,
    RSCharacteristic,
    RSCharacteristicKey,
)
from .session import get_rossko_browser_session
from .publisher import (
    publish_rossko_products,
    sync_linked_product_stocks,
    get_publishable_products_queryset,
)


ROSSKO_BULK_BATCH_SIZE = 1000
ROSSKO_REQUEST_DELAY_SECONDS = 0.8
ROSSKO_API_CONCURRENCY = 5
ROSSKO_API_BATCH_SIZE = 500
ROSSKO_CROSS_SECTIONS = (
    'originals',
    'repairKits',
    'crosses',
    'includedInAggregates',
    'aggregates',
    'pair',
    'kits',
    'includedInKits',
)


RosskoItem = dict[str, Any]


@register_etl
class RosskoWarehouseETL(ETLWrapper):
    """Обновление доступных локальных складов Rossko"""

    concurrency_key = 'supplier:rossko'
    input_parameters = (
        ETLParameter(
            name='authorization_domain',
            field_class=forms.URLField,
            label='Сайт филиала Rossko',
            required=False,
            field_kwargs={'initial': ROSSKO_DEFAULT_AUTHORIZATION_DOMAIN},
            help_text='Например, https://ekb.rossko.ru. Будут загружены локальные склады выбранного филиала.',
        ),
    )

    def start(self, *, authorization_domain=None, **kwargs):
        """Проверяет адрес филиала Rossko перед запуском загрузки складов"""

        self.authorization_domain = authorization_domain or ROSSKO_DEFAULT_AUTHORIZATION_DOMAIN
        url = urlsplit(self.authorization_domain)
        if (
            url.scheme != 'https'
            or not (url.hostname or '').endswith('.rossko.ru')
            or url.username
            or url.password
            or url.port
            or url.path not in ('', '/')
            or url.query
            or url.fragment
        ):
            raise ValueError('Укажите HTTPS-адрес филиала на домене rossko.ru')
        return self.run()

    @flow(step=1)
    def flow_load(self, items):
        """Получение доступных локальных складов через схему доставки Rossko"""

        with RosskoClient(authorization_domain=self.authorization_domain) as client:
            return client.delivery_schema()

    @flow(step=2)
    @transaction.atomic
    def flow_save(self, schema):
        """Проверяет весь ответ перед обновлением справочника, сохраняя ручные настройки складов"""

        locations = schema.get('localStocks')
        if not isinstance(locations, list) or not locations:
            raise ValueError('Rossko не вернул список локальных складов localStocks')
        name_limit = RSWarehouse._meta.get_field('name').max_length
        warehouses = {}
        for location in locations:
            if not isinstance(location, dict):
                raise ValueError('Rossko вернул некорректный склад')
            code, name = location.get('value'), location.get('name')
            if not isinstance(code, str) or not isinstance(name, str) or not code.strip() or not name.strip():
                raise ValueError('Rossko вернул склад без кода или названия')
            warehouse = RSWarehouse(code=code.strip(), name=name.strip())
            warehouse.full_clean(
                exclude=['name'] if len(warehouse.name) > name_limit else None,
                validate_unique=False,
                validate_constraints=False,
            )
            if warehouse.code in warehouses:
                raise ValueError(f'Rossko вернул повторный код склада: {warehouse.code}')
            warehouses[warehouse.code] = warehouse.name
        created = 0
        skipped = 0
        for code, name in warehouses.items():
            if len(name) > name_limit:
                skipped += 1
                self.logger.warning(
                    'Пропущен склад Rossko [%s], код %r, название %r: %s символов при лимите %s',
                    self.authorization_domain,
                    code,
                    name,
                    len(name),
                    name_limit,
                )
                continue
            _, is_created = RSWarehouse.objects.update_or_create(code=code, defaults={'name': name})
            created += is_created
        loaded = len(warehouses) - skipped
        if skipped:
            self.mark_partial(f'Пропущено складов с длинными названиями: {skipped}')
        self.logger.info('Загружено складов Rossko: %s, новых: %s, пропущено: %s', loaded, created, skipped)
        return {'loaded': loaded, 'created': created, 'skipped': skipped}


def read_rossko_excel(source, *, filename: str) -> pd.DataFrame:
    """Читает Excel напрямую или из ZIP с одним Excel-файлом"""

    with open_excel_source(source, filename=filename) as file:
        return pd.read_excel(file)


# Признак «карточка API ещё не загружалась»: в RSProduct нет отдельного флага
# (raw_card закомментирован), поэтому считаем карточку незагруженной, если пусты
# все поля, которые заполняются только из API (см. build_product_item_from_api).
# Excel эти поля не трогает (save_rossko_products с update_raw_excel=True).
MISSING_API_CARD_FILTER = (
    Q(unit__isnull=True)
    & Q(market_group__isnull=True)
    & Q(synthetic_groups=[])
    & Q(image_urls=[])
    & Q(characteristics=[])
    & Q(facts=[])
    & (Q(brand_catalog_link__isnull=True) | Q(brand_catalog_link=''))
    & (Q(yandex_link__isnull=True) | Q(yandex_link=''))
)


def normalize_text(value: Any) -> str | None:
    if value in (None, ''):
        return None

    if pd.isna(value):
        return None

    return str(value).strip() or None


def parse_decimal(value: Any, default: Decimal | None = Decimal(0)) -> Decimal | None:
    if value in (None, ''):
        return default

    if pd.isna(value):
        return default

    if isinstance(value, Decimal):
        return value

    prepared = str(value).strip().replace('\xa0', '').replace(' ', '').replace(',', '.')
    if not prepared:
        return default

    try:
        return Decimal(prepared)
    except InvalidOperation:
        return default


def parse_int(value: Any, default: int = 0) -> int:
    decimal_value = parse_decimal(value, default=None)
    if decimal_value is None:
        return default

    return int(decimal_value)


def parse_bool(value: Any) -> bool | None:
    if value in (None, ''):
        return None

    if pd.isna(value):
        return None

    if isinstance(value, bool):
        return value

    normalized = str(value).strip().lower()
    if normalized in {'1', 'true', 'yes', 'y', 'да', 'истина'}:
        return True
    if normalized in {'0', 'false', 'no', 'n', 'нет', 'ложь'}:
        return False

    return None


def skip_duplicate_guid_items(items: list[RosskoItem], logger) -> list[RosskoItem]:
    guid_counts: dict[str, int] = {}
    for item in items:
        if guid := normalize_text(item.get('guid')):
            guid_counts[guid] = guid_counts.get(guid, 0) + 1

    duplicate_guids = {guid for guid, count in guid_counts.items() if count > 1}
    if not duplicate_guids:
        return items

    logger.warning('Пропущено товаров Rossko с дублирующимся GUID в Excel: %s', len(duplicate_guids))
    return [item for item in items if normalize_text(item.get('guid')) not in duplicate_guids]


def parse_inventory_bucket(value: Any) -> int:
    """Разбирает «Наличие» Rossko в число.

    В Excel наличие приходит бакетом: точное число ('1'..'9'), диапазон ('10-100')
    или порог ('>100'). Возвращаем нижнюю границу — консервативную оценку остатка
    (обычный parse_decimal на '>100'/'10-100' молча давал 0).
    """
    text = normalize_text(value)
    if not text:
        return 0

    text = text.replace('\xa0', '').replace(' ', '')
    if '-' in text:  # диапазон '10-100' -> 10
        return parse_int(text.split('-', 1)[0], default=0)

    return parse_int(text.lstrip('><=≥≤~'), default=0)  # '>100' -> 100


def parse_api_datetime(value: Any):
    text = normalize_text(value)
    if not text:
        return None

    parsed = parse_datetime(text)
    if parsed is None:
        return None

    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed)

    return parsed


def make_json_safe(value: Any) -> Any:
    if value in (None, ''):
        return None

    if isinstance(value, dict):
        return {str(key): make_json_safe(item) for key, item in value.items()}

    if isinstance(value, list | tuple | set):
        return [make_json_safe(item) for item in value]

    if pd.isna(value):
        return None

    if isinstance(value, Decimal):
        return str(value)

    if hasattr(value, 'isoformat'):
        return value.isoformat()

    return value


def get_row_value(row, *columns: str) -> Any:
    for column in columns:
        if column in row:
            return row[column]

    return None


def build_excel_item(row) -> RosskoItem | None:
    guid = normalize_text(get_row_value(row, 'Номенклатура'))
    brand_name = normalize_text(get_row_value(row, 'Бренд'))
    article = normalize_text(get_row_value(row, 'Артикул'))

    if not all((guid, brand_name, article)):
        return None

    return {
        'guid': guid,
        'brand_name': brand_name,
        'article': article,
        'name': normalize_text(get_row_value(row, 'Описание')) or article,
        'description': normalize_text(get_row_value(row, 'Описание')),
        'weight_volume': normalize_text(get_row_value(row, 'Вес/Объем', 'Вес/Объём')),
        'shipment_multiplicity': parse_int(get_row_value(row, 'Кратность отгрузки'), default=1) or 1,
        'price': parse_decimal(get_row_value(row, 'Цена, руб.'), default=None),
        'base_price': parse_decimal(get_row_value(row, 'Базовая цена, руб.'), default=None),
        'inventory': parse_inventory_bucket(get_row_value(row, 'Наличие')),
        'delivery_interval': parse_int(get_row_value(row, 'Срок поставки, дн.'), default=0) or None,
        'catalog_number': normalize_text(get_row_value(row, 'Каталожный номер')),
        'oem_number': normalize_text(get_row_value(row, 'OEM Номер', 'OEМ Номер')),
        'applicability': normalize_text(get_row_value(row, 'Применимость')),
        'eac_certificate_number': normalize_text(get_row_value(row, 'Номер сертификата ЕАС')),
        'fgis_link': normalize_text(get_row_value(row, 'Ссылка ФГИС')),
        'vendor_code': normalize_text(get_row_value(row, 'Вендор-код')),
        'tnved': normalize_text(get_row_value(row, 'ТНВЭД', 'ТН ВЭД')),
        'okpd2': normalize_text(get_row_value(row, 'ОКПД 2')),
        'connected_to_chestny_znak': parse_bool(get_row_value(row, 'Подключен к ЧЗ')),
    }


def chunked(items: list[Any], size: int) -> list[list[Any]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def collect_urls(value: Any) -> list[str]:
    if not value:
        return []

    if isinstance(value, str):
        return [value]

    if isinstance(value, dict):
        return list(dict.fromkeys(str(url) for url in value.values() if url))

    return list(dict.fromkeys(str(url) for url in value if url))


def ensure_rossko_brands(items: list[RosskoItem]) -> dict[str, RSBrand]:
    brand_names = sorted({brand for item in items if (brand := normalize_text(item.get('brand_name')))})
    if not brand_names:
        return {}

    existing_names = set(RSBrand.objects.filter(name__in=brand_names).values_list('name', flat=True))
    missing_brands = [RSBrand(name=name) for name in brand_names if name not in existing_names]
    if missing_brands:
        RSBrand.objects.bulk_create(missing_brands, ignore_conflicts=True, batch_size=ROSSKO_BULK_BATCH_SIZE)

    return RSBrand.objects.filter(name__in=brand_names).get_map('name')


# BaseSupplierUnit.name ограничен 8 символами — ключ единиц режем одинаково при ensure и lookup.
ROSSKO_UNIT_NAME_MAX = 8


def unit_key(value: Any) -> str | None:
    name = normalize_text(value)
    return name[:ROSSKO_UNIT_NAME_MAX] if name else None


def ensure_rossko_units(items: list[RosskoItem]) -> dict[str, RSUnit]:
    names = sorted({key for item in items if (key := unit_key(item.get('unit')))})
    if not names:
        return {}

    existing_names = set(RSUnit.objects.filter(name__in=names).values_list('name', flat=True))
    missing = [RSUnit(name=name) for name in names if name not in existing_names]
    if missing:
        RSUnit.objects.bulk_create(missing, ignore_conflicts=True, batch_size=ROSSKO_BULK_BATCH_SIZE)

    return RSUnit.objects.filter(name__in=names).get_map('name')


def ensure_rossko_market_groups(items: list[RosskoItem]) -> dict[str, RSMarketGroup]:
    """Апсертит типы запчастей Rossko по стабильному внешнему id (marketGroupId)"""

    groups: dict[str, str] = {}
    for item in items:
        external_id = normalize_text(item.get('market_group_id'))
        name = normalize_text(item.get('market_group_name'))
        if external_id and name:
            groups[external_id] = name[:64]

    if not groups:
        return {}

    existing_ids = set(RSMarketGroup.objects.filter(external_id__in=groups).values_list('external_id', flat=True))
    missing = [
        RSMarketGroup(external_id=external_id, name=name)
        for external_id, name in groups.items()
        if external_id not in existing_ids
    ]
    if missing:
        RSMarketGroup.objects.bulk_create(missing, ignore_conflicts=True, batch_size=ROSSKO_BULK_BATCH_SIZE)

    return RSMarketGroup.objects.filter(external_id__in=groups).get_map('external_id')


def build_product_from_item(
    item: RosskoItem,
    brand_by_name: dict[str, RSBrand],
    unit_by_name: dict[str, RSUnit] | None = None,
    market_group_by_external_id: dict[str, RSMarketGroup] | None = None,
) -> RSProduct | None:
    guid = normalize_text(item.get('guid'))
    brand_name = normalize_text(item.get('brand_name'))
    article = normalize_text(item.get('article') or item.get('part_number'))
    name = normalize_text(item.get('name') or item.get('goods_name') or article)

    if not all((guid, brand_name, article, name)):
        return None

    brand = brand_by_name.get(brand_name)
    if brand is None:
        return None

    unit = (unit_by_name or {}).get(unit_key(item.get('unit')))
    market_group = (market_group_by_external_id or {}).get(normalize_text(item.get('market_group_id')))

    return RSProduct(
        guid=guid,
        brand_id=brand.id,
        unit_id=unit.id if unit else None,
        market_group_id=market_group.id if market_group else None,
        article=article,
        name=name,
        catalog_number=normalize_text(item.get('catalog_number')),
        oem_number=normalize_text(item.get('oem_number')),
        vendor_code=normalize_text(item.get('vendor_code')),
        applicability=normalize_text(item.get('applicability')),
        eac_certificate_number=normalize_text(item.get('eac_certificate_number')),
        fgis_link=normalize_text(item.get('fgis_link')),
        description=normalize_text(item.get('description')),
        weight_volume=normalize_text(item.get('weight_volume')),
        shipment_multiplicity=parse_int(item.get('shipment_multiplicity'), default=1) or 1,
        synthetic_groups=item.get('synthetic_groups') or [],
        has_images=bool(item.get('has_images')),
        has_cars_applicability=bool(item.get('has_cars_applicability')),
        is_original=bool(item.get('is_original')),
        price_calculated=bool(item.get('price_calculated')),
        image_urls=collect_urls(item.get('image_urls')),
        characteristics=item.get('characteristics') or [],
        facts=item.get('facts') or [],
        brand_catalog_link=normalize_text(item.get('brand_catalog_link')),
        yandex_link=normalize_text(item.get('yandex_link')),
        tnved=normalize_text(item.get('tnved')),
        okpd2=normalize_text(item.get('okpd2')),
        is_honest_mark=item.get('connected_to_chestny_znak'),
    )


def save_rossko_products(
    items: list[RosskoItem],
    logger,
    *,
    update_raw_card: bool = False,
    update_raw_excel: bool = False,
) -> None:
    """Сохраняет товары Rossko"""

    # Дедуп по guid: в одном фиде Rossko встречаются дубли guid, а
    # bulk_create(update_conflicts, unique_fields=['guid']) падает в Postgres,
    # если один и тот же conflict-target попадает в батч дважды.
    deduped: dict[str, RosskoItem] = {}
    for item in items:
        guid = normalize_text(item.get('guid'))
        if guid:
            deduped[guid] = item
    items = list(deduped.values())

    brand_by_name = ensure_rossko_brands(items)
    unit_by_name = ensure_rossko_units(items)
    market_group_by_external_id = ensure_rossko_market_groups(items)
    products = []
    skipped_count = 0

    for item in items:
        product = build_product_from_item(item, brand_by_name, unit_by_name, market_group_by_external_id)
        if product is None:
            skipped_count += 1
            continue

        products.append(product)

    update_fields = [
        'brand',
        'article',
        'name',
        'description',
        'updated_at',
    ]

    if update_raw_excel:
        existing_applicability = dict(
            RSProduct.objects.filter(guid__in=[product.guid for product in products])
            .exclude(applicability__isnull=True)
            .exclude(applicability='')
            .values_list('guid', 'applicability')
        )
        for product in products:
            if not product.applicability:
                product.applicability = existing_applicability.get(product.guid)
        update_fields.extend(
            [
                'catalog_number',
                'oem_number',
                'vendor_code',
                'applicability',
                'eac_certificate_number',
                'fgis_link',
                'weight_volume',
                'shipment_multiplicity',
                'tnved',
                'okpd2',
                'is_honest_mark',
            ]
        )

    if update_raw_card or not update_raw_excel:
        update_fields.extend(
            [
                'unit',
                'market_group',
                'synthetic_groups',
                'has_images',
                'has_cars_applicability',
                'is_original',
                'price_calculated',
                'image_urls',
                'characteristics',
                'facts',
                'brand_catalog_link',
                'yandex_link',
            ]
        )

    if products:
        RSProduct.objects.bulk_create(
            products,
            batch_size=ROSSKO_BULK_BATCH_SIZE,
            update_conflicts=True,
            unique_fields=['guid'],
            update_fields=update_fields,
        )

    logger.debug('Сохранено товаров Rossko: %s, пропущено: %s', len(products), skipped_count)


def build_product_item_from_api(data: dict[str, Any], *, raw_card: dict[str, Any] | None = None) -> RosskoItem | None:
    guid = normalize_text(data.get('guid') or data.get('goodsCode'))
    brand_name = normalize_text(data.get('brandName'))
    article = normalize_text(data.get('partNumber') or data.get('article'))

    if not all((guid, brand_name, article)):
        return None

    return {
        'guid': guid,
        'brand_name': brand_name,
        'article': article,
        'name': normalize_text(data.get('goodsName')) or article,
        'description': normalize_text(data.get('goodsName')),
        'unit': normalize_text(data.get('unit')),
        'market_group_id': parse_int(data.get('marketGroupId')) or None,
        'market_group_name': normalize_text(data.get('marketGroupName')),
        'synthetic_groups': data.get('syntheticGroups') or [],
        'has_images': bool(data.get('hasImages')),
        'has_cars_applicability': bool(data.get('hasCarsApplicability')),
        'is_original': bool(data.get('isOriginal')),
        'price_calculated': bool(data.get('priceCalculated')),
        'image_urls': collect_urls(data.get('images')),
        'characteristics': data.get('characteristics') or [],
        'facts': data.get('facts') or [],
        'brand_catalog_link': normalize_text(data.get('brandCatalogLink')),
        'yandex_link': normalize_text(data.get('yandexLink')),
        'raw_card': raw_card or {},
    }


def get_existing_rossko_warehouses(stock_items: list[dict[str, Any]]) -> dict[str, RSWarehouse]:
    """Возвращает только вручную заведённые активные склады Rossko из stock_items"""

    codes = set()
    for stock in stock_items:
        cart_item = stock.get('cartItemDto') or {}
        code = normalize_text(stock.get('code') or cart_item.get('stock_id'))
        if code:
            codes.add(code)

    return RSWarehouse.objects.filter(code__in=codes, is_active=True).get_map('code')


def build_stock_from_api(product: RSProduct, stock: dict[str, Any], warehouse_by_code: dict[str, RSWarehouse]):
    cart_item = stock.get('cartItemDto') or {}
    code = normalize_text(stock.get('code') or cart_item.get('stock_id'))
    warehouse = warehouse_by_code.get(code)
    base_price = parse_decimal(stock.get('basePrice') or cart_item.get('price'), default=None)

    if warehouse is None or base_price is None:
        return None

    timings = stock.get('tariffDeliveryTimingWithTimezone') or {}
    return RSStock(
        product_id=product.id,
        warehouse_id=warehouse.id,
        base_price=base_price,
        original_price=parse_decimal(stock.get('originalPrice'), default=None),
        parterra_price=parse_decimal(cart_item.get('parterra_price'), default=None),
        inventory=parse_decimal(stock.get('inventory') or cart_item.get('limit'), default=Decimal(0)),
        delivery_interval=parse_int(stock.get('deliveryInterval') or cart_item.get('delivery_time'), default=0),
        shipment_multiplicity=parse_int(stock.get('shipmentMultiplicity') or cart_item.get('multiple_shipments'), 1)
        or 1,
        is_broken=bool(stock.get('isBroken')),
        is_approximate_delivery_interval=bool(stock.get('isApproximateDeliveryInterval')),
        is_avia=bool(stock.get('isAvia') or cart_item.get('is_avia')),
        is_local_delivery=bool(stock.get('isLocalDelivery') or cart_item.get('isLocalStock')),
        is_main=bool(stock.get('isMain') or cart_item.get('isMainStock')),
        show_like_rossko=bool(stock.get('showLikeRossko')),
        tariff_delivery_start=parse_api_datetime(timings.get('start')),
        tariff_delivery_end=parse_api_datetime(timings.get('end')),
    )


def save_api_stocks(product: RSProduct, stock_items: list[dict[str, Any]], logger) -> dict[str, int]:
    warehouse_by_code = get_existing_rossko_warehouses(stock_items)
    stocks = []
    skipped_count = 0

    for stock_item in stock_items:
        stock = build_stock_from_api(product, stock_item, warehouse_by_code)
        if stock is None:
            skipped_count += 1
            continue

        stocks.append(stock)

    if stocks:
        RSStock.objects.bulk_create(
            stocks,
            batch_size=ROSSKO_BULK_BATCH_SIZE,
            update_conflicts=True,
            unique_fields=['product', 'warehouse'],
            update_fields=[
                # Цена Excel приоритетна: API используется только для обогащения уже загруженного остатка.
                'original_price',
                'parterra_price',
                'inventory',
                'delivery_interval',
                'shipment_multiplicity',
                'is_broken',
                'is_approximate_delivery_interval',
                'is_avia',
                'is_local_delivery',
                'is_main',
                'show_like_rossko',
                'tariff_delivery_start',
                'tariff_delivery_end',
                'updated_at',
            ],
        )

    logger.debug('Сохранено остатков Rossko из API для %s: %s, пропущено: %s', product, len(stocks), skipped_count)
    return {'saved': len(stocks), 'skipped': skipped_count}


def save_excel_stocks(items: list[RosskoItem], warehouse_id: int, logger) -> dict[str, int]:
    product_id_by_guid = dict(
        RSProduct.objects.filter(guid__in={item['guid'] for item in items if item.get('guid')})
        .values_list('guid', 'id')
        .iterator(chunk_size=ROSSKO_BULK_BATCH_SIZE)
    )
    skipped_count = 0
    saved_count = 0

    with transaction.atomic():
        for item_batch in chunked(items, ROSSKO_BULK_BATCH_SIZE):
            stocks = []
            for item in item_batch:
                product_id = product_id_by_guid.get(item.get('guid'))
                price = parse_decimal(item.get('price'), default=None)
                if product_id is None or price is None:
                    skipped_count += 1
                    continue

                stocks.append(
                    RSStock(
                        product_id=product_id,
                        warehouse_id=warehouse_id,
                        base_price=price,
                        original_price=parse_decimal(item.get('base_price'), default=None),
                        inventory=int(item.get('inventory') or 0),
                        delivery_interval=parse_int(item.get('delivery_interval'), default=0),
                        shipment_multiplicity=parse_int(item.get('shipment_multiplicity'), default=1) or 1,
                    )
                )

            if stocks:
                RSStock.objects.bulk_create(
                    stocks,
                    batch_size=ROSSKO_BULK_BATCH_SIZE,
                    update_conflicts=True,
                    unique_fields=['product', 'warehouse'],
                    update_fields=[
                        'base_price',
                        'original_price',
                        'inventory',
                        'delivery_interval',
                        'shipment_multiplicity',
                        'updated_at',
                    ],
                )
                saved_count += len(stocks)

    logger.info('Сохранено остатков Rossko из Excel: %s, пропущено: %s', saved_count, skipped_count)
    return {'saved': saved_count, 'skipped': skipped_count}


def deactivate_missing_excel_stocks(warehouse_id: int, cutoff, logger, *, excluded_guids=()) -> int:
    """Обнуляет остатки склада по позициям, пропавшим из полного Excel-фида.

    save_excel_stocks апсертит каждую строку фида (updated_at >= cutoff), поэтому
    строки с updated_at < cutoff в фид не попали — их остаток обнуляется, чтобы
    каталог не продавал фантомные позиции. Применять только к полному фиду.
    """
    deactivated = (
        RSStock.objects.filter(
            warehouse_id=warehouse_id,
            inventory__gt=0,
            updated_at__lt=cutoff,
        )
        .exclude(product__guid__in=excluded_guids)
        .update(inventory=0, updated_at=timezone.now())
    )

    if deactivated:
        logger.info('Обнулено остатков Rossko, пропавших из фида: %s', deactivated)
    return deactivated


# Ключи, под которыми Rossko отдаёт имя и значение характеристики в карточке.
CHARACTERISTIC_NAME_KEYS = ('name', 'title', 'key', 'caption', 'paramName', 'propertyName')
CHARACTERISTIC_VALUE_KEYS = ('value', 'val', 'paramValue', 'propertyValue')


def _get_first_value(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        value = data.get(key)
        if value not in (None, ''):
            return value

    return None


def extract_characteristics(raw: Any) -> list[tuple[str, str]]:
    """Достаёт пары (название, значение) из characteristics[] карточки Rossko"""

    if not isinstance(raw, list):
        return []

    pairs: list[tuple[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = normalize_text(_get_first_value(entry, CHARACTERISTIC_NAME_KEYS))
        value = normalize_text(_get_first_value(entry, CHARACTERISTIC_VALUE_KEYS))
        if name and value:
            pairs.append((name[:128], value))

    return pairs


def ensure_rossko_characteristic_keys(names: list[str]) -> dict[str, RSCharacteristicKey]:
    unique_names = sorted({name[:128] for name in names if name})
    if not unique_names:
        return {}

    existing_names = set(RSCharacteristicKey.objects.filter(name__in=unique_names).values_list('name', flat=True))
    missing = [RSCharacteristicKey(name=name) for name in unique_names if name not in existing_names]
    if missing:
        RSCharacteristicKey.objects.bulk_create(missing, ignore_conflicts=True, batch_size=ROSSKO_BULK_BATCH_SIZE)

    return RSCharacteristicKey.objects.filter(name__in=unique_names).get_map('name')


def save_rossko_characteristics(product: RSProduct, raw_characteristics: Any, logger) -> int:
    """Синхронизирует characteristics[] карточки со строками RSCharacteristic.

    Сравнение с текущим состоянием: новые создаются, изменённые обновляются,
    пропавшие из карточки удаляются. Неизменённые строки не трогаются.
    """
    # Поле отсутствует/не список — не считаем это «характеристик нет», ничего не трогаем
    # (защита от сбойного/усечённого ответа API). Пустой список — валидное «нет характеристик».
    if not isinstance(raw_characteristics, list):
        return 0

    pairs = extract_characteristics(raw_characteristics)

    # Одному товару — одно значение на тип характеристики (unique product+key): берём последнее.
    value_by_name: dict[str, str] = dict(pairs)
    key_by_name = ensure_rossko_characteristic_keys(list(value_by_name)) if value_by_name else {}
    desired_by_key_id: dict[int, str] = {
        key.id: value for name, value in value_by_name.items() if (key := key_by_name.get(name))
    }

    existing_by_key_id = {row.key_id: row for row in RSCharacteristic.objects.filter(product_id=product.id)}

    now = timezone.now()
    to_create: list[RSCharacteristic] = []
    to_update: list[RSCharacteristic] = []
    for key_id, value in desired_by_key_id.items():
        row = existing_by_key_id.get(key_id)
        if row is None:
            to_create.append(RSCharacteristic(product_id=product.id, key_id=key_id, value=value))
        elif row.value != value:
            row.value, row.updated_at = value, now
            to_update.append(row)

    stale_ids = [row.id for key_id, row in existing_by_key_id.items() if key_id not in desired_by_key_id]

    with transaction.atomic():
        if to_create:
            RSCharacteristic.objects.bulk_create(
                to_create,
                batch_size=ROSSKO_BULK_BATCH_SIZE,
                ignore_conflicts=True,
            )
        if to_update:
            RSCharacteristic.objects.bulk_update(
                to_update,
                fields=['value', 'updated_at'],
                batch_size=ROSSKO_BULK_BATCH_SIZE,
            )
        if stale_ids:
            RSCharacteristic.objects.filter(id__in=stale_ids).delete()

    changed_count = len(to_create) + len(to_update)
    if changed_count or stale_ids:
        logger.debug(
            'Характеристики Rossko %s: создано %s, обновлено %s, удалено %s',
            product,
            len(to_create),
            len(to_update),
            len(stale_ids),
        )
    return changed_count


def parse_car_type_date(value: Any):
    """beginDate ('2018-12-01T00:00:00Z') → date | None"""

    text = normalize_text(value)
    if not text:
        return None

    parsed = parse_datetime(text)
    if parsed is not None:
        return parsed.date()

    try:
        from datetime import date

        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def extract_car_types(raw: Any) -> list[tuple[str, str, Any, list[str]]]:
    """Разбирает ответ CarTypes в список (марка, модель, дата_начала, [двигатели])"""

    if not isinstance(raw, list):
        return []

    result: list[tuple[str, str, Any, list[str]]] = []
    for mark_entry in raw:
        if not isinstance(mark_entry, dict):
            continue
        mark_name = normalize_text(mark_entry.get('name'))
        if not mark_name:
            continue

        for model_entry in mark_entry.get('carModels') or []:
            if not isinstance(model_entry, dict):
                continue
            model_name = normalize_text(model_entry.get('name'))
            if not model_name:
                continue

            begin_date = parse_car_type_date(model_entry.get('beginDate'))
            engines = [text for engine in (model_entry.get('engines') or []) if (text := normalize_text(engine))]
            result.append((mark_name[:64], model_name[:64], begin_date, engines))

    return result


def ensure_rossko_marks(names: list[str]) -> dict[str, RSMark]:
    unique_names = sorted({name[:64] for name in names if name})
    if not unique_names:
        return {}

    existing_names = set(RSMark.objects.filter(name__in=unique_names).values_list('name', flat=True))
    missing = [RSMark(name=name) for name in unique_names if name not in existing_names]
    if missing:
        RSMark.objects.bulk_create(missing, ignore_conflicts=True, batch_size=ROSSKO_BULK_BATCH_SIZE)

    return RSMark.objects.filter(name__in=unique_names).get_map('name')


def ensure_rossko_models(
    model_pairs: set[tuple[str, str]],
    mark_by_name: dict[str, RSMark],
) -> dict[tuple[str, str], RSModel]:
    """(марка, модель) → RSModel; создаёт недостающие модели"""

    wanted: dict[tuple[int, str], str] = {}  # (mark_id, model_name) → mark_name
    for mark_name, model_name in model_pairs:
        mark = mark_by_name.get(mark_name)
        if mark:
            wanted[(mark.id, model_name)] = mark_name

    if not wanted:
        return {}

    mark_ids = {mark_id for mark_id, _ in wanted}
    model_names = {name for _, name in wanted}
    existing = {(m.mark_id, m.name): m for m in RSModel.objects.filter(mark_id__in=mark_ids, name__in=model_names)}
    missing = [RSModel(mark_id=mark_id, name=name) for (mark_id, name) in wanted if (mark_id, name) not in existing]
    if missing:
        RSModel.objects.bulk_create(missing, ignore_conflicts=True, batch_size=ROSSKO_BULK_BATCH_SIZE)

    all_models = {(m.mark_id, m.name): m for m in RSModel.objects.filter(mark_id__in=mark_ids, name__in=model_names)}
    result: dict[tuple[str, str], RSModel] = {}
    for (mark_id, model_name), mark_name in wanted.items():
        if model := all_models.get((mark_id, model_name)):
            result[(mark_name, model_name)] = model

    return result


def save_rossko_car_types(product: RSProduct, raw: Any, logger) -> int:
    """Нормализует Product/CarTypes в RSMark/RSModel/RSCarType (полная замена для товара)"""

    entries = extract_car_types(raw)
    if not entries:
        RSCarType.objects.filter(product_id=product.id).delete()
        return 0

    mark_by_name = ensure_rossko_marks([mark_name for mark_name, _, _, _ in entries])
    model_by_key = ensure_rossko_models(
        {(mark_name, model_name) for mark_name, model_name, _, _ in entries},
        mark_by_name,
    )

    rows: list[RSCarType] = []
    seen: set[tuple[int, Any]] = set()
    for mark_name, model_name, begin_date, engines in entries:
        model = model_by_key.get((mark_name, model_name))
        if model is None:
            continue
        key = (model.id, begin_date)
        if key in seen:
            continue
        seen.add(key)
        rows.append(RSCarType(product_id=product.id, model_id=model.id, begin_date=begin_date, engines=engines))

    with transaction.atomic():
        RSCarType.objects.filter(product_id=product.id).delete()
        if rows:
            RSCarType.objects.bulk_create(rows, batch_size=ROSSKO_BULK_BATCH_SIZE)

    logger.debug('Сохранено применимостей Rossko для %s: %s', product, len(rows))
    return len(rows)


def save_product_card(card: dict[str, Any], logger) -> RSProduct | None:
    main_part = card.get('mainPart')
    if not isinstance(main_part, dict):
        return None

    item = build_product_item_from_api(main_part, raw_card=card)
    if item is None:
        return None

    save_rossko_products([item], logger, update_raw_card=True)
    product = RSProduct.objects.select_related('brand').get(guid=item['guid'])

    save_api_stocks(product, main_part.get('stocks') or [], logger)
    save_rossko_characteristics(product, item.get('characteristics'), logger)
    return product


def save_crosses_response(source_product: RSProduct, response: dict[str, Any], logger) -> dict[str, int]:
    source_product.raw_crosses = make_json_safe(response) or {}
    source_product.save(update_fields=['raw_crosses', 'updated_at'])

    cross_items = []
    for section in ROSSKO_CROSS_SECTIONS:
        for cross_data in response.get(section) or []:
            if not isinstance(cross_data, dict):
                continue

            item = build_product_item_from_api(cross_data)
            if item is None:
                continue

            item['section'] = section
            item['cross_type'] = normalize_text(cross_data.get('crossType')) or ''
            item['pair_guid'] = normalize_text(cross_data.get('pairGuid'))
            item['with_remark'] = bool(cross_data.get('withRemark'))
            item['is_pair'] = bool(cross_data.get('isPair'))
            item['is_tuning'] = bool(cross_data.get('isTuning'))
            item['is_original'] = bool(cross_data.get('isOriginal'))
            item['raw_cross'] = make_json_safe(cross_data) or {}
            item['stocks'] = cross_data.get('stocks') or []
            cross_items.append(item)

    # product_by_guid = save_rossko_products(cross_items, logger)  # В таком случае сохраняются и кросы
    product_by_guid = (
        RSProduct.objects.filter(guid__in={item['guid'] for item in cross_items})
        .select_related('brand')
        .only('id', 'guid', 'article', 'brand__name')
        .get_map('guid')
    )
    crosses = []
    skipped_count = 0

    for item in cross_items:
        product = product_by_guid.get(item['guid'])
        if product is None:
            skipped_count += 1
            continue

        crosses.append(
            RSCross(
                source_product_id=source_product.id,
                product_id=product.id,
                section=item['section'],
                cross_type=item.get('cross_type'),
                pair_guid=item.get('pair_guid'),
                with_remark=bool(item.get('with_remark')),
                is_pair=bool(item.get('is_pair')),
                is_tuning=bool(item.get('is_tuning')),
                is_original=bool(item.get('is_original')),
                raw_data=item.get('raw_cross') or {},
            )
        )
        save_api_stocks(product, item.get('stocks') or [], logger)

    if crosses:
        RSCross.objects.bulk_create(
            crosses,
            batch_size=ROSSKO_BULK_BATCH_SIZE,
            update_conflicts=True,
            unique_fields=['source_product', 'product', 'section', 'cross_type'],
            update_fields=[
                'pair_guid',
                'with_remark',
                'is_pair',
                'is_tuning',
                'is_original',
                'raw_data',
                'updated_at',
            ],
        )

    logger.debug('Сохранено кроссов Rossko для %s: %s, пропущено: %s', source_product, len(crosses), skipped_count)
    return {'saved': len(crosses), 'skipped': skipped_count}


class RosskoExcelBaseETL(ETLWrapper):
    """Базовая ETL для обработки Excel Rossko"""

    file_path: str | None = None
    file_storage_name: str | None = None
    warehouse_id: int | None = None
    concurrency_key = 'supplier:rossko'

    input_parameters = (
        ETLParameter(
            name='file',
            field_class=forms.FileField,
            label='Excel файл',
            help_text=(
                'Файл Rossko. Обязательные колонки: Номенклатура, Бренд, Артикул. '
                'Применимость, номер сертификата ЕАС и ссылка ФГИС сохраняются при наличии.'
            ),
        ),
        ETLParameter(
            name='warehouse',
            field_class=forms.ModelChoiceField,
            label='Склад',
            help_text='Склад Rossko, для которого будут загружены остатки и цены из Excel.',
            field_kwargs={
                'queryset': RSWarehouse.objects.filter(is_active=True).order_by('name'),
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
    def serialize_run_parameters(cls, parameters: dict[str, Any]) -> dict[str, Any]:
        uploaded_file = parameters['file']
        warehouse = parameters['warehouse']
        suffix = Path(uploaded_file.name).suffix or '.xlsx'
        storage_name = storages['private'].save(name=f'etl/rossko/{uuid4().hex}{suffix}', content=uploaded_file)

        result = {
            'file_storage_name': storage_name,
            'warehouse_id': warehouse.pk,
        }
        if 'load_api_details' in parameters:
            result['load_api_details'] = bool(parameters['load_api_details'])

        return result

    @classmethod
    def cleanup_serialized_run_parameters(cls, parameters: dict[str, Any]):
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

    def read_excel(self) -> list[RosskoItem]:
        """Читает Excel-файл Rossko и нормализует строки в словари"""

        if not self.file_path and not self.file_storage_name:
            raise ValueError('file_path or file_storage_name is required')

        if self.file_path:
            df = read_rossko_excel(self.file_path, filename=self.file_path)
        else:
            with storages['private'].open(self.file_storage_name, mode='rb') as file:
                df = read_rossko_excel(file, filename=self.file_storage_name)

        required = {'Номенклатура', 'Бренд', 'Артикул', 'Цена, руб.', 'Наличие'}
        missing_columns = required - set(df.columns)
        if missing_columns:
            raise ValueError(f'Прайс Rossko отклонён до применения: отсутствуют колонки {sorted(missing_columns)}')
        items = []
        invalid = []
        skipped = []
        self.skipped_excel_guids = set()
        for position, (_, row) in enumerate(df.iterrows(), start=2):
            if not any(normalize_text(value) for value in row):
                continue
            item = build_excel_item(row)
            if item is None:
                skipped.append(position)
                guid = normalize_text(get_row_value(row, 'Номенклатура'))
                if guid:
                    self.skipped_excel_guids.add(guid)
                continue
            price = item['price']
            if price is None or not price.is_finite() or price < 0:
                invalid.append((position, 'некорректная закупочная цена'))
                self.skipped_excel_guids.add(item['guid'])
                continue
            items.append(item)

        self.logger.info(
            'Проверка прайса Rossko: строк %s, принято %s, отклонено %s',
            len(df),
            len(items),
            len(invalid) + len(skipped),
        )
        if invalid:
            details = '; '.join(f'строка {row}: {reason}' for row, reason in invalid[:20])
            self.logger.warning('Пропущено строк Rossko с некорректной закупочной ценой: %s. %s', len(invalid), details)

        accepted = skip_duplicate_guid_items(items, self.logger)
        if len(accepted) != len(items):
            accepted_guids = {item['guid'] for item in accepted}
            self.skipped_excel_guids.update(item['guid'] for item in items if item['guid'] not in accepted_guids)
            self.logger.warning('Пропущено строк Rossko с повторяющимися GUID: %s', len(items) - len(accepted))
        if not accepted:
            raise ValueError('Прайс Rossko отклонён до применения: нет корректных строк')
        if skipped:
            self.logger.warning(
                f'Пропущено строк Rossko с пустой номенклатурой, брендом или артикулом: {len(skipped)}; '
                f'первые 20 номеров строк: {skipped[:20]}'
            )
        return accepted


@register_etl
class RosskoExcelETL(RosskoExcelBaseETL):
    """Загрузка товаров Rossko из Excel"""

    request_delay = ROSSKO_REQUEST_DELAY_SECONDS
    load_api_details: bool = True
    product_ids: list[int]
    input_parameters = (
        *RosskoExcelBaseETL.input_parameters,
        ETLParameter(
            name='load_api_details',
            field_class=forms.BooleanField,
            label='Загрузить карточки и кроссы через API',
            help_text=(
                'Если выключено, ETL сохранит данные Excel и остатки выбранного склада, '
                'а карточки и кроссы через API загрузит только для товаров, '
                'у которых карточка ещё ни разу не загружалась.'
            ),
            field_kwargs={'required': False, 'initial': True},
        ),
    )

    def start(self, *args, **kwargs):
        self.file_path = kwargs.get('file_path')
        self.file_storage_name = kwargs.get('file_storage_name')
        self.warehouse_id = int(kwargs['warehouse_id'])
        self.load_api_details = kwargs.get('load_api_details', True)
        return self.run()

    def start_with_parameters(self, **parameters):
        if 'file' in parameters:
            parameters = self.serialize_run_parameters(parameters)
            try:
                return self.start(
                    file_storage_name=parameters.get('file_storage_name'),
                    warehouse_id=parameters['warehouse_id'],
                    load_api_details=parameters.get('load_api_details', True),
                )
            finally:
                self.cleanup_serialized_run_parameters(parameters)

        return self.start(
            file_storage_name=parameters.get('file_storage_name'),
            warehouse_id=parameters['warehouse_id'],
            load_api_details=parameters.get('load_api_details', True),
        )

    @flow(step=1)
    def flow_load_excel(self, items) -> list[RosskoItem]:
        """Загрузка товаров из Excel файла"""

        return self.read_excel()

    @flow(step=2)
    def flow_save_products(self, items: list[RosskoItem]) -> list[RosskoItem]:
        """Сохранение товаров"""

        save_rossko_products(items, self.logger, update_raw_excel=True)
        self.product_ids = list(
            RSProduct.objects.filter(guid__in={item['guid'] for item in items if item.get('guid')}).values_list(
                'id', flat=True
            )
        )
        return items

    @flow(step=3)
    def flow_save_stocks(self, items: list[RosskoItem]) -> list[RosskoItem]:
        """Сохранение цен и остатков из Excel"""

        if self.warehouse_id is None:
            raise ValueError('warehouse_id is required')

        cutoff = timezone.now()
        result = save_excel_stocks(items, self.warehouse_id, self.logger)
        # Фид полный: позиции, не пришедшие в файле, на складе закончились.
        # Пустой/битый файл (ничего не сохранено) склад не обнуляет.
        if result['saved']:
            deactivate_missing_excel_stocks(
                self.warehouse_id,
                cutoff,
                self.logger,
                excluded_guids=getattr(self, 'skipped_excel_guids', ()),
            )
            # Остатки уже связанных карточек публикуются до сетевого обогащения.
            # Падение API/браузерной сессии не должно сохранять старое наличие.
            sync_catalog_stocks_step(self.logger, current_step=self.current_step)
        return items

    @flow(step=4)
    def flow_load_api_details(self, items: list[RosskoItem]) -> dict[str, int]:
        """Обновление карточек товаров и кроссов через API"""

        queryset = (
            RSProduct.objects.filter(guid__in={item['guid'] for item in items if item.get('guid')})
            .select_related('brand')
            .order_by('updated_at')
        )

        if not self.load_api_details:
            # Галочка выключена: обогащаем только товары без загруженной карточки
            # (новые из этого Excel и старые, ни разу не прошедшие через API),
            # иначе они навсегда останутся без карточки и кроссов.
            queryset = queryset.filter(MISSING_API_CARD_FILTER)
            self.logger.info('API-обогащение Rossko отключено — загружаются только товары без карточки')

        total = queryset.count()
        if not total:
            return {'processed': 0, 'cards': 0, 'crosses': 0, 'car_types': 0, 'errors': 0}

        return update_products_from_api(
            queryset.only('id', 'guid', 'article', 'has_cars_applicability', 'brand__name').iterator(
                chunk_size=ROSSKO_API_BATCH_SIZE
            ),
            self.logger,
            current_step=self.current_step,
            request_delay=self.request_delay,
            total=total,
            report_partial=self.mark_partial,
        )

    @flow(step=5)
    def flow_sync_catalog_stocks(self, stats: dict[str, int]) -> dict[str, int]:
        """Публикация новых товаров и синхронизация остатков каталога"""

        products = (
            get_publishable_products_queryset()
            .exclude(MISSING_API_CARD_FILTER)
            .filter(id__in=self.product_ids, product__isnull=True)
        )
        publish_stats = publish_rossko_products(products, total=products.count())
        self.logger.info(
            'Новых товаров Rossko опубликовано в каталог: %s, пропущено: %s',
            publish_stats.published,
            publish_stats.skipped,
        )

        sync_stats = sync_catalog_stocks_step(self.logger, current_step=self.current_step)
        return {**stats, **asdict(publish_stats), **sync_stats}


@register_etl
class RosskoExcelPriceStockUpdateETL(RosskoExcelBaseETL):
    """Обновление цен и остатков Rossko из Excel без запросов к API"""

    @flow(step=1)
    def flow_load_excel(self, items) -> list[RosskoItem]:
        """Загрузка товаров из Excel файла"""

        return self.read_excel()

    @flow(step=2)
    def flow_match_existing_products(self, items: list[RosskoItem]) -> list[RosskoItem]:
        """Оставляет только строки с уже существующими товарами"""

        existing_guids = set(
            RSProduct.objects.filter(guid__in={item['guid'] for item in items if item.get('guid')}).values_list(
                'guid',
                flat=True,
            )
        )
        result = [item for item in items if item.get('guid') in existing_guids]
        self.logger.info(
            'Найдено товаров Rossko для обновления: %s, пропущено: %s', len(result), len(items) - len(result)
        )
        return result

    @flow(step=3)
    def flow_save_stocks(self, items: list[RosskoItem]) -> list[RosskoItem]:
        """Сохранение цен и остатков из Excel"""

        if self.warehouse_id is None:
            raise ValueError('warehouse_id is required')

        save_excel_stocks(items, self.warehouse_id, self.logger)
        return items

    @flow(step=4)
    def flow_sync_catalog_stocks(self, items: list[RosskoItem]) -> dict[str, int]:
        """Синхронизация остатков и цен в каталог для связанных товаров"""

        return sync_catalog_stocks_step(self.logger, current_step=self.current_step)


def sync_catalog_stocks_step(logger, *, current_step=None, rs_product_ids: list[int] | None = None) -> dict[str, int]:
    """Общий шаг ETL: RSStock → ProductStock для товаров, связанных с каталогом"""

    def update_progress(processed: int, total: int):
        if current_step and total:
            current_step.update_progress((processed / total) * 100)

    stats = sync_linked_product_stocks(rs_product_ids=rs_product_ids, progress_callback=update_progress)
    logger.info(
        'Остатки Rossko синхронизированы в каталог: создано %s, обновлено %s, обнулено %s (товаров: %s)',
        stats.stocks_created,
        stats.stocks_updated,
        stats.stocks_deactivated,
        stats.products_processed,
    )
    return {
        'catalog_stocks_created': stats.stocks_created,
        'catalog_stocks_updated': stats.stocks_updated,
        'catalog_stocks_deactivated': stats.stocks_deactivated,
    }


def get_api_products_total(products: Iterable[RSProduct], total: int | None) -> int:
    if total is not None:
        return total
    if isinstance(products, Sized):
        return len(products)
    raise ValueError('total is required for product iterators')


def log_api_product(logger, index: int, total: int, product: RSProduct, error: Exception | None = None):
    if error is None and index != 1 and index % 100 and index != total:
        return
    if error is None:
        logger.info('[%s/%s] Rossko %s %s', index, total, product.brand.name, product.article)
    else:
        logger.warning('Rossko API update failed for %s: %s', product.guid, error)


def report_api_result(stats, logger, current_step, report_partial):
    """Сохраняет счётчики обновления карточек и отмечает неполное выполнение ETL"""

    logger.info('Результат API Rossko: %s', stats)
    if current_step:
        current_step.update_processed_count(stats['processed'])
    if stats['errors'] and report_partial:
        report_partial(
            f'API Rossko: обработано {stats["processed"]}, карточек {stats["cards"]}, ошибок {stats["errors"]}'
        )


def update_products_from_api(
    products: Iterable[RSProduct],
    logger,
    *,
    current_step=None,
    request_delay: float = ROSSKO_REQUEST_DELAY_SECONDS,
    concurrency: int = ROSSKO_API_CONCURRENCY,
    batch_size: int = ROSSKO_API_BATCH_SIZE,
    total: int | None = None,
    report_partial=None,
) -> dict[str, int]:
    """Обновляет карточки, остатки и кроссы Rossko для списка товаров"""

    stats = {'processed': 0, 'cards': 0, 'crosses': 0, 'car_types': 0, 'errors': 0}
    total = get_api_products_total(products, total)
    if not total:
        return stats

    # Один прогрев до запуска пула не даёт пяти потокам одновременно создавать Camoufox-сессию.
    get_rossko_browser_session()
    clients: list[RosskoClient] = []
    clients_lock = Lock()
    thread_state = local()

    def get_client() -> RosskoClient:
        if not hasattr(thread_state, 'client'):
            thread_state.client = RosskoClient()
            with clients_lock:
                clients.append(thread_state.client)
        return thread_state.client

    def update_product(index: int, product: RSProduct) -> dict[str, int]:
        result = {'processed': 1, 'cards': 0, 'crosses': 0, 'car_types': 0, 'errors': 0}
        close_old_connections()
        log_api_product(logger, index, total, product)
        try:
            client = get_client()
            card = client.product_card(product.guid)
            updated_product = save_product_card(card, logger)
            if updated_product is None:
                raise ValueError('API Rossko не вернул корректную карточку товара')
            result['cards'] = 1

            crosses = client.product_crosses(product.guid)
            crosses_result = save_crosses_response(updated_product, crosses, logger)
            result['crosses'] = crosses_result['saved']

            if getattr(updated_product, 'has_cars_applicability', False):
                car_types = client.car_types(product.guid)
                result['car_types'] = save_rossko_car_types(updated_product, car_types, logger)
        except Exception as error:
            log_api_product(logger, index, total, product, error)
            result['errors'] = 1
        finally:
            if request_delay:
                sleep(request_delay)
            close_old_connections()
        return result

    try:
        with ThreadPoolExecutor(max_workers=max(1, concurrency), thread_name_prefix='rossko-api') as pool:
            submitted = 0
            for product_batch in batched(products, max(1, batch_size), strict=False):
                futures = [
                    pool.submit(update_product, index, product)
                    for index, product in enumerate(product_batch, start=submitted + 1)
                ]
                submitted += len(product_batch)
                for future in as_completed(futures):
                    result = future.result()
                    for key in stats:
                        stats[key] += result[key]
                    if current_step and (stats['processed'] % 100 == 0 or stats['processed'] == total):
                        current_step.update_progress((stats['processed'] / total) * 100)
    finally:
        for client in clients:
            client.close()

    report_api_result(stats, logger, current_step, report_partial)
    return stats


@register_etl
class RosskoAllProductsAPIUpdateETL(ETLWrapper):
    """Обновление всех активных товаров Rossko через API"""

    request_delay = ROSSKO_REQUEST_DELAY_SECONDS
    concurrency_key = 'supplier:rossko'
    concurrency_timeout = 60 * 60 * 48

    def start(self, *args, **kwargs):
        return self.run()

    def get_products_queryset(self):
        return RSProduct.objects.filter(is_active=True).select_related('brand').order_by('updated_at')

    @flow(step=1)
    def flow_load(self, items) -> dict[str, int]:
        """Подсчёт товаров для обновления"""

        total = self.get_products_queryset().count()
        self.logger.info('Будет обновлено товаров Rossko: %s', total)
        return {'total': total}

    @flow(step=2)
    def flow_update_from_api(self, plan: dict[str, int]) -> dict[str, int]:
        """Потоковое обновление данных через API"""

        products = self.get_products_queryset().only(
            'id',
            'guid',
            'article',
            'has_cars_applicability',
            'brand__name',
        )
        return update_products_from_api(
            products.iterator(chunk_size=ROSSKO_API_BATCH_SIZE),
            self.logger,
            current_step=self.current_step,
            request_delay=self.request_delay,
            total=plan['total'],
            report_partial=self.mark_partial,
        )

    @flow(step=3)
    def flow_sync_catalog_stocks(self, stats: dict[str, int]) -> dict[str, int]:
        """Синхронизация остатков и цен в каталог"""

        sync_stats = sync_catalog_stocks_step(self.logger, current_step=self.current_step)
        return {**stats, **sync_stats}


@register_etl
class RosskoCatalogPublishETL(ETLWrapper):
    """Публикация товаров Rossko в каталог"""

    product_ids: list[int] | None = None
    concurrency_key = 'supplier:rossko'

    def start(self, *args, product_ids: list[int] | None = None, **kwargs):
        self.product_ids = product_ids
        return self.run()

    def start_with_parameters(self, **parameters):
        return self.start(product_ids=parameters.get('product_ids'))

    def _get_products_queryset(self):
        queryset = get_publishable_products_queryset().exclude(MISSING_API_CARD_FILTER)
        return queryset.filter(id__in=self.product_ids) if self.product_ids else queryset

    @flow(step=1)
    def flow_load(self, items) -> dict[str, int]:
        """Получение товаров для публикации"""

        total = self._get_products_queryset().count()
        self.logger.info('К публикации Rossko подготовлено товаров: %s', total)
        return {'total': total}

    @flow(step=2)
    def flow_publish(self, plan: dict[str, int]) -> dict[str, int]:
        """Публикация товаров в каталог"""

        def update_publish_progress(processed: int, total: int):
            if self.current_step and total:
                self.current_step.update_progress((processed / total) * 100)

        stats = publish_rossko_products(
            self._get_products_queryset(),
            progress_callback=update_publish_progress,
            total=plan['total'],
        )
        self.logger.info(
            'Публикация Rossko завершена: '
            'опубликовано %s, создано %s, остатков %s, фото %s, атрибутов %s, пропущено %s',
            stats.published,
            stats.products_created,
            stats.stocks_updated,
            stats.pictures_updated,
            stats.attributes_updated,
            stats.skipped,
        )
        return asdict(stats)

    @flow(step=3)
    def flow_sync_analogues(self, stats: dict[str, int]) -> dict[str, int]:
        """Синхронизация кроссов Rossko → catalog.ProductAnalogue"""

        from .analogues import sync_rossko_product_analogues

        synced_count = sync_rossko_product_analogues(rs_product_ids=self.product_ids)
        self.logger.info('Синхронизировано аналогов Rossko в каталог: %s шт.', synced_count)
        return {**stats, 'analogues_synced': synced_count}
