import logging

import os
import json
import random

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import urllib3

from locust import task, events, between, HttpUser


CACHE_MODE = os.getenv('LOADTEST_CACHE_MODE', 'warm').lower()
SEARCH_QUERIES = tuple(
    query.strip()
    for query in os.getenv(
        'LOADTEST_SEARCH_QUERIES',
        'масло,фильтр,тормозные колодки,амортизатор,ремень грм,свеча зажигания,ступичный подшипник',
    ).split(',')
    if query.strip()
)
VERIFY_TLS = os.getenv('LOADTEST_VERIFY_TLS', 'false').lower() in {'1', 'true', 'yes'}
SESSION_ID = os.getenv('LOADTEST_SESSION_ID', '').strip()
SESSION_COOKIE_NAME = os.getenv('LOADTEST_SESSION_COOKIE_NAME', 'sessionid').strip()
MAX_FAILURE_RATIO = float(os.getenv('LOADTEST_MAX_FAILURE_RATIO', '0.01'))
MAX_P95_MS = int(os.getenv('LOADTEST_MAX_P95_MS', '1000'))
MAX_ENDPOINT_P95_MS = int(os.getenv('LOADTEST_MAX_ENDPOINT_P95_MS', str(MAX_P95_MS)))
MIN_ENDPOINT_REQUESTS = int(os.getenv('LOADTEST_MIN_ENDPOINT_REQUESTS', '20'))
logger = logging.getLogger(__name__)
SEO_SITEMAP_SECTIONS = (
    'static',
    'categories',
    'part-types',
    'brands',
    'sellers',
    'marks',
    'models',
    'generations',
    'products',
)
if not VERIFY_TLS:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _json(response) -> dict | list:
    try:
        return response.json()
    except ValueError:
        return {}


def _page_request(url: str) -> tuple[str, dict]:
    parsed = urlsplit(url)
    return parsed.path, parse_qs(parsed.query)


def _extend_unique(current: list, values: list, limit: int = 1000) -> list:
    return list(dict.fromkeys([*current, *values]))[-limit:]


def _load_estimate_cases(path):
    """Загружает явно заданные предложения и ожидаемую известность срока"""
    if not path:
        return []
    cases = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(cases, list) or not cases:
        raise ValueError('ETA cases: требуется непустой список сценариев')
    names = set()
    for case in cases:
        if not isinstance(case, dict) or not isinstance(case.get('name'), str) or not case['name'].strip():
            raise ValueError('ETA case: требуется name')
        if case['name'] in names:
            raise ValueError('ETA case: name должен быть уникальным')
        names.add(case['name'])
        payload = case.get('payload')
        if not isinstance(payload, dict) or not payload.get('items') or not payload.get('city_id'):
            raise ValueError('ETA case: нужны payload.city_id и явно выбранные payload.items')
        if not isinstance(case.get('expected_known'), bool):
            raise ValueError('ETA case: требуется expected_known=true/false')
    return cases


ESTIMATE_CASES = _load_estimate_cases(os.getenv('LOADTEST_ETA_CASES_FILE', ''))


