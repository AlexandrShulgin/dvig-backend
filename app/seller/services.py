"""Сервисные функции продавцов: витринные показатели магазина."""

from datetime import timedelta

from django.utils import timezone
from django.db.models import Q, Avg, Count, Value, Exists, OuterRef, Subquery, FloatField, IntegerField
from django.db.models.functions import Coalesce


#: Сотрудник считается онлайн, если был в сети в последние 5 минут.
#: last_activity обновляется middleware не чаще раза в 5 минут,
#: поэтому меньшее окно давало бы ложные «оффлайн».
SELLER_ONLINE_WINDOW = timedelta(minutes=5)


def _count_subquery(queryset, group_by: str, *, distinct: bool = False):
    counts = queryset.order_by().values(group_by).annotate(value=Count('pk', distinct=distinct)).values('value')[:1]
    return Coalesce(Subquery(counts, output_field=IntegerField()), Value(0))


def pluralize_ru(number: int, forms: tuple[str, str, str]) -> str:
    """Русское склонение: forms = ('месяц', 'месяца', 'месяцев')"""

    if number % 10 == 1 and number % 100 != 11:
        return forms[0]
    if number % 10 in (2, 3, 4) and number % 100 not in (12, 13, 14):
        return forms[1]
    return forms[2]


def humanize_time_on_site(created_at) -> str:
    """«Сколько магазин на сайте»: меньше месяца / N месяцев / N[.5] года (лет).

    До года — целые месяцы, дальше — годы с точностью до полугода:
    «1 месяц», «6 месяцев», «1.5 года», «3 года».
    """

    months = max((timezone.now() - created_at).days, 0) // 30
    if months < 1:
        return 'меньше месяца'
    if months < 12:
        return f'{months} {pluralize_ru(months, ("месяц", "месяца", "месяцев"))}'

    half_years = round(months / 6)  # годы с шагом 0.5
    years, has_half = divmod(half_years, 2)
    if has_half:
        return f'{years}.5 года'
    return f'{years} {pluralize_ru(years, ("год", "года", "лет"))}'


def annotate_seller_storefront_stats(queryset):
    """Аннотирует queryset продавцов витринными показателями.

    - orders_count — количество заказов продавца (кроме отменённых);
    - is_online — владелец или активный сотрудник был в сети за последние 5 минут.
    """

    from django.contrib.auth import get_user_model

    from order.models import Order, OrderStatusChoices

    from .models import SellerFollow, SellerReview, SellerMembershipStatusChoices

    user_model = get_user_model()
    online_cutoff = timezone.now() - SELLER_ONLINE_WINDOW

    online_staff = user_model.objects.filter(
        Q(pk=OuterRef('owner_id'))
        | Q(
            seller_memberships__seller=OuterRef('pk'),
            seller_memberships__status=SellerMembershipStatusChoices.ACTIVE,
            seller_memberships__is_active=True,
        ),
        is_active=True,
        last_activity__gte=online_cutoff,
    )
    review_stats = (
        SellerReview.objects.filter(order__seller_id=OuterRef('pk'), is_active=True)
        .order_by()
        .values('order__seller_id')
        .annotate(rating=Avg('rating'), reviews_count=Count('id'))
    )
    active_orders = Order.objects.filter(seller_id=OuterRef('pk')).exclude(status=OrderStatusChoices.CANCELED)
    active_followers = SellerFollow.objects.filter(seller_id=OuterRef('pk'), is_active=True)

    return queryset.annotate(
        orders_count=_count_subquery(active_orders, 'seller_id'),
        followers_count=_count_subquery(active_followers, 'seller_id'),
        rating=Subquery(review_stats.values('rating')[:1], output_field=FloatField()),
        reviews_count=Coalesce(
            Subquery(review_stats.values('reviews_count')[:1], output_field=IntegerField()),
            Value(0),
        ),
        is_online=Exists(online_staff),
    )


def annotate_seller_order_statistics(queryset):
    """Аннотирует продавцов статистикой исполнения заказов и клиентских возвратов"""

    from order.models import Order, OrderStatusChoices, OrderItemStatusChoices
    from fulfillment.models import FulfillmentUnit, FulfillmentUnitStatusChoices

    orders = Order.objects.filter(seller_id=OuterRef('pk'))
    failed_orders = orders.exclude(status=OrderStatusChoices.CANCELED).filter(
        Q(items__status__in=(OrderItemStatusChoices.REJECTED, OrderItemStatusChoices.CANCELED))
        | Q(
            fulfillment_units__status__in=(
                FulfillmentUnitStatusChoices.DAMAGED,
                FulfillmentUnitStatusChoices.LOST,
                FulfillmentUnitStatusChoices.CANCELED,
            )
        )
    )
    returned_orders = orders.filter(fulfillment_units__return_received_at__isnull=False)
    returned_units = FulfillmentUnit.objects.filter(
        seller_id=OuterRef('pk'),
        return_received_at__isnull=False,
    )

    return queryset.annotate(
        completed_orders_count=_count_subquery(
            orders.filter(status=OrderStatusChoices.COMPLETED),
            'seller_id',
        ),
        canceled_orders_count=_count_subquery(
            orders.filter(status=OrderStatusChoices.CANCELED),
            'seller_id',
        ),
        failed_fulfillment_orders_count=_count_subquery(failed_orders, 'seller_id', distinct=True),
        returned_orders_count=_count_subquery(returned_orders, 'seller_id', distinct=True),
        returned_units_count=_count_subquery(returned_units, 'seller_id'),
    )
