from uuid import UUID
from datetime import timedelta
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone
from django.db.models import F, Q, Max, Prefetch
from django.contrib.auth import get_user_model

from constance import config
from uuid_utils import uuid7

from catalog.oem import oem_partial_filter
from core.models import CartItem, SharedCart, FavoriteItem, FavoriteSeller, SharedCartItem, RecentlyViewedItem
from common.locks import redis_lock, LockNotAcquiredError
from order.models import OrderStatusChoices, OrderItemStatusChoices
from seller.models import Seller
from catalog.models import Picture, Product, ProductStock

from ninja.errors import HttpError


User = get_user_model()

FAVORITES_PAGE_SIZE = 20
SHOPPING_GUEST_SESSION_KEY = 'shopping_guest_key'


def purchased_products_queryset(user):
    """Купленные товары пользователя, последние покупки первыми"""

    accepted_statuses = (OrderItemStatusChoices.PENDING, OrderItemStatusChoices.CONFIRMED)
    purchase_filter = Q(
        items__order__customer=user,
        items__order__status=OrderStatusChoices.COMPLETED,
        items__status__in=accepted_statuses,
    )
    return (
        Product.objects.filter(purchase_filter)
        .select_related('seller', 'brand')
        .prefetch_related(
            Prefetch(
                'stock_items',
                queryset=ProductStock.objects.filter(is_active=True, warehouse__is_active=True).select_related(
                    'warehouse',
                    'warehouse__seller_branch__city',
                    'warehouse__seller_branch__city__region',
                ),
            ),
            Prefetch(
                'pictures',
                queryset=Picture.objects.filter(is_active=True).order_by('sort_order', 'id'),
                to_attr='prefetched_pictures',
            ),
        )
        .annotate(last_purchased_at=Max('items__order__completed_at', filter=purchase_filter))
        .order_by('-last_purchased_at', '-id')
    )


@dataclass(frozen=True)
class ShoppingOwner:
    user: User | None = None
    guest_key: str | None = None

    @property
    def is_empty(self) -> bool:
        return self.user is None and self.guest_key is None

    @property
    def lock_key(self) -> str:
        if self.user is not None:
            return f'shopping:user:{self.user.pk}'
        return f'shopping:guest:{self.guest_key}'

    @property
    def filters(self) -> dict:
        if self.user is not None:
            return {'user': self.user, 'guest_key__isnull': True}
        return {'user__isnull': True, 'guest_key': self.guest_key}

    @property
    def create_kwargs(self) -> dict:
        if self.user is not None:
            return {'user': self.user}
        return {'guest_key': self.guest_key}


def get_shopping_owner(request, *, create_guest: bool = False) -> ShoppingOwner:
    user = getattr(request, 'user', None)
    if user and user.is_authenticated:
        return ShoppingOwner(user=user)

    guest_key = request.session.get(SHOPPING_GUEST_SESSION_KEY)
    if not guest_key and create_guest:
        guest_key = uuid7().hex
        request.session[SHOPPING_GUEST_SESSION_KEY] = guest_key
        request.session.modified = True

    return ShoppingOwner(guest_key=guest_key) if guest_key else ShoppingOwner()


def _run_locked(owner: ShoppingOwner, func):
    try:
        with redis_lock(owner.lock_key, timeout=30, blocking=True, blocking_timeout=5):
            return func()
    except LockNotAcquiredError as exc:
        raise HttpError(status_code=409, message='Не удалось заблокировать корзину') from exc


def _cart_queryset(owner: ShoppingOwner):
    if owner.is_empty:
        return CartItem.objects.none()

    return _cart_items_queryset(CartItem.objects.filter(**owner.filters)).order_by('-created_at', '-id')


