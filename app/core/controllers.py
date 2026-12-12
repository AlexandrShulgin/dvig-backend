from typing import Literal

from json import dumps
from uuid import UUID

from django.db import connections
from django.conf import settings
from django.http import HttpResponse
from django.db.utils import OperationalError
from django.db.models import Q, Count, Prefetch
from django.core.cache import cache
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.middleware.csrf import get_token
from django.views.decorators.csrf import csrf_protect, ensure_csrf_cookie

from PIL import UnidentifiedImageError
from requests import request as requests_request
from constance import config
from uuid_utils import uuid7

from common.api import convert_sets, cache_response
from geo.models import City
from order.models import Order, OrderItem, OrderStatusChoices
from utils.hashing import get_hash
from catalog.models import Picture
from payment.models import OrderPayment
from project.constance import CONSTANCE_PUBLIC_CACHE_KEY, CONSTANCE_PUBLIC_CACHE_TTL
from project.throttling import ServiceScopedAnonRateThrottle

from .models import CartItem, FavoriteItem, FavoriteSeller, filter_by_email
from .schemas import (
    CartSchema,
    UserSchema,
    CartItemInput,
    CartItemsInput,
    FavoritesSchema,
    CheckUniqueInput,
    SharedCartSchema,
    UserUpdateSchema,
    CheckUniqueOutput,
    FavoriteItemInput,
    FavoriteSellerInput,
    UserDashboardSchema,
    RecentlyViewedSchema,
    CartItemQuantityInput,
    FavoriteSellersSchema,
)
from .services import shopping

from ninja import File, Form, UploadedFile
from ninja_extra import route, api_controller
from ninja.errors import HttpError
from ninja.security import django_auth
from ninja.decorators import decorate_view
from ninja_extra.permissions import IsAdminUser


User = get_user_model()


def _scoped_anon_throttle(rate: str, scope: str) -> ServiceScopedAnonRateThrottle:
    throttle = ServiceScopedAnonRateThrottle(rate)
    throttle.scope = scope
    return throttle


DADATA_THROTTLES = (
    _scoped_anon_throttle('5/s', 'dadata_burst'),
    _scoped_anon_throttle('180/h', 'dadata_hour'),
)
CHECK_UNIQUE_THROTTLES = (
    _scoped_anon_throttle('10/m', 'check_unique_minute'),
    _scoped_anon_throttle('100/h', 'check_unique_hour'),
)


def _check_database() -> None:
    """Проверка базы данных"""

    try:
        with connections['default'].cursor() as cursor:
            cursor.execute('SELECT 1')
    except OperationalError as exc:
        raise HttpError(status_code=503, message='database_unavailable') from exc


def _check_cache() -> None:
    """Проверка кеша"""

    cache_key: str = f'healthcheck-{uuid7().hex}'
    cache.set(key=cache_key, value='ok', timeout=5)
    if cache.get(key=cache_key) != 'ok':
        raise HttpError(status_code=503, message='cache_unavailable')


@api_controller('/health', tags=['health'])
class HealthController:
    """Проверка состояния приложения"""

    @route.get(path='/live', summary='Проверка работоспособности сервера', tags=['health'])
    def get_live(self):
        """Проверка доступности сервера"""

        return HttpResponse(content='OK', status=200)

    @route.get(path='/ready', summary='Проверка готовности сервера принимать запросы', tags=['health'])
    def get_ready(self):
        """Проверка доступности redis, database, etc..."""

        _check_cache()
        _check_database()

        return HttpResponse(content='OK', status=200)