class CatalogUser(HttpUser):
    """Имитирует чтение витрины без операций, изменяющих данные"""

    weight = 10
    wait_time = between(0.2, 1.0)

    def on_start(self):
        self.client.verify = VERIFY_TLS
        self.product_ids = []
        self.product_skus = []
        self.product_names = []
        self.product_oems = []
        self.category_ids = []
        self.category_names = []
        self.brand_ids = []
        self.seller_ids = []
        self.seller_names = []
        self.seller_tag_slugs = []
        self.part_type_ids = []
        self.city_ids = []
        self.min_prices = []
        self.category_brand_pairs = []
        self.attribute_filters = []
        self.attribute_filters_by_category = {}
        self.vehicle_filters = []
        self.mark_model_pairs = []
        self.next_products_urls = {}
        self.authenticated = False

        if SESSION_ID:
            self.client.cookies.set(SESSION_COOKIE_NAME, SESSION_ID)
            with self.client.get('/api/user/me', name='GET /api/user/me [seed auth]', catch_response=True) as response:
                if response.status_code == 200:
                    self.authenticated = True
                else:
                    response.failure(f'Невалидная load-test сессия: HTTP {response.status_code}')

        response = self.client.get(
            '/api/catalog/products',
            params={'page_size': 20, 'sort': 'new'},
            name='GET /api/catalog/products [seed]',
        )
        self._remember_products(_json(response), cursor_sort='new')
        self._remember_attribute_filters()
        self._remember_product_detail()
        self._remember_category()
        self._remember_seller_detail()

    def _remember_products(self, page: dict, *, cursor_sort: str | None = None) -> None:
        products = page.get('results', [])
        self.product_ids = _extend_unique(self.product_ids, [product['id'] for product in products])
        self.product_skus = _extend_unique(self.product_skus, [product['sku'] for product in products])
        self.product_names = _extend_unique(self.product_names, [product['name'] for product in products])
        self.product_oems = _extend_unique(
            self.product_oems, [code for product in products for code in product.get('oem_codes', [])]
        )
        self.category_ids = _extend_unique(self.category_ids, [product['category_id'] for product in products])
        self.seller_ids = _extend_unique(
            self.seller_ids,
            [product['seller']['id'] for product in products if product.get('seller')],
        )
        self.seller_names = _extend_unique(
            self.seller_names,
            [product['seller']['name'] for product in products if product.get('seller', {}).get('name')],
        )
        self.part_type_ids = _extend_unique(
            self.part_type_ids,
            [product['part_type_id'] for product in products if product.get('part_type_id')],
        )
        self.min_prices = _extend_unique(
            self.min_prices,
            [product['min_price'] for product in products if product.get('min_price')],
        )
        self.brand_ids = _extend_unique(
            self.brand_ids,
            [product['brand']['id'] for product in products if product.get('brand')],
        )
        self.category_brand_pairs = _extend_unique(
            self.category_brand_pairs,
            [
                (product['category_id'], product['brand']['id'])
                for product in products
                if product.get('category_id') and product.get('brand')
            ],
        )
        if cursor_sort:
            self.next_products_urls[cursor_sort] = page.get('next')

    def _remember_attribute_filters(self) -> None:
        for category_id in self.category_ids[:3]:
            response = self.client.get(
                '/api/catalog/facets',
                params={'category_id': category_id},
                name='GET /api/catalog/facets [seed attributes]',
            )
            for facet in _json(response).get('attributes', []):
                attribute_id = facet.get('attribute', {}).get('id')
                values = facet.get('values', [])
                if attribute_id and values and values[0].get('choice_id'):
                    raw_filter = f'{attribute_id}:{values[0]["choice_id"]}'
                    self.attribute_filters.append((category_id, raw_filter))
                    self.attribute_filters_by_category.setdefault(category_id, []).append(raw_filter)
            if len(self.attribute_filters_by_category.get(category_id, [])) >= 2:
                return

    def _remember_product_detail(self) -> None:
        if not self.product_ids:
            return
        product_ids = random.sample(self.product_ids, min(3, len(self.product_ids)))
        for product_id in product_ids:
            response = self.client.get(
                f'/api/catalog/products/{product_id}',
                name='GET /api/catalog/products/{id} [seed detail]',
            )
            product = _json(response)
            if product.get('name'):
                self.product_names = _extend_unique(self.product_names, [product['name']])
            self.product_oems = _extend_unique(self.product_oems, product.get('oem_codes', []))
            for stock in product.get('stock_items', []):
                city = stock.get('warehouse', {}).get('city')
                if city:
                    self.city_ids = _extend_unique(self.city_ids, [city['id']])
            for fitment in product.get('vehicle_fitments', []):
                model = fitment.get('generation', {}).get('model', {})
                if model.get('id') and model.get('mark', {}).get('id'):
                    self.mark_model_pairs = _extend_unique(self.mark_model_pairs, [(model['mark']['id'], model['id'])])
                filters = {}
                for field in ('generation', 'body', 'engine', 'modification', 'complectation'):
                    if fitment.get(field):
                        filters[f'{field}_id'] = fitment[field]['id']
                if filters:
                    self.vehicle_filters.append(filters)
            if self.vehicle_filters and self.city_ids:
                return

    def _remember_category(self) -> None:
        if not self.category_ids:
            return
        response = self.client.get(
            f'/api/catalog/category/{random.choice(self.category_ids)}/',
            name='GET /api/catalog/category/{id} [seed]',
        )
        category = _json(response)
        if category.get('name'):
            self.category_names = _extend_unique(self.category_names, [category['name']])

    def _remember_seller(self, seller: dict) -> None:
        if seller.get('id'):
            self.seller_ids = _extend_unique(self.seller_ids, [seller['id']])
        if seller.get('name'):
            self.seller_names = _extend_unique(self.seller_names, [seller['name']])
        self.seller_tag_slugs = _extend_unique(
            self.seller_tag_slugs,
            [tag['slug'] for tag in seller.get('tags', []) if tag.get('slug')],
        )

    def _remember_seller_detail(self) -> None:
        if not self.seller_ids:
            return
        response = self.client.get(
            f'/api/seller/sellers/{random.choice(self.seller_ids)}',
            name='GET /api/seller/sellers/{id} [seed]',
        )
        seller = _json(response)
        if isinstance(seller, dict):
            self._remember_seller(seller)

    @staticmethod
    def _cache_params() -> dict:
        return {'refresh': 1} if CACHE_MODE == 'cold' else {}

    def _browse_products(self, sort: str) -> None:
        next_url = self.next_products_urls.get(sort)
        if next_url and random.random() < 0.4:
            path, params = _page_request(next_url)
            name = f'GET /api/catalog/products [cursor sort={sort}]'
        else:
            path = '/api/catalog/products'
            params = {'page_size': 20, 'sort': sort}
            name = f'GET /api/catalog/products [sort={sort}]'
        response = self.client.get(path, params=params, name=name)
        self._remember_products(_json(response), cursor_sort=sort)

    @task(12)
    def browse_products_new(self):
        self._browse_products('new')

    @task(5)
    def browse_products_price(self):
        self._browse_products('price')

    @task(5)
    def browse_products_price_desc(self):
        self._browse_products('-price')

    @task(2)
    def browse_products_large_page(self):
        self.client.get(
            '/api/catalog/products',
            params={'page_size': 100, 'sort': 'new'},
            name='GET /api/catalog/products [page_size=100]',
        )

    @task(8)
    def filter_products_by_brand(self):
        if self.brand_ids:
            self.client.get(
                '/api/catalog/products',
                params={'brand_id': random.choice(self.brand_ids), 'page_size': 20},
                name='GET /api/catalog/products [brand]',
            )

    @task(8)
    def filter_products_by_category(self):
        if self.category_ids:
            self.client.get(
                '/api/catalog/products',
                params={'category_id': random.choice(self.category_ids), 'page_size': 20},
                name='GET /api/catalog/products [category]',
            )

    @task(8)
    def filter_products_by_brand_and_category(self):
        if self.category_brand_pairs:
            category_id, brand_id = random.choice(self.category_brand_pairs)
            self.client.get(
                '/api/catalog/products',
                params={'category_id': category_id, 'brand_id': brand_id, 'page_size': 20},
                name='GET /api/catalog/products [category+brand]',
            )

    @task(6)
    def filter_products_by_attribute(self):
        if self.attribute_filters:
            _, attribute_filter = random.choice(self.attribute_filters)
            self.client.get(
                '/api/catalog/products',
                params={'attribute': attribute_filter, 'page_size': 20},
                name='GET /api/catalog/products [attribute]',
            )

    @task(6)
    def filter_products_by_category_and_attribute(self):
        if self.attribute_filters:
            category_id, attribute_filter = random.choice(self.attribute_filters)
            self.client.get(
                '/api/catalog/products',
                params={'category_id': category_id, 'attribute': attribute_filter, 'page_size': 20},
                name='GET /api/catalog/products [category+attribute]',
            )

    @task(3)
    def filter_products_by_multiple_attributes(self):
        candidates = [
            (category_id, filters)
            for category_id, filters in self.attribute_filters_by_category.items()
            if len(filters) >= 2
        ]
        if candidates:
            category_id, filters = random.choice(candidates)
            self.client.get(
                '/api/catalog/products',
                params={'category_id': category_id, 'attribute': filters[:2], 'page_size': 20},
                name='GET /api/catalog/products [category+2 attributes]',
            )

    @task(6)
    def filter_products_in_stock(self):
        self.client.get(
            '/api/catalog/products',
            params={'in_stock': 'true', 'page_size': 20},
            name='GET /api/catalog/products [in_stock]',
        )

    @task(5)
    def filter_products_by_price_range(self):
        if self.min_prices:
            price = random.choice(self.min_prices)
            self.client.get(
                '/api/catalog/products',
                params={'price_min': max(0, int(price * 0.8)), 'price_max': int(price * 1.2), 'page_size': 20},
                name='GET /api/catalog/products [price range]',
            )

    @task(4)
    def filter_products_by_part_type(self):
        if self.part_type_ids:
            self.client.get(
                '/api/catalog/products',
                params={'part_type_id': random.choice(self.part_type_ids), 'page_size': 20},
                name='GET /api/catalog/products [part_type]',
            )

    @task(3)
    def filter_products_by_seller(self):
        if self.seller_ids:
            self.client.get(
                '/api/catalog/products',
                params={'seller_id': random.choice(self.seller_ids), 'page_size': 20},
                name='GET /api/catalog/products [seller]',
            )

    @task(6)
    def browse_realistic_category(self):
        if self.category_brand_pairs:
            category_id, brand_id = random.choice(self.category_brand_pairs)
            self.client.get(
                '/api/catalog/products',
                params={
                    'category_id': category_id,
                    'brand_id': brand_id,
                    'in_stock': 'true',
                    'sort': 'price',
                    'page_size': 20,
                },
                name='GET /api/catalog/products [category+brand+stock sort=price]',
            )

    @task(3)
    def filter_products_by_vehicle(self):
        if self.vehicle_filters:
            self.client.get(
                '/api/catalog/products',
                params={**random.choice(self.vehicle_filters), 'page_size': 20},
                name='GET /api/catalog/products [vehicle]',
            )

    @task(3)
    def browse_vehicle_mark(self):
        if not self.mark_model_pairs:
            return
        mark_id, model_id = random.choice(self.mark_model_pairs)
        params = {'mark_id': mark_id, 'model_id': model_id}
        self.client.get('/api/catalog/products', params=params, name='GET /api/catalog/products [mark+model]')
        self.client.get(
            '/api/catalog/facets',
            params={**params, **self._cache_params()},
            name=f'GET /api/catalog/facets [{CACHE_MODE} mark+model]',
        )
        self.client.get('/api/seo/meta', params=params, name='GET /api/seo/meta [mark+model]')

    @task(16)
    def search_products(self):
        query = random.choice(self.product_skus or SEARCH_QUERIES)
        response = self.client.get(
            '/api/catalog/products/search',
            params={'query': query, 'page_size': 20},
            name='GET /api/catalog/products/search [exact]',
        )
        self._remember_products(_json(response))

    @task(12)
    def search_products_by_text(self):
        sort = random.choice(('relevance', 'new', 'price', '-price'))
        self.client.get(
            '/api/catalog/products/search',
            params={'query': random.choice(SEARCH_QUERIES), 'sort': sort, 'page_size': 20},
            name=f'GET /api/catalog/products/search [text sort={sort}]',
        )

    @task(4)
    def search_products_with_filters(self):
        if self.category_ids:
            self.client.get(
                '/api/catalog/products/search',
                params={
                    'query': random.choice(SEARCH_QUERIES),
                    'category_id': random.choice(self.category_ids),
                    'in_stock': 'true',
                    'sort': 'price',
                    'page_size': 20,
                },
                name='GET /api/catalog/products/search [text+category+stock sort=price]',
            )

    @task(3)
    def search_products_with_typo(self):
        source = random.choice(self.product_names or SEARCH_QUERIES)
        query = f'{source[:-1]}я' if len(source) > 2 else f'{source}я'
        self.client.get(
            '/api/catalog/products/search',
            params={'query': query, 'page_size': 20},
            name='GET /api/catalog/products/search [typo fallback]',
        )

    @task(1)
    def search_products_without_results(self):
        self.client.get(
            '/api/catalog/products/search',
            params={'query': 'несуществующийтоварxyz987654', 'page_size': 20},
            name='GET /api/catalog/products/search [no results]',
        )

    @task(24)
    def get_page_seo_meta(self):
        if self.product_ids and random.random() < 0.2:
            params = {'product_id': random.choice(self.product_ids)}
            name = 'GET /api/seo/meta [product page]'
        elif self.category_ids:
            params = {'category_id': random.choice(self.category_ids)}
            name = 'GET /api/seo/meta [catalog page]'
        else:
            params = {}
            name = 'GET /api/seo/meta [home page]'
        self.client.get('/api/seo/meta', params=params, name=name)

    @task(3)
    def get_seller_filtered_seo(self):
        if not self.seller_ids:
            return
        seller_id = random.choice(self.seller_ids)
        with self.client.get(
            '/api/seo/meta',
            params={'seller_id': seller_id, 'page': 2, 'price_min': 100},
            name='GET /api/seo/meta [seller noindex]',
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                return
            data = _json(response)
            if (
                not isinstance(data, dict)
                or data.get('robots') != 'noindex, follow'
                or urlsplit(data.get('canonical_url', '')).path != f'/shop/{seller_id}'
            ):
                response.failure('Неверные robots/canonical страницы продавца')

    @task(3)
    def get_carrier_pickup_points(self):
        params = {'carrier_code': 'cdek', 'limit': 50}
        if self.city_ids:
            params['city_id'] = random.choice(self.city_ids)
        with self.client.get(
            '/api/transport/pickup-points',
            params=params,
            name='GET /api/transport/pickup-points [city]',
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                return
            points = _json(response)
            if not isinstance(points, list):
                response.failure('Ожидался список ПВЗ')
                return
        if not points:
            return
        if len(points) == 50:
            self.client.get(
                '/api/transport/pickup-points',
                params={**params, 'after_id': points[-1]['id']},
                name='GET /api/transport/pickup-points [cursor]',
            )
        location = random.choice(points)['location']
        longitude, latitude = location['longitude'], location['latitude']
        bounds = (
            max(-180, longitude - 0.1),
            max(-90, latitude - 0.1),
            min(180, longitude + 0.1),
            min(90, latitude + 0.1),
        )
        bbox = ','.join(map(str, bounds))
        self.client.get(
            '/api/transport/pickup-points',
            params={**params, 'bbox': bbox},
            name='GET /api/transport/pickup-points [bbox]',
        )

    @task(18)
    def get_facets(self):
        params = self._cache_params()
        filters = []
        if self.category_ids:
            params['category_id'] = random.choice(self.category_ids)
            filters.append('category')
        if self.brand_ids and random.random() < 0.4:
            params['brand_id'] = random.choice(self.brand_ids)
            filters.append('brand')
        if self.attribute_filters and random.random() < 0.3:
            category_id, attribute_filter = random.choice(self.attribute_filters)
            params['category_id'] = category_id
            params['attribute'] = attribute_filter
            filters.append('attribute')
        self.client.get(
            '/api/catalog/facets',
            params=params,
            name=f'GET /api/catalog/facets [{CACHE_MODE} {"+".join(filters) or "all"}]',
        )

    @task(3)
    def get_facets_with_price_and_stock(self):
        if self.category_ids and self.min_prices:
            price = random.choice(self.min_prices)
            params = {
                **self._cache_params(),
                'category_id': random.choice(self.category_ids),
                'in_stock': 'true',
                'price_min': max(0, int(price * 0.8)),
                'price_max': int(price * 1.2),
            }
            self.client.get(
                '/api/catalog/facets',
                params=params,
                name=f'GET /api/catalog/facets [{CACHE_MODE} category+stock+price]',
            )

    @task(2)
    def get_facets_for_vehicle(self):
        if self.vehicle_filters:
            self.client.get(
                '/api/catalog/facets',
                params={**self._cache_params(), **random.choice(self.vehicle_filters)},
                name=f'GET /api/catalog/facets [{CACHE_MODE} vehicle]',
            )

    @task(8)
    def suggest_products_by_sku(self):
        source = random.choice(self.product_skus or SEARCH_QUERIES)
        self.client.get(
            '/api/catalog/products/suggest',
            params={'query': source[: max(2, min(5, len(source)))]},
            name='GET /api/catalog/products/suggest [sku prefix]',
        )

    @task(4)
    def suggest_products_by_name(self):
        source = random.choice(self.product_names or SEARCH_QUERIES).split()[0]
        self.client.get(
            '/api/catalog/products/suggest',
            params={'query': source[: max(2, min(8, len(source)))]},
            name='GET /api/catalog/products/suggest [name]',
        )

    @task(6)
    def get_product(self):
        if self.product_ids:
            product_id = random.choice(self.product_ids)
            self.client.get(
                f'/api/catalog/products/{product_id}',
                name='GET /api/catalog/products/{id}',
            )

    @task(5)
    def get_product_collections(self):
        if self.product_ids:
            self.client.get(
                f'/api/catalog/products/{random.choice(self.product_ids)}/collections',
                name='GET /api/catalog/products/{id}/collections',
            )

    @task(5)
    def get_sellers(self):
        response = self.client.get('/api/seller/sellers', name='GET /api/seller/sellers')
        sellers = _json(response)
        if isinstance(sellers, list):
            for seller in sellers:
                self._remember_seller(seller)

    @task(3)
    def get_sellers_by_tag(self):
        if self.seller_tag_slugs:
            self.client.get(
                '/api/seller/sellers',
                params={'tag': random.choice(self.seller_tag_slugs)},
                name='GET /api/seller/sellers [tag]',
            )

    @task(5)
    def get_seller(self):
        if self.seller_ids:
            response = self.client.get(
                f'/api/seller/sellers/{random.choice(self.seller_ids)}',
                name='GET /api/seller/sellers/{id}',
            )
            seller = _json(response)
            if isinstance(seller, dict):
                self._remember_seller(seller)

    @task(3)
    def search_sellers(self):
        if self.seller_names:
            self.client.get(
                '/api/seller/sellers/search',
                params={'q': random.choice(self.seller_names).split()[0], 'page': 1, 'page_size': 20},
                name='GET /api/seller/sellers/search',
            )

    @task(3)
    def get_seller_reviews(self):
        if self.seller_ids:
            self.client.get(
                f'/api/seller/sellers/{random.choice(self.seller_ids)}/reviews',
                params={'page': 1, 'page_size': 20},
                name='GET /api/seller/sellers/{id}/reviews',
            )

    @task(4)
    def get_cart(self):
        if self.authenticated:
            self.client.get('/api/user/cart', name='GET /api/user/cart [auth]')

    @task(3)
    def get_checkout_preview(self):
        if self.authenticated:
            self.client.get('/api/orders/checkout/preview', name='GET /api/orders/checkout/preview [auth]')

    @task(4)
    def get_favorites(self):
        if self.authenticated:
            params = {
                'sort': random.choice(('new', 'name', 'price', '-price')),
                'available': random.choice(('true', 'false')),
                'page': 1,
                'page_size': 20,
            }
            if self.product_names and random.random() < 0.5:
                params['q'] = random.choice(self.product_names).split()[0]
            self.client.get('/api/user/favorites', params=params, name='GET /api/user/favorites [auth filters]')

    @task(3)
    def get_favorite_sellers(self):
        if self.authenticated:
            self.client.get(
                '/api/user/favorites/sellers',
                params={'sort': random.choice(('new', 'name')), 'page': 1, 'page_size': 20},
                name='GET /api/user/favorites/sellers [auth]',
            )

    @task(3)
    def get_dashboard(self):
        if self.authenticated:
            self.client.get('/api/user/dashboard', name='GET /api/user/dashboard [auth]')

    @task(2)
    def get_product_vehicle_fitments(self):
        if self.product_ids:
            self.client.get(
                f'/api/catalog/products/{random.choice(self.product_ids)}/vehicle_fitments',
                name='GET /api/catalog/products/{id}/vehicle_fitments',
            )

    @task(4)
    def get_product_stocks(self):
        if self.product_ids:
            self.client.get(
                f'/api/catalog/products/{random.choice(self.product_ids)}/stocks',
                params={'quantity': random.choice((1, 2, 5))},
                name='GET /api/catalog/products/{id}/stocks',
            )

    @task(2)
    def get_product_stocks_by_city(self):
        if self.product_ids and self.city_ids:
            self.client.get(
                f'/api/catalog/products/{random.choice(self.product_ids)}/stocks',
                params={'city_id': random.choice(self.city_ids), 'quantity': 1},
                name='GET /api/catalog/products/{id}/stocks [city distance]',
            )

    @task(8)
    def get_categories(self):
        self.client.get(
            '/api/catalog/categories',
            params=self._cache_params(),
            name=f'GET /api/catalog/categories [{CACHE_MODE}]',
        )

    @task(3)
    def get_category_attributes(self):
        if self.category_ids:
            self.client.get(
                f'/api/catalog/categories/{random.choice(self.category_ids)}/attributes',
                params=self._cache_params(),
                name=f'GET /api/catalog/categories/{{id}}/attributes [{CACHE_MODE}]',
            )

    @task(2)
    def search_categories(self):
        query = random.choice(self.category_names or SEARCH_QUERIES)
        self.client.get(
            '/api/catalog/categories',
            params={'query': query},
            name='GET /api/catalog/categories?query=',
        )

    @task(3)
    def get_brands(self):
        self.client.get(
            '/api/catalog/brands',
            params=self._cache_params(),
            name=f'GET /api/catalog/brands [{CACHE_MODE}]',
        )

    @task(2)
    def get_brands_by_category(self):
        if self.category_ids:
            self.client.get(
                '/api/catalog/brands',
                params={**self._cache_params(), 'category_id': random.choice(self.category_ids)},
                name=f'GET /api/catalog/brands [{CACHE_MODE} category]',
            )

    @task(3)
    def get_part_types(self):
        params = self._cache_params()
        if self.category_ids and random.random() < 0.5:
            params['category_id'] = random.choice(self.category_ids)
        self.client.get(
            '/api/catalog/part_types',
            params=params,
            name=f'GET /api/catalog/part_types [{CACHE_MODE}]',
        )

    @task(2)
    def search_part_types(self):
        self.client.get(
            '/api/catalog/part_types',
            params={'query': random.choice(SEARCH_QUERIES)},
            name='GET /api/catalog/part_types?query=',
        )

    @task(2)
    def get_system_constants(self):
        self.client.get(
            '/api/system/constants',
            name='GET /api/system/constants',
        )

    @task(1)
    def get_part_type(self):
        if self.part_type_ids:
            self.client.get(
                f'/api/catalog/part_types/{random.choice(self.part_type_ids)}/',
                params=self._cache_params(),
                name=f'GET /api/catalog/part_types/{{id}} [{CACHE_MODE}]',
            )


class DeliveryEstimateUser(HttpUser):
    """Измеряет расчёт сроков без резервирования и внешних вызовов"""

    abstract = not bool(ESTIMATE_CASES)
    weight = 2
    wait_time = between(0.5, 1.5)

    def on_start(self):
        self.client.verify = VERIFY_TLS

    @task
    def estimate_delivery(self):
        case = random.choice(ESTIMATE_CASES)
        with self.client.post(
            '/api/orders/checkout/delivery-estimate',
            json=case['payload'],
            name=f'POST /api/orders/checkout/delivery-estimate [{case["name"]}]',
            catch_response=True,
        ) as response:
            if response.status_code != 200:
                return
            data = _json(response)
            required = {'ready_at', 'estimate_min', 'estimate_max', 'is_estimate', 'missing_reasons'}
            if not isinstance(data, dict) or not required.issubset(data):
                response.failure('Неверная структура ETA')
            elif bool(data['estimate_min'] and data['estimate_max']) != case['expected_known']:
                response.failure('Известность срока не соответствует сценарию')


class SeoCrawlerUser(HttpUser):
    """Имитирует редкий, но тяжёлый трафик поисковых роботов"""

    weight = 1
    wait_time = between(1.0, 3.0)

    def on_start(self):
        self.client.verify = VERIFY_TLS
        self.client.headers['User-Agent'] = 'Googlebot/2.1 (+https://www.google.com/bot.html)'

    @task(2)
    def get_robots_txt(self):
        self.client.get('/robots.txt', name='GET /robots.txt')

    @task(4)
    def get_sitemap_index(self):
        self.client.get('/sitemap.xml', name='GET /sitemap.xml')

    @task(2)
    def get_sitemap_section(self):
        section = random.choice(SEO_SITEMAP_SECTIONS)
        self.client.get(
            f'/sitemap-{section}.xml',
            params={'p': 1},
            name=f'GET /sitemap-{section}.xml',
        )

    @task(2)
    def get_llms_txt(self):
        self.client.get('/llms.txt', name='GET /llms.txt')

    @task(1)
    def get_health_live(self):
        self.client.get('/api/health/live', name='GET /api/health/live')

    @task(1)
    def get_health_ready(self):
        self.client.get('/api/health/ready', name='GET /api/health/ready')


@events.quitting.add_listener
def enforce_thresholds(environment, **_kwargs):
    """Проверяет общий результат и отдельные endpoints с достаточным числом запросов"""
    stats = environment.stats.total
    p95 = stats.get_response_time_percentile(0.95) or 0
    if not stats.num_requests or stats.fail_ratio > MAX_FAILURE_RATIO or p95 > MAX_P95_MS:
        environment.process_exit_code = 1
    for entry in environment.stats.entries.values():
        if entry.num_requests < MIN_ENDPOINT_REQUESTS:
            continue
        endpoint_p95 = entry.get_response_time_percentile(0.95) or 0
        if entry.fail_ratio > MAX_FAILURE_RATIO or endpoint_p95 > MAX_ENDPOINT_P95_MS:
            logger.error(
                'Порог превышен: %s %s, p95=%s, failures=%.3f', entry.method, entry.name, endpoint_p95, entry.fail_ratio
            )
            environment.process_exit_code = 1