def _cart_items_queryset(queryset):
    return queryset.select_related(
        'stock_item',
        'stock_item__product',
        'stock_item__product__seller',
        'stock_item__product__brand',
        'stock_item__product__category',
        'stock_item__product__part_type',
        'stock_item__product__part_type__category',
        'stock_item__warehouse',
        'stock_item__warehouse__seller_branch__city__region',
    ).prefetch_related(
        Prefetch(
            'stock_item__product__pictures',
            queryset=Picture.objects.filter(is_active=True).order_by('sort_order', 'id'),
            to_attr='prefetched_pictures',
        )
    )


def _favorite_queryset(
    owner: ShoppingOwner,
    *,
    q: str | None = None,
    sort: str = 'new',
    available: bool | None = None,
):
    if owner.is_empty:
        return FavoriteItem.objects.none()

    queryset = (
        FavoriteItem.objects.filter(**owner.filters)
        .select_related(
            'product',
            'product__seller',
            'product__brand',
            'product__category',
            'product__part_type',
            'product__part_type__category',
        )
        .prefetch_related(
            Prefetch(
                'product__pictures',
                queryset=Picture.objects.filter(is_active=True).order_by('sort_order', 'id'),
                to_attr='prefetched_pictures',
            )
        )
    )
    query = (q or '').strip()
    if len(query) > 100:
        raise HttpError(status_code=400, message='Поисковый запрос не должен превышать 100 символов')
    if query:
        queryset = queryset.filter(
            Q(product__name__icontains=query)
            | Q(product__sku__icontains=query)
            | oem_partial_filter(query, prefix='product__')
            | Q(product__brand__name__icontains=query)
            | Q(product__seller__name__icontains=query)
        )
    if available is True:
        queryset = queryset.filter(product__is_active=True, product__seller__is_active=True, product__in_stock=True)
    elif available is False:
        queryset = queryset.exclude(product__is_active=True, product__seller__is_active=True, product__in_stock=True)

    ordering = {
        'new': ('-updated_at', '-id'),
        'old': ('updated_at', 'id'),
        'name': ('product__name', 'id'),
        '-name': ('-product__name', '-id'),
        'price': (F('product__min_price').asc(nulls_last=True), 'id'),
        '-price': (F('product__min_price').desc(nulls_last=True), '-id'),
    }.get(sort)
    if ordering is None:
        raise HttpError(status_code=400, message='Неизвестная сортировка избранного')
    return queryset.order_by(*ordering)


def _favorite_seller_queryset(
    owner: ShoppingOwner,
    *,
    q: str | None = None,
    sort: str = 'new',
    available: bool | None = None,
):
    if owner.is_empty:
        return FavoriteSeller.objects.none()

    queryset = FavoriteSeller.objects.filter(**owner.filters).select_related('seller')
    query = (q or '').strip()
    if len(query) > 100:
        raise HttpError(status_code=400, message='Поисковый запрос не должен превышать 100 символов')
    if query:
        queryset = queryset.filter(seller__name__icontains=query)
    if available is not None:
        queryset = queryset.filter(seller__is_active=available)

    ordering = {
        'new': ('-updated_at', '-id'),
        'old': ('updated_at', 'id'),
        'name': ('seller__name', 'id'),
        '-name': ('-seller__name', '-id'),
    }.get(sort)
    if ordering is None:
        raise HttpError(status_code=400, message='Неизвестная сортировка избранных продавцов')
    return queryset.order_by(*ordering)


def _cart_payload(owner: ShoppingOwner) -> dict:
    return _cart_payload_from_items(list(_cart_queryset(owner)))