@api_controller('/system', tags=['system'])
class SystemController:
    """Системные методы"""

    @route.get(path='/trigger_error', summary='Вызов ошибки, для проверки', tags=['system'], permissions=[IsAdminUser])
    def get_trigger_error(self):
        """Вызов ошибки ZeroDivisionError"""

        division_by_zero = 1 / 0  # noqa: F841

    @route.get(path='/constants', summary='Получение текущих настроек', tags=['system'])
    @decorate_view(
        cache_response(
            CONSTANCE_PUBLIC_CACHE_TTL,
            key=CONSTANCE_PUBLIC_CACHE_KEY,
            stampede_protection=True,
        )
    )
    def get_constants(self):
        """Получение доступных текущих значений из constance"""

        constants: dict = {}

        # Значения из настроек
        for key in settings.SETTINGS_PUBLIC_KEYS:
            constants[key] = getattr(settings, key)

        # Значения из constance
        for key in settings.CONSTANCE_PUBLIC_KEYS:
            constants[key] = getattr(config, key)

        return convert_sets(constants)

    @route.get(path='/csrf', summary='Получение CSRF cookie', tags=['system'])
    @decorate_view(ensure_csrf_cookie)
    def get_csrf(self, request):
        """Выдаёт csrf cookie для первого POST из frontend-приложения"""

        return {'csrfToken': get_token(request)}

    @route.get(
        path='/clear_cache',
        summary='Отчистка redis кеша',
        tags=['system'],
        permissions=[IsAdminUser],
        auth=django_auth,
    )
    def get_clear_cache(self):
        """Отчистка кеша redis"""

        return HttpResponse(content=f'Deleted {cache.delete_pattern("*")} keys!', status=200)


@api_controller('/dadata', tags=['dadata'])
class DaDataController:
    """Прокси для работы с DaData"""

    DADATA_CACHE_ON: bool = True

    @staticmethod
    def generate_cache_key(method: str, api_method: str, get_params: dict, body: bytes) -> str:
        """Формирование ключа для кеширования результата"""

        return 'dadata_proxy:' + get_hash(
            data=(
                method,
                api_method,
                dumps(get_params, sort_keys=True),
                body.decode('utf-8') if body else '',
            )
        )

    @staticmethod
    def dadata_request(method: str, api_method: str, body: bytes, params: dict):
        """Отправка запроса в DaData"""

        headers: dict = {'Accept': 'application/json', 'Authorization': f'Token {settings.DADATA_API_TOKEN}'}

        if api_method.startswith('suggest/'):
            base_url: str = 'https://suggestions.dadata.ru/suggestions/api/4_1/rs/'
        elif api_method.startswith('clean/'):
            if not settings.DADATA_API_SECRET:
                raise ValueError('DADATA_API_SECRET not configured')

            base_url: str = 'https://cleaner.dadata.ru/api/v1/'
            headers['X-Secret'] = settings.DADATA_API_SECRET
        else:
            raise ValueError('Invalid method prefix')

        if body:
            headers['Content-Type'] = 'application/json'

        response = requests_request(
            method=method,
            url=base_url + api_method,
            headers=headers,
            data=body if method == 'POST' else None,
            params=params if method == 'GET' else None,
            timeout=10,
        )

        content = response.json() if 'application/json' in response.headers.get('Content-Type', '') else response.text

        return {'content': content, 'status': response.status_code}

    def dadata_proxy_method(self, request, api_method: str):
        """Проксирование запроса"""

        if request.method not in ['GET', 'POST']:
            raise HttpError(status_code=400, message='Only GET and POST allowed')

        cache_key: str = self.generate_cache_key(request.method, api_method, request.GET.dict(), request.body)

        if self.DADATA_CACHE_ON:
            cached = cache.get(cache_key)
            if cached:
                return cached

        try:
            response = self.dadata_request(
                method=request.method, api_method=api_method, body=request.body, params=request.GET.dict()
            )
        except ValueError as error:
            raise HttpError(status_code=400, message=str(error)) from error
        except Exception as error:
            raise HttpError(status_code=502, message='Upstream error') from error

        if self.DADATA_CACHE_ON and response['status'] == 200:
            cache_timeout: int = int(getattr(settings, 'DADATA_CACHE_TIMEOUT', 60 * 15))
            cache.set(cache_key, response, cache_timeout)

        return response

    @route.get(path='/{path:api_method}', summary='Проксирование GET запросов', throttle=DADATA_THROTTLES)
    def get_proxy_method(self, request, api_method: str):
        return self.dadata_proxy_method(request, api_method)

    @route.post(path='/{path:api_method}', summary='Проксирование POST запросов', throttle=DADATA_THROTTLES)
    def post_proxy_method(self, request, api_method: str):
        return self.dadata_proxy_method(request, api_method)


