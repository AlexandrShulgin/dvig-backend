from typing import Any

import logging

from decimal import Decimal, InvalidOperation
from hashlib import sha256
from datetime import UTC, datetime
from collections.abc import Callable
from concurrent.futures import as_completed, ThreadPoolExecutor

from django.urls import reverse
from django.core.cache import cache

from constance import config

from catalog.models import Product, normalize_product_sku
from suppliers.autotrade.etl import normalize_api_items
from suppliers.rossko.client import RosskoAPIClient
from suppliers.shatem.client import ShateMClient
from suppliers.autotrade.client import AutoTradeClient
from suppliers.autotrade.models import ATWarehouse
from suppliers.forum_auto.client import ForumAutoClient


logger = logging.getLogger(__name__)
SEARCH_CACHE_TTL = 120
SUPPLIER_URLS = {
    'AutoTrade': 'https://autotrade.su/',
    'ForumAuto': 'https://itrade.forum-auto.ru/shop/',
    'Rossko': 'https://ekb.rossko.ru/',
    'ShateM': 'https://shate-m.ru/',
}
AUTOTRADE_RELATION_LABELS = {
    'cross': 'Аналог',
    'replace': 'Замена',
    'component': 'Сопутствующий товар',
}


class SupplierNotConfiguredError(Exception):
    pass


def _decimal(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)) if value not in (None, '') else None
    except InvalidOperation, TypeError, ValueError:
        return None


def _list(value: Any) -> list:
    if value in (None, ''):
        return []
    return value if isinstance(value, list) else [value]


def _normalized_article(value: Any) -> str:
    return ''.join(character for character in str(value or '').upper() if character.isalnum())


def _delivery_rank(*, days: Any = None, hours: Any = None, date_time: Any = None) -> int | None:
    if date_time:
        try:
            value = datetime.fromisoformat(str(date_time))
            return value.date().toordinal() * 24 + value.hour
        except ValueError:
            return None

    if days in (None, '') and hours in (None, ''):
        return None

    try:
        return datetime.now(tz=UTC).date().toordinal() * 24 + int(days or 0) * 24 + int(hours or 0)
    except TypeError, ValueError:
        return None


def _offer(
    supplier: str,
    query: str,
    *,
    brand: Any,
    article: Any,
    name: Any,
    stock: Any,
    price: Any,
    delivery: Any = '',
    delivery_rank: int | None = None,
    warehouse: Any = '',
    relation: str = '',
) -> dict[str, Any]:
    article = str(article or '')
    exact = _normalized_article(article) == _normalized_article(query)
    return {
        'supplier': supplier,
        'brand': str(brand or ''),
        'article': article,
        'name': str(name or ''),
        'stock': stock or 0,
        'price': _decimal(price),
        'delivery': str(delivery or ''),
        'delivery_rank': delivery_rank,
        'warehouse': str(warehouse or ''),
        'exact': exact,
        'query': query,
        'relation': 'Точное совпадение' if exact else relation or 'Результат по запросу',
        'supplier_url': SUPPLIER_URLS.get(supplier, ''),
    }