def _cart_payload_from_items(items: list) -> dict:
    item_payloads = []
    groups_by_seller: dict[int, dict] = {}
    warnings: list[str] = []

    for item in items:
        stock_item = item.stock_item
        product = stock_item.product
        seller = product.seller
        stock_is_active = (
            stock_item.is_active and product.is_active and seller.is_active and stock_item.warehouse.is_active
        )
        available_qty = stock_item.available_qty if stock_is_active else 0
        is_available = 0 < item.quantity <= available_qty
        unit_discount = (stock_item.old_price or stock_item.price) - stock_item.price
        item_payload = {
            'id': item.id,
            'stock_item': stock_item,
            'stock_item_id': stock_item.id,
            'product': product,
            'product_id': product.id,
            'product_name': product.name,
            'quantity': item.quantity,
            'price': stock_item.price,
            'old_price': stock_item.old_price,
            'available_qty': available_qty,
            'is_available': is_available,
            'unit_discount': unit_discount,
            'line_subtotal': (stock_item.old_price or stock_item.price) * item.quantity,
            'line_discount': unit_discount * item.quantity,
            'line_total': stock_item.price * item.quantity,
            'created_at': item.created_at,
            'updated_at': item.updated_at,
        }
        item_payloads.append(item_payload)

        group = groups_by_seller.setdefault(
            seller.id,
            {
                'seller': seller,
                'seller_id': seller.id,
                'seller_name': seller.name,
                'items': [],
                'items_count': 0,
                'total_quantity': 0,
                'subtotal': 0,
                'discount': 0,
                'total': 0,
                'is_available': True,
            },
        )
        group['items'].append(item_payload)
        group['items_count'] += 1
        group['total_quantity'] += item.quantity
        group['is_available'] = group['is_available'] and is_available
        if is_available:
            group['subtotal'] += item_payload['line_subtotal']
            group['discount'] += item_payload['line_discount']
            group['total'] += item_payload['line_total']
        elif available_qty <= 0:
            warnings.append(f'Товар «{product.name}» закончился и не попадёт в заказ')
        else:
            warnings.append(f'Товара «{product.name}» доступно только {available_qty} шт. из {item.quantity}')

    groups = list(groups_by_seller.values())
    if len(groups) > 1:
        warnings.append('Корзина будет разбита на несколько заказов — по одному на продавца')

    unavailable_items_count = sum(not item['is_available'] for item in item_payloads)
    return {
        'items': item_payloads,
        'groups': groups,
        'items_count': len(item_payloads),
        'total_quantity': sum(item.quantity for item in items),
        'unavailable_items_count': unavailable_items_count,
        'subtotal': sum(group['subtotal'] for group in groups),
        'discount': sum(group['discount'] for group in groups),
        'total': sum(group['total'] for group in groups),
        'can_checkout': bool(item_payloads) and not unavailable_items_count,
        'warnings': warnings,
    }


def _paginated_payload(queryset, *, page: int, page_size: int) -> dict:
    if page < 1 or not 1 <= page_size <= config.SHOPPING_FAVORITE_ITEMS_LIMIT:
        raise HttpError(status_code=400, message='Некорректные параметры пагинации')

    items_count = queryset.count()
    offset = (page - 1) * page_size
    return {
        'items': list(queryset[offset : offset + page_size]),
        'items_count': items_count,
        'page': page,
        'page_size': page_size,
        'pages_count': (items_count + page_size - 1) // page_size,
    }


def _favorites_payload(
    owner: ShoppingOwner,
    *,
    q: str | None = None,
    sort: str = 'new',
    available: bool | None = None,
    page: int = 1,
    page_size: int | None = None,
) -> dict:
    if page_size is None:
        page_size = min(64, config.SHOPPING_FAVORITE_ITEMS_LIMIT)
    return _paginated_payload(
        _favorite_queryset(owner, q=q, sort=sort, available=available),
        page=page,
        page_size=page_size,
    )


def _favorite_sellers_payload(
    owner: ShoppingOwner,
    *,
    q: str | None = None,
    sort: str = 'new',
    available: bool | None = None,
    page: int = 1,
    page_size: int = FAVORITES_PAGE_SIZE,
) -> dict:
    return _paginated_payload(
        _favorite_seller_queryset(owner, q=q, sort=sort, available=available),
        page=page,
        page_size=page_size,
    )