@api_controller('/user', tags=['user'])
class UserController:
    """Методы работы с пользователем"""

    @route.get(
        path='/me',
        summary='Получение информаций о текущем пользователе',
        response=UserSchema,
        tags=['user'],
        auth=django_auth,
    )
    def get_me(self, request):
        return request.user

    @route.get(
        path='/dashboard',
        summary='Сводка кабинета пользователя',
        response=UserDashboardSchema,
        auth=django_auth,
    )
    def get_dashboard(self, request):
        """Счётчики, последний активный заказ и десять последних купленных товаров"""

        user = request.user
        terminal_statuses = (OrderStatusChoices.COMPLETED, OrderStatusChoices.CANCELED)
        orders = Order.objects.filter(customer=user)
        order_counts = orders.aggregate(
            orders=Count('id'),
            active_orders=Count('id', filter=~Q(status__in=terminal_statuses)),
        )
        purchased_products_queryset = shopping.purchased_products_queryset(user)
        purchased_products = list(purchased_products_queryset[:10])
        active_order = (
            orders.exclude(status__in=terminal_statuses)
            .select_related('city', 'store', 'network_pickup_point')
            .prefetch_related(
                Prefetch(
                    'items',
                    queryset=OrderItem.objects.select_related('product', 'product__brand')
                    .prefetch_related(
                        Prefetch(
                            'product__pictures',
                            queryset=Picture.objects.filter(is_active=True).order_by('sort_order', 'id'),
                            to_attr='prefetched_pictures',
                        )
                    )
                    .order_by('id'),
                ),
                Prefetch('payments', queryset=OrderPayment.objects.order_by('-created_at')),
            )
            .annotate(items_count=Count('items', distinct=True))
            .order_by('-updated_at', '-id')
            .first()
        )

        return {
            'counters': {
                **order_counts,
                'cart_items': CartItem.objects.filter(user=user).count(),
                'favorite_products': FavoriteItem.objects.filter(user=user).count(),
                'favorite_sellers': FavoriteSeller.objects.filter(user=user).count(),
                'purchased_products': purchased_products_queryset.count(),
            },
            'active_order': active_order,
            'purchased_products': purchased_products,
        }

    @route.post(
        path='/me',
        summary='Обновление информаций о текущем пользователе',
        response=UserSchema,
        tags=['user'],
        auth=django_auth,
    )
    def post_me(
        self,
        request,
        data: Form[UserUpdateSchema | None] = None,
        avatar: File[UploadedFile | None] = None,
    ):
        user = request.user
        update_fields: list[str] = []

        if data is not None:
            payload = data.model_dump(exclude_unset=True)

            for field in ('last_name', 'first_name', 'middle_name'):
                if field not in payload:
                    continue

                value = payload[field]
                if getattr(user, field) != value:
                    setattr(user, field, value)
                    update_fields.append(field)

            if 'gender' in payload and user.gender != payload['gender']:
                user.gender = payload['gender']
                update_fields.append('gender')

            if 'birthday' in payload and payload['birthday'] is not None:
                birthday = payload['birthday']
                if user.birthday and user.birthday != birthday:
                    raise HttpError(status_code=400, message='Дата рождения уже установлена')

                if not user.birthday:
                    user.birthday = birthday
                    update_fields.append('birthday')

            if 'city_id' in payload:
                city_id = payload['city_id']
                if city_id is not None and not City.objects.filter(id=city_id).exists():
                    raise HttpError(status_code=400, message='Город не найден')

                if user.city_id != city_id:
                    user.city_id = city_id
                    update_fields.append('city')

        if avatar is not None:
            try:
                user._meta.get_field('avatar').run_validators(avatar)
            except ValidationError as error:
                raise HttpError(status_code=400, message=error.messages[0]) from error

            user.avatar = avatar
            update_fields.append('avatar')

        if update_fields:
            try:
                user.save(update_fields=update_fields)
            except (ValidationError, UnidentifiedImageError, OSError) as error:
                raise HttpError(status_code=400, message='Некорректный файл') from error

        return user

    @route.post(
        path='/check-unique',
        summary='Проверка уникальности username, email, phone',
        response=CheckUniqueOutput,
        throttle=CHECK_UNIQUE_THROTTLES,
    )
    def check_unique(self, request, data: CheckUniqueInput):
        """Проверка доступности значений, следует проверять перед регистрацией"""

        # TODO: Продумать что тут сделать что б не протекали пользовательские данные

        result = CheckUniqueOutput()
        if data.email is not None:
            result.email_available = not filter_by_email(User.objects, data.email).exists()
        if data.phone is not None:
            result.phone_available = not User.objects.filter(phone=data.phone).exists()
        if data.username is not None:
            result.username_available = not User.objects.filter(username__iexact=data.username).exists()

        return result

    @route.get(path='/cart', summary='Получить корзину', response=CartSchema, tags=['user', 'cart'])
    def get_cart(self, request, city_id: int | None = None):
        """Корзина текущего пользователя или гостя.

        Гостевая корзина живёт в сессии (нужны cookies) и автоматически
        сливается с корзиной пользователя при логине. Ответ содержит позиции,
        группы продавцов, суммы до и после скидки и доступность. Позиция
        привязана к stock_item — конкретному складу и цене товара.
        """
        from catalog.availability import get_catalog_city

        city = get_catalog_city(city_id)
        return shopping.add_cart_city_context(shopping.get_cart(request), city=city)

    @route.post(path='/cart/items', summary='Добавить товар в корзину', response=CartSchema, tags=['user', 'cart'])
    @decorate_view(csrf_protect)
    def post_cart_item(self, request, data: CartItemInput, city_id: int | None = None):
        """Добавляет позицию в корзину или увеличивает количество существующей.

        `stock_item_id` берите из `GET catalog/products/{id}/stocks`.
        Ошибки 400: количество превышает доступный остаток, лимит корзины
        (64 позиции). 404 — остаток не найден или неактивен. Возвращает
        всю корзину.
        """
        from catalog.availability import get_catalog_city

        city = get_catalog_city(city_id)
        cart = shopping.add_cart_item(
            request,
            stock_item_id=data.stock_item_id,
            quantity=data.quantity,
        )
        return shopping.add_cart_city_context(cart, city=city)

    @route.post('/cart/items/batch', response=CartSchema, tags=['user', 'cart'])
    @decorate_view(csrf_protect)
    def post_cart_items(self, request, data: CartItemsInput, city_id: int | None = None):
        """Атомарно добавляет явно выбранные предложения без автоматического распределения"""
        from catalog.availability import get_catalog_city

        city = get_catalog_city(city_id)
        cart = shopping.add_cart_items(request, additions=[(item.stock_item_id, item.quantity) for item in data.items])
        return shopping.add_cart_city_context(cart, city=city)

    @route.patch(
        path='/cart/items/{stock_item_id}',
        summary='Изменить количество товара в корзине',
        response=CartSchema,
        tags=['user', 'cart'],
    )
    @decorate_view(csrf_protect)
    def patch_cart_item(self, request, stock_item_id: int, data: CartItemQuantityInput, city_id: int | None = None):
        """Устанавливает количество позиции (не прибавляет к текущему).

        400 — превышение доступного остатка; 404 — позиции нет в корзине.
        Возвращает всю корзину.
        """
        from catalog.availability import get_catalog_city

        city = get_catalog_city(city_id)
        cart = shopping.update_cart_item(request, stock_item_id=stock_item_id, quantity=data.quantity)
        return shopping.add_cart_city_context(cart, city=city)

    @route.delete(
        path='/cart/items/{stock_item_id}',
        summary='Удалить товар из корзины',
        response=CartSchema,
        tags=['user', 'cart'],
    )
    @decorate_view(csrf_protect)
    def delete_cart_item(self, request, stock_item_id: int, city_id: int | None = None):
        """Удаляет позицию из корзины. Идемпотентно: если позиции нет — просто вернёт корзину."""
        from catalog.availability import get_catalog_city

        city = get_catalog_city(city_id)
        return shopping.add_cart_city_context(
            shopping.delete_cart_item(request, stock_item_id=stock_item_id), city=city
        )

    @route.delete(path='/cart', summary='Очистить корзину', response=CartSchema, tags=['user', 'cart'])
    @decorate_view(csrf_protect)
    def delete_cart(self, request):
        """Полностью очищает корзину. Возвращает пустую корзину."""
        return shopping.clear_cart(request)

    @route.post(
        path='/cart/shares',
        summary='Создать ссылку на снимок корзины',
        response=SharedCartSchema,
        tags=['user', 'cart'],
    )
    @decorate_view(csrf_protect)
    def post_cart_share(self, request):
        """Создаёт публичный снимок текущей корзины на ограниченный срок"""
        return shopping.create_cart_share(request)

    @route.get(
        path='/cart/shares/{token}',
        summary='Получить общую корзину',
        response=SharedCartSchema,
        tags=['user', 'cart'],
    )
    def get_cart_share(self, request, token: UUID):
        """Возвращает публичный снимок корзины по UUID без авторизации"""
        return shopping.get_shared_cart(token)

    @route.post(
        path='/cart/shares/{token}/items',
        summary='Добавить общую корзину в свою',
        response=CartSchema,
        tags=['user', 'cart'],
    )
    @decorate_view(csrf_protect)
    def post_cart_share_items(self, request, token: UUID, city_id: int | None = None):
        """Атомарно добавляет все позиции общей корзины в текущую"""
        from catalog.availability import get_catalog_city

        city = get_catalog_city(city_id)
        return shopping.add_cart_city_context(shopping.add_shared_cart_items(request, token=token), city=city)

    @route.get(path='/favorites', summary='Получить избранное', response=FavoritesSchema, tags=['user', 'favorites'])
    def get_favorites(
        self,
        request,
        q: str | None = None,
        sort: Literal['new', 'old', 'name', '-name', 'price', '-price'] = 'new',
        available: bool | None = None,
        page: int = 1,
        page_size: int = 20,
    ):
        """Избранное пользователя или гостя (сессия); при логине сливается автоматически.

        В отличие от корзины позиция привязана к товару (product_id), а не к складу.
        """
        return shopping.get_favorites(
            request,
            q=q,
            sort=sort,
            available=available,
            page=page,
            page_size=page_size,
        )

    @route.post(
        path='/favorites/items',
        summary='Добавить товар в избранное',
        response=FavoritesSchema,
        tags=['user', 'favorites'],
    )
    @decorate_view(csrf_protect)
    def post_favorite_item(self, request, data: FavoriteItemInput):
        """Добавляет товар в избранное (повторное добавление безвредно).

        400 — лимит 64 товара; 404 — товар не найден или неактивен.
        Возвращает всё избранное.
        """
        return shopping.add_favorite_item(request, product_id=data.product_id)

    @route.delete(
        path='/favorites/items/{product_id}',
        summary='Удалить товар из избранного',
        response=FavoritesSchema,
        tags=['user', 'favorites'],
    )
    @decorate_view(csrf_protect)
    def delete_favorite_item(self, request, product_id: int):
        return shopping.delete_favorite_item(request, product_id=product_id)

    @route.get(
        path='/favorites/sellers',
        summary='Получить избранных продавцов',
        response=FavoriteSellersSchema,
        tags=['user', 'favorites'],
    )
    def get_favorite_sellers(
        self,
        request,
        q: str | None = None,
        sort: Literal['new', 'old', 'name', '-name'] = 'new',
        available: bool | None = None,
        page: int = 1,
        page_size: int = 20,
    ):
        return shopping.get_favorite_sellers(
            request,
            q=q,
            sort=sort,
            available=available,
            page=page,
            page_size=page_size,
        )

    @route.post(
        path='/favorites/sellers',
        summary='Добавить продавца в избранное',
        response=FavoriteSellersSchema,
        tags=['user', 'favorites'],
    )
    @decorate_view(csrf_protect)
    def post_favorite_seller(self, request, data: FavoriteSellerInput):
        return shopping.add_favorite_seller(request, seller_id=data.seller_id)

    @route.delete(
        path='/favorites/sellers/{seller_id}',
        summary='Удалить продавца из избранного',
        response=FavoriteSellersSchema,
        tags=['user', 'favorites'],
    )
    @decorate_view(csrf_protect)
    def delete_favorite_seller(self, request, seller_id: int):
        return shopping.delete_favorite_seller(request, seller_id=seller_id)

    @route.delete(path='/favorites', summary='Очистить избранное', response=FavoritesSchema, tags=['user', 'favorites'])
    @decorate_view(csrf_protect)
    def delete_favorites(self, request):
        """Очищает избранные товары и продавцов"""
        return shopping.clear_favorites(request)

    @route.get(
        path='/recently-viewed',
        summary='Получить недавно просмотренные товары',
        response=RecentlyViewedSchema,
        tags=['user', 'recently-viewed'],
    )
    def get_recently_viewed(self, request):
        """До 50 активных товаров, от последнего просмотренного к самому старому"""
        return shopping.get_recently_viewed(request)