def search_autotrade(query: str) -> list[dict[str, Any]]:
    if not config.AUTOTRADE_API_TOKEN:
        raise SupplierNotConfiguredError('Не задан API-токен')

    storages = list(ATWarehouse.objects.filter(is_active=True).values('id', 'name', 'legend'))
    storage_ids = [storage['id'] for storage in storages]
    storage_names = {str(storage['id']): f'{storage["name"]} ({storage["legend"]})' for storage in storages}
    with AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client:
        result = client.getItemsByQuery(
            q=[query],
            storages=storage_ids,
            with_stocks_and_prices=1,
            strict=1,
            replace=1,
            cross=1,
            discount=0,
            related=0,
        )

    offers = []
    for item in normalize_api_items(result):
        stocks = item.get('stocks') or {}
        stock_items = stocks.items() if isinstance(stocks, dict) else enumerate(_list(stocks))
        for warehouse, stock in stock_items:
            if not isinstance(stock, dict):
                continue
            quantity = (stock.get('quantity_packed') or 0) + (stock.get('quantity_unpacked') or 0)
            delivery = stock.get('delivery_period')
            offers.append(
                _offer(
                    'AutoTrade',
                    query,
                    brand=item.get('brand_name') or item.get('brand'),
                    article=item.get('vendor_code') or item.get('article'),
                    name=item.get('name') or item.get('description'),
                    stock=quantity,
                    price=stock.get('price') or item.get('price'),
                    delivery=f'{delivery} дн.' if delivery not in (None, '') else '',
                    delivery_rank=_delivery_rank(days=delivery),
                    warehouse=storage_names.get(str(warehouse), warehouse),
                    relation=AUTOTRADE_RELATION_LABELS.get(str(item.get('type') or '').lower(), ''),
                )
            )
    return offers


def search_forum_auto(query: str) -> list[dict[str, Any]]:
    if not config.FORUM_AUTO_LOGIN or not config.FORUM_AUTO_PASSWORD:
        raise SupplierNotConfiguredError('Не заданы логин и пароль')

    with ForumAutoClient.from_constance() as client:
        rows = client.list_goods(query, cross=True)

    offers = []
    for row in rows:
        delivery_days = row.get('d_deliv')
        delivery_hours = row.get('h_deliv')
        delivery = (
            f'{delivery_days} дн.'
            if delivery_days not in (None, '')
            else f'{delivery_hours} ч.'
            if delivery_hours not in (None, '')
            else ''
        )
        offers.append(
            _offer(
                'ForumAuto',
                query,
                brand=row.get('brand'),
                article=row.get('art'),
                name=row.get('name'),
                stock=row.get('num'),
                price=row.get('price'),
                delivery=delivery,
                delivery_rank=_delivery_rank(days=delivery_days, hours=None if delivery_days else delivery_hours),
                warehouse=row.get('whse'),
            )
        )
    return offers


def _rossko_parts(result: dict[str, Any]) -> list[dict[str, Any]]:
    search_result = result.get('Body', {}).get('GetSearchResponse', {}).get('SearchResult', {})
    parts = _list((search_result.get('PartsList') or {}).get('Part'))
    return [part for part in parts if isinstance(part, dict)]


def search_rossko(query: str) -> list[dict[str, Any]]:
    if not config.ROSSKO_FIRST_KEY or not config.ROSSKO_SECOND_KEY:
        raise SupplierNotConfiguredError('Не заданы API-ключи')

    with RosskoAPIClient.from_constance() as client:
        result = client.get_search(part=query)

    offers = []
    parts = _rossko_parts(result)
    items = [(part, 'Результат по запросу') for part in parts]
    items.extend((cross, 'Аналог') for part in parts for cross in _list((part.get('crosses') or {}).get('Part')))
    for item, relation in items:
        if not isinstance(item, dict):
            continue
        for stock in _list((item.get('stocks') or {}).get('stock')):
            if not isinstance(stock, dict):
                continue
            delivery = stock.get('delivery')
            offers.append(
                _offer(
                    'Rossko',
                    query,
                    brand=item.get('brand'),
                    article=item.get('partnumber'),
                    name=item.get('name'),
                    stock=stock.get('count'),
                    price=stock.get('price'),
                    delivery=f'{delivery} дн.' if delivery not in (None, '') else '',
                    delivery_rank=_delivery_rank(days=delivery),
                    warehouse=stock.get('description') or stock.get('id'),
                    relation=relation,
                )
            )
    return offers