def _get_stock_item(stock_item_id: int) -> ProductStock:
    try:
        return ProductStock.objects.select_related(
            'product',
            'product__seller',
            'product__brand',
            'product__category',
            'product__part_type',
            'product__part_type__category',
            'warehouse',
        ).get(
            id=stock_item_id,
            is_active=True,
            product__is_active=True,
            product__seller__is_active=True,
            warehouse__is_active=True,
        )
    except ProductStock.DoesNotExist as exc:
        raise HttpError(status_code=404, message='Остаток товара не найден') from exc


def _validate_stock_quantity(stock_item: ProductStock, quantity: int) -> None:
    if quantity < 1:
        raise HttpError(status_code=400, message='Количество должно быть больше 0')

    if stock_item.available_qty <= 0:
        raise HttpError(status_code=400, message='Товар недоступен')

    if quantity > stock_item.available_qty:
        raise HttpError(status_code=400, message='Количество превышает доступный остаток')


def add_cart_city_context(cart, *, city):
    """Добавляет одинаковые способы и сроки в ответы чтения и изменения корзины"""
    if city is None:
        return cart
    from django.db.models import prefetch_related_objects

    from order.delivery import pickup_estimates
    from order.receiving import pickup_points_by_stock
    from catalog.availability import stock_offers

    stocks = [item['stock_item'] for item in cart['items'] if item['is_available']]
    prefetch_related_objects(stocks, 'warehouse__working_hours')
    points = pickup_points_by_stock(stocks, destination=city.location, country_id=city.region.country_id)
    offers = stock_offers(stocks, city=city, points=points)
    now = timezone.now()
    for item in cart['items']:
        stock = item['stock_item']
        codes = offers.get(stock.pk, {}).get('receiving_methods', [])
        item['receiving_methods'] = codes
        item['receiving_details'] = []
        if not codes:
            continue
        local = {
            'stores': [p for p in points[stock.pk]['stores'] if p.seller_branch.city_id == city.pk],
            'network_pickup_points': [p for p in points[stock.pk]['network_pickup_points'] if p.city_id == city.pk],
        }
        estimates = pickup_estimates([stock], city=city, points=local, now=now)
        for code in codes:
            details = (
                {'delivery_time': 'от 1 дня'} if code in ('cdek', 'dellin') else estimates['methods'].get(code, {})
            )
            item['receiving_details'].append({'code': code, **details})
    return cart


def get_cart(request) -> dict:
    owner = get_shopping_owner(request)
    return _cart_payload(owner)


def _add_cart_items(owner: ShoppingOwner, additions: list[tuple[int, int]]) -> None:
    quantities = {}
    for stock_id, quantity in additions:
        quantities[stock_id] = quantities.get(stock_id, 0) + quantity
    additions = list(quantities.items())
    owner_items = {item.stock_item_id: item for item in CartItem.objects.select_for_update().filter(**owner.filters)}
    prepared_items = []
    for stock_item_id, quantity in additions:
        stock_item = _get_stock_item(stock_item_id)
        cart_item = owner_items.get(stock_item_id)
        new_quantity = quantity + (cart_item.quantity if cart_item else 0)
        _validate_stock_quantity(stock_item=stock_item, quantity=new_quantity)
        prepared_items.append((cart_item, stock_item, new_quantity))

    new_items_count = sum(cart_item is None for cart_item, _, _ in prepared_items)
    cart_items_limit = config.SHOPPING_CART_ITEMS_LIMIT
    if len(owner_items) + new_items_count > cart_items_limit:
        raise HttpError(status_code=400, message=f'В корзине может быть не больше {cart_items_limit} товаров')

    for cart_item, stock_item, quantity in prepared_items:
        if cart_item:
            cart_item.quantity = quantity
            cart_item.save(update_fields=['quantity', 'updated_at'])
        else:
            new_cart_item = CartItem(stock_item=stock_item, quantity=quantity, **owner.create_kwargs)
            new_cart_item.full_clean()
            new_cart_item.save()


def add_cart_item(request, *, stock_item_id: int, quantity: int) -> dict:
    return add_cart_items(request, additions=[(stock_item_id, quantity)])


def add_cart_items(request, *, additions: list[tuple[int, int]]) -> dict:
    owner = get_shopping_owner(request, create_guest=True)

    def operation():
        with transaction.atomic():
            _add_cart_items(owner, additions)

        return _cart_payload(owner)

    return _run_locked(owner, operation)


def update_cart_item(request, *, stock_item_id: int, quantity: int) -> dict:
    owner = get_shopping_owner(request)
    if owner.is_empty:
        raise HttpError(status_code=404, message='Позиция корзины не найдена')

    def operation():
        with transaction.atomic():
            cart_item = (
                CartItem.objects.select_for_update()
                .select_related('stock_item')
                .filter(stock_item_id=stock_item_id, **owner.filters)
                .first()
            )
            if not cart_item:
                raise HttpError(status_code=404, message='Позиция корзины не найдена')

            stock_item = _get_stock_item(stock_item_id)
            _validate_stock_quantity(stock_item=stock_item, quantity=quantity)
            cart_item.quantity = quantity
            cart_item.save(update_fields=['quantity', 'updated_at'])

        return _cart_payload(owner)

    return _run_locked(owner, operation)


def delete_cart_item(request, *, stock_item_id: int) -> dict:
    owner = get_shopping_owner(request)
    if owner.is_empty:
        return _cart_payload(owner)

    def operation():
        CartItem.objects.filter(stock_item_id=stock_item_id, **owner.filters).delete()
        return _cart_payload(owner)

    return _run_locked(owner, operation)


def clear_cart(request) -> dict:
    owner = get_shopping_owner(request)
    if owner.is_empty:
        return _cart_payload(owner)

    def operation():
        CartItem.objects.filter(**owner.filters).delete()
        return _cart_payload(owner)

    return _run_locked(owner, operation)


def _get_shared_cart(token: UUID) -> SharedCart:
    try:
        return SharedCart.objects.get(token=token, expires_at__gt=timezone.now())
    except SharedCart.DoesNotExist as exc:
        raise HttpError(status_code=404, message='Общая корзина не найдена') from exc


def _shared_cart_payload(shared_cart: SharedCart) -> dict:
    items = list(_cart_items_queryset(shared_cart.items.all()).order_by('-created_at', '-id'))
    return {
        'token': shared_cart.token,
        'expires_at': shared_cart.expires_at,
        'cart': _cart_payload_from_items(items),
    }


def create_cart_share(request) -> dict:
    owner = get_shopping_owner(request)
    if owner.is_empty:
        raise HttpError(status_code=400, message='Корзина пуста')

    def operation():
        with transaction.atomic():
            cart_items = list(CartItem.objects.select_for_update().filter(**owner.filters))
            if not cart_items:
                raise HttpError(status_code=400, message='Корзина пуста')

            now = timezone.now()
            active_shares_count = SharedCart.objects.filter(**owner.filters, expires_at__gt=now).count()
            if active_shares_count >= config.CART_SHARE_ACTIVE_LIMIT:
                raise HttpError(
                    status_code=400,
                    message=f'Можно создать не больше {config.CART_SHARE_ACTIVE_LIMIT} активных ссылок',
                )

            shared_cart = SharedCart.objects.create(
                expires_at=now + timedelta(days=config.CART_SHARE_TTL_DAYS),
                **owner.create_kwargs,
            )
            SharedCartItem.objects.bulk_create(
                SharedCartItem(
                    shared_cart=shared_cart,
                    stock_item_id=item.stock_item_id,
                    quantity=item.quantity,
                )
                for item in cart_items
            )

        return _shared_cart_payload(shared_cart)

    return _run_locked(owner, operation)


def get_shared_cart(token: UUID) -> dict:
    return _shared_cart_payload(_get_shared_cart(token))