def search_shatem(query: str) -> list[dict[str, Any]]:
    if not config.SHATEM_API_KEY:
        raise SupplierNotConfiguredError('Не задан API-ключ')

    with ShateMClient.from_constance() as client:
        locations = {
            location.get('code'): ' · '.join(
                value for value in (location.get('name'), location.get('city'), location.get('code')) if value
            )
            for location in client.get_locations()
        }
        articles = client.search_articles(query)
        article_ids = [card.get('article', {}).get('id') for card in articles if isinstance(card, dict)]
        article_ids = [article_id for article_id in article_ids if article_id is not None]
        rows = client.search_prices_with_article_info(article_ids, include_analogs=True) if article_ids else []

    offers = []
    for row in rows:
        article = row.get('article') or {}
        for price_row in row.get('prices') or []:
            price = price_row.get('price') or {}
            quantity = price_row.get('quantity') or {}
            delivery_dates = price_row.get('deliveryDateTimes') or []
            delivery = delivery_dates[0].get('deliveryDateTime', '') if delivery_dates else ''
            actual_location_code = price_row.get('locationCodeReal') or price_row.get('locationCode')
            offers.append(
                _offer(
                    'ShateM',
                    query,
                    brand=article.get('tradeMarkName'),
                    article=article.get('code'),
                    name=article.get('name'),
                    stock=quantity.get('available'),
                    price=price.get('value'),
                    delivery=delivery.replace('T', ' ')[:16],
                    delivery_rank=_delivery_rank(date_time=delivery),
                    warehouse=locations.get(actual_location_code, actual_location_code),
                )
            )
    return offers


SUPPLIER_SEARCHERS: tuple[tuple[str, Callable[[str], list[dict[str, Any]]]], ...] = (
    ('AutoTrade', search_autotrade),
    ('ForumAuto', search_forum_auto),
    ('Rossko', search_rossko),
    ('ShateM', search_shatem),
)


def _attach_catalog_urls(offers: list[dict[str, Any]]) -> None:
    sku_values = {_normalized_article(offer['article']) for offer in offers if offer['article']}
    products = (
        Product.objects.filter(sku_normalized__in=sku_values, brand__isnull=False)
        .select_related('brand')
        .order_by('-is_active', 'pk')
    )
    urls = {}
    for product in products:
        urls.setdefault(
            (product.brand.name.upper(), normalize_product_sku(product.sku)),
            reverse('admin:catalog_product_change', args=(product.pk,)),
        )

    for offer in offers:
        offer['catalog_url'] = urls.get((offer['brand'].upper(), _normalized_article(offer['article'])), '')


def group_offers(offers: list[dict[str, Any]], *, sort_by: str = 'default') -> list[dict[str, Any]]:
    """Группирует варианты поставки и сохраняет выбранный порядок"""
    groups = {}
    for offer in offers:
        key = (
            offer['supplier'],
            offer['brand'].upper(),
            _normalized_article(offer['article']),
        )
        group = groups.setdefault(
            key,
            {
                'supplier': offer['supplier'],
                'brand': offer['brand'],
                'article': offer['article'],
                'name': offer['name'],
                'exact': offer['exact'],
                'query': offer.get('query', ''),
                'relation': 'Точное совпадение' if offer['exact'] else offer.get('relation', 'Результат по запросу'),
                'supplier_url': offer.get('supplier_url', ''),
                'catalog_url': offer.get('catalog_url', ''),
                'offers': [],
            },
        )
        group['offers'].append(offer)
        group['exact'] = group['exact'] or offer['exact']

    result = []
    for group in groups.values():
        if sort_by == 'delivery':
            group['offers'].sort(
                key=lambda offer: (
                    not bool(offer['stock']),
                    offer.get('delivery_rank') is None,
                    offer.get('delivery_rank') or 0,
                    offer['price'] is None,
                    offer['price'] or Decimal(0),
                )
            )
        else:
            group['offers'].sort(
                key=lambda offer: (
                    not bool(offer['stock']),
                    offer['price'] is None,
                    offer['price'] or Decimal(0),
                    offer['delivery'],
                )
            )
        prices = [offer['price'] for offer in group['offers'] if offer['price'] is not None]
        group['offer_count'] = len(group['offers'])
        group['available_count'] = sum(bool(offer['stock']) for offer in group['offers'])
        group['warehouse_count'] = len({offer['warehouse'] for offer in group['offers'] if offer['warehouse']})
        group['min_price'] = min(prices) if prices else None
        delivery_ranks = [offer['delivery_rank'] for offer in group['offers'] if offer.get('delivery_rank') is not None]
        group['delivery_rank'] = min(delivery_ranks) if delivery_ranks else None
        result.append(group)

    def sort_key(group):
        if sort_by == 'price':
            return not group['exact'], group['min_price'] is None, group['min_price'] or Decimal(0)
        if sort_by == 'delivery':
            return (
                not group['exact'],
                group['delivery_rank'] is None,
                group['delivery_rank'] or 0,
                group['min_price'] is None,
                group['min_price'] or Decimal(0),
            )
        return (
            not group['exact'],
            not bool(group['available_count']),
            group['min_price'] is None,
            group['min_price'] or Decimal(0),
        )

    return sorted(result, key=sort_key)