def add_shared_cart_items(request, *, token: UUID) -> dict:
    shared_cart = _get_shared_cart(token)
    additions = list(shared_cart.items.values_list('stock_item_id', 'quantity'))
    owner = get_shopping_owner(request, create_guest=True)

    def operation():
        with transaction.atomic():
            _add_cart_items(owner, additions)
        return _cart_payload(owner)

    return _run_locked(owner, operation)


def get_favorites(
    request,
    *,
    q: str | None = None,
    sort: str = 'new',
    available: bool | None = None,
    page: int = 1,
    page_size: int = FAVORITES_PAGE_SIZE,
) -> dict:
    owner = get_shopping_owner(request)
    return _favorites_payload(owner, q=q, sort=sort, available=available, page=page, page_size=page_size)


def add_favorite_item(request, *, product_id: int) -> dict:
    owner = get_shopping_owner(request, create_guest=True)

    def operation():
        with transaction.atomic():
            try:
                product = Product.objects.get(id=product_id, is_active=True)
            except Product.DoesNotExist as exc:
                raise HttpError(status_code=404, message='Товар не найден') from exc

            owner_items = FavoriteItem.objects.select_for_update().filter(**owner.filters)
            if not owner_items.filter(product=product).exists():
                favorite_items_limit = config.SHOPPING_FAVORITE_ITEMS_LIMIT
                if owner_items.count() >= favorite_items_limit:
                    raise HttpError(
                        status_code=400,
                        message=f'В избранном может быть не больше {favorite_items_limit} товаров',
                    )

                FavoriteItem.objects.create(product=product, **owner.create_kwargs)

        return _favorites_payload(owner)

    return _run_locked(owner, operation)


def delete_favorite_item(request, *, product_id: int) -> dict:
    owner = get_shopping_owner(request)
    if owner.is_empty:
        return _favorites_payload(owner)

    def operation():
        FavoriteItem.objects.filter(product_id=product_id, **owner.filters).delete()
        return _favorites_payload(owner)

    return _run_locked(owner, operation)


def clear_favorites(request) -> dict:
    owner = get_shopping_owner(request)
    if owner.is_empty:
        return _favorites_payload(owner)

    def operation():
        FavoriteItem.objects.filter(**owner.filters).delete()
        FavoriteSeller.objects.filter(**owner.filters).delete()
        return _favorites_payload(owner)

    return _run_locked(owner, operation)


def get_favorite_sellers(
    request,
    *,
    q: str | None = None,
    sort: str = 'new',
    available: bool | None = None,
    page: int = 1,
    page_size: int = FAVORITES_PAGE_SIZE,
) -> dict:
    owner = get_shopping_owner(request)
    return _favorite_sellers_payload(owner, q=q, sort=sort, available=available, page=page, page_size=page_size)


def add_favorite_seller(request, *, seller_id: int) -> dict:
    owner = get_shopping_owner(request, create_guest=True)

    def operation():
        try:
            seller = Seller.objects.get(id=seller_id, is_active=True)
        except Seller.DoesNotExist as exc:
            raise HttpError(status_code=404, message='Продавец не найден') from exc

        FavoriteSeller.objects.get_or_create(seller=seller, defaults=owner.create_kwargs, **owner.filters)
        return _favorite_sellers_payload(owner)

    return _run_locked(owner, operation)


def delete_favorite_seller(request, *, seller_id: int) -> dict:
    owner = get_shopping_owner(request)
    if owner.is_empty:
        return _favorite_sellers_payload(owner)

    def operation():
        FavoriteSeller.objects.filter(seller_id=seller_id, **owner.filters).delete()
        return _favorite_sellers_payload(owner)

    return _run_locked(owner, operation)


def record_recently_viewed(request, *, product: Product) -> None:
    owner = get_shopping_owner(request, create_guest=True)

    with transaction.atomic():
        item, created = RecentlyViewedItem.objects.filter(**owner.filters).get_or_create(
            product=product,
            defaults=owner.create_kwargs,
        )
        if not created:
            item.save(update_fields=['updated_at'])

        stale_ids = list(
            RecentlyViewedItem.objects.filter(**owner.filters)
            .order_by('-updated_at', '-id')
            .values_list('id', flat=True)[config.SHOPPING_RECENTLY_VIEWED_LIMIT :]
        )
        RecentlyViewedItem.objects.filter(id__in=stale_ids).delete()


def get_recently_viewed(request) -> dict:
    owner = get_shopping_owner(request)
    if owner.is_empty:
        return {'items': [], 'items_count': 0}

    product_ids = list(
        RecentlyViewedItem.objects.filter(**owner.filters, product__is_active=True)
        .order_by('-updated_at', '-id')
        .values_list('product_id', flat=True)
    )
    products = (
        Product.objects.filter(id__in=product_ids, is_active=True)
        .select_related('seller', 'brand')
        .prefetch_related(
            Prefetch(
                'stock_items',
                queryset=ProductStock.objects.filter(is_active=True, warehouse__is_active=True).select_related(
                    'warehouse',
                    'warehouse__seller_branch__city',
                    'warehouse__seller_branch__city__region',
                ),
            ),
            Prefetch(
                'pictures',
                queryset=Picture.objects.order_by('sort_order', 'id'),
                to_attr='prefetched_pictures',
            ),
        )
    )
    products_by_id = {product.id: product for product in products}
    items = [products_by_id[product_id] for product_id in product_ids if product_id in products_by_id]
    return {'items': items, 'items_count': len(items)}


def merge_guest_shopping_state(*, user, guest_key: str) -> None:
    user_owner = ShoppingOwner(user=user)
    guest_owner = ShoppingOwner(guest_key=guest_key)

    try:
        with redis_lock(f'shopping:merge:{user.pk}:{guest_key}', timeout=30, blocking=True, blocking_timeout=5):
            _merge_guest_shopping_state(user_owner=user_owner, guest_owner=guest_owner)
    except LockNotAcquiredError:
        return