def _result_sections(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sections = []
    for exact, title, description in (
        (True, 'Точное совпадение', 'Артикул товара полностью совпадает с запросом'),
        (
            False,
            'Кроссы и рекомендации поставщиков',
            'Среди них могут быть аналоги, замены или сопутствующие товары',
        ),
    ):
        suppliers = {}
        for group in (group for group in groups if group['exact'] is exact):
            supplier = suppliers.setdefault(
                group['supplier'],
                {'name': group['supplier'], 'groups': [], 'offer_count': 0},
            )
            supplier['groups'].append(group)
            supplier['offer_count'] += group['offer_count']
        if suppliers:
            sections.append(
                {
                    'exact': exact,
                    'title': title,
                    'description': description,
                    'suppliers': list(suppliers.values()),
                }
            )

    return sections


def _prepare_result(payload: dict[str, Any], sort_by: str) -> dict[str, Any]:
    offers = payload['offers']
    _attach_catalog_urls(offers)
    groups = group_offers(offers, sort_by=sort_by)
    return {
        'sections': _result_sections(groups),
        'product_count': len(groups),
        'offer_count': len(offers),
        'statuses': payload['statuses'],
    }


def search_suppliers(query: str, *, sort_by: str = 'default') -> dict[str, Any]:
    cache_key = f'supplier-search:v4:{sha256(query.upper().encode()).hexdigest()}'
    try:
        cached = cache.get(cache_key)
    except Exception:
        logger.warning('Не удалось прочитать кеш поиска поставщиков', exc_info=True)
        cached = None
    if cached:
        return _prepare_result(cached, sort_by)

    offers: list[dict[str, Any]] = []
    statuses = []
    with ThreadPoolExecutor(max_workers=len(SUPPLIER_SEARCHERS)) as executor:
        futures = {executor.submit(searcher, query): name for name, searcher in SUPPLIER_SEARCHERS}
        for future in as_completed(futures):
            name = futures[future]
            try:
                supplier_offers = future.result()
                offers.extend(supplier_offers)
                statuses.append(
                    {'name': name, 'state': 'ok' if supplier_offers else 'empty', 'count': len(supplier_offers)}
                )
            except SupplierNotConfiguredError as exc:
                statuses.append({'name': name, 'state': 'disabled', 'message': str(exc)})
            except Exception as exc:
                logger.warning('Ошибка поиска у поставщика %s', name, exc_info=True)
                statuses.append({'name': name, 'state': 'error', 'message': str(exc)})

    statuses.sort(key=lambda status: status['name'])
    payload = {'offers': offers, 'statuses': statuses}
    if not any(status['state'] == 'error' for status in statuses):
        try:
            cache.set(cache_key, payload, SEARCH_CACHE_TTL)
        except Exception:
            logger.warning('Не удалось сохранить кеш поиска поставщиков', exc_info=True)
    return _prepare_result(payload, sort_by)