def _merge_guest_shopping_state(*, user_owner: ShoppingOwner, guest_owner: ShoppingOwner) -> None:
    with transaction.atomic():
        user_cart_items = list(CartItem.objects.select_for_update().filter(**user_owner.filters))
        guest_cart_items = list(
            CartItem.objects.select_for_update()
            .filter(**guest_owner.filters)
            .select_related('stock_item')
            .order_by('-updated_at', '-id')
        )

        user_cart_by_stock_id = {item.stock_item_id: item for item in user_cart_items}
        user_cart_count = len(user_cart_items)

        for guest_item in guest_cart_items:
            stock_item = guest_item.stock_item
            if not (stock_item.is_active and stock_item.product.is_active and stock_item.warehouse.is_active):
                guest_item.delete()
                continue

            available_qty = stock_item.available_qty
            if available_qty <= 0:
                guest_item.delete()
                continue

            user_item = user_cart_by_stock_id.get(stock_item.id)
            if user_item:
                user_item.quantity = min(user_item.quantity + guest_item.quantity, available_qty)
                user_item.save(update_fields=['quantity', 'updated_at'])
                guest_item.delete()
                continue

            if user_cart_count < config.SHOPPING_CART_ITEMS_LIMIT:
                user_item = CartItem.objects.create(
                    user=user_owner.user,
                    stock_item=stock_item,
                    quantity=min(guest_item.quantity, available_qty),
                )
                user_cart_by_stock_id[stock_item.id] = user_item
                user_cart_count += 1

            guest_item.delete()

        user_favorite_items = list(FavoriteItem.objects.select_for_update().filter(**user_owner.filters))
        guest_favorite_items = list(
            FavoriteItem.objects.select_for_update()
            .filter(**guest_owner.filters)
            .select_related('product')
            .order_by('-updated_at', '-id')
        )

        user_favorite_product_ids = {item.product_id for item in user_favorite_items}
        user_favorite_count = len(user_favorite_product_ids)

        for guest_item in guest_favorite_items:
            product = guest_item.product
            if not product.is_active:
                guest_item.delete()
                continue

            if (
                product.id not in user_favorite_product_ids
                and user_favorite_count < config.SHOPPING_FAVORITE_ITEMS_LIMIT
            ):
                FavoriteItem.objects.create(user=user_owner.user, product=product)
                user_favorite_product_ids.add(product.id)
                user_favorite_count += 1

            guest_item.delete()

        user_favorite_seller_ids = set(
            FavoriteSeller.objects.select_for_update().filter(**user_owner.filters).values_list('seller_id', flat=True)
        )
        guest_favorite_sellers = list(
            FavoriteSeller.objects.select_for_update()
            .filter(**guest_owner.filters)
            .select_related('seller')
            .order_by('-updated_at', '-id')
        )
        for guest_item in guest_favorite_sellers:
            if guest_item.seller.is_active and guest_item.seller_id not in user_favorite_seller_ids:
                FavoriteSeller.objects.create(user=user_owner.user, seller=guest_item.seller)
                user_favorite_seller_ids.add(guest_item.seller_id)
            guest_item.delete()

        user_recent_items = {
            item.product_id: item
            for item in RecentlyViewedItem.objects.select_for_update().filter(**user_owner.filters)
        }
        guest_recent_items = list(
            RecentlyViewedItem.objects.select_for_update().filter(**guest_owner.filters).order_by('-updated_at', '-id')
        )
        for guest_item in guest_recent_items:
            user_item = user_recent_items.get(guest_item.product_id)
            if user_item:
                if guest_item.updated_at > user_item.updated_at:
                    RecentlyViewedItem.objects.filter(pk=user_item.pk).update(updated_at=guest_item.updated_at)
                guest_item.delete()
                continue

            RecentlyViewedItem.objects.filter(pk=guest_item.pk).update(
                user=user_owner.user,
                guest_key=None,
            )

        stale_recent_ids = list(
            RecentlyViewedItem.objects.filter(**user_owner.filters)
            .order_by('-updated_at', '-id')
            .values_list('id', flat=True)[config.SHOPPING_RECENTLY_VIEWED_LIMIT :]
        )
        RecentlyViewedItem.objects.filter(id__in=stale_recent_ids).delete()


def cleanup_guest_shopping_state() -> tuple[int, dict[str, int]]:
    from datetime import timedelta

    from django.utils import timezone

    ttl_days = config.SHOPPING_GUEST_STATE_TTL_DAYS
    cutoff = timezone.now() - timedelta(days=ttl_days)
    deleted_cart = CartItem.objects.filter(user__isnull=True, guest_key__isnull=False, updated_at__lt=cutoff).delete()
    deleted_favorites = FavoriteItem.objects.filter(
        user__isnull=True,
        guest_key__isnull=False,
        updated_at__lt=cutoff,
    ).delete()
    deleted_favorite_sellers = FavoriteSeller.objects.filter(
        user__isnull=True,
        guest_key__isnull=False,
        updated_at__lt=cutoff,
    ).delete()
    deleted_recently_viewed = RecentlyViewedItem.objects.filter(
        user__isnull=True,
        guest_key__isnull=False,
        updated_at__lt=cutoff,
    ).delete()

    return deleted_cart[0] + deleted_favorites[0] + deleted_favorite_sellers[0] + deleted_recently_viewed[0], {
        'cart_items': deleted_cart[0],
        'favorite_items': deleted_favorites[0],
        'favorite_sellers': deleted_favorite_sellers[0],
        'recently_viewed_items': deleted_recently_viewed[0],
    }


def cleanup_expired_shared_carts() -> int:
    """Удаляет истёкшие снимки общих корзин"""

    queryset = SharedCart.objects.filter(expires_at__lte=timezone.now())
    shared_carts_count = queryset.count()
    queryset.delete()
    return shared_carts_count
