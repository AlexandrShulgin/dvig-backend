from django.db import transaction
from django.utils import timezone
from django.db.models import Q, Prefetch
from django.shortcuts import get_object_or_404
from django.core.exceptions import ValidationError

from common.api import cache_response
from order.models import Order, OrderItem
from pickup.models import (
    PickupPointWorkingHours,
    PickupPointSellerContract,
    PickupContractStatusChoices,
)
from catalog.models import Picture
from seller.schemas import SellerDeliveryPricesSchema
from seller.permissions import SellerPermission, require_seller_permission

from .models import (
    Store,
    Seller,
    SellerTag,
    Warehouse,
    SellerBranch,
    SellerFollow,
    SellerReview,
    SellerReviewImage,
    StoreWorkingHours,
    WarehouseTypeChoices,
    WarehouseWorkingHours,
    get_review_order_filters,
)
from .schemas import (
    StoreSchema,
    SellerSchema,
    SellerReviewInput,
    SellerDetailSchema,
    SellerReviewSchema,
    SellerOwnReviewSchema,
    SellerFollowStateSchema,
    SellerReviewUpdateInput,
)
from .services import annotate_seller_order_statistics, annotate_seller_storefront_stats

from ninja import File, UploadedFile
from ninja_extra import http_get, http_put, http_post, http_delete, api_controller
from ninja.errors import HttpError
from ninja.security import django_auth
from ninja.decorators import decorate_view
from ninja.pagination import paginate, PageNumberPagination


@api_controller('seller', tags=['seller'])
class SellerController:
    @http_get('sellers/{seller_id}/delivery-prices', response=SellerDeliveryPricesSchema, auth=django_auth)
    def get_delivery_prices(self, request, seller_id: int):
        seller = get_object_or_404(Seller, pk=seller_id, is_active=True)
        require_seller_permission(request.user, seller, SellerPermission.SELLER_VIEW)
        return seller

    @http_put('sellers/{seller_id}/delivery-prices', response=SellerDeliveryPricesSchema, auth=django_auth)
    def update_delivery_prices(self, request, seller_id: int, data: SellerDeliveryPricesSchema):
        with transaction.atomic():
            seller = get_object_or_404(Seller.objects.select_for_update(), pk=seller_id, is_active=True)
            require_seller_permission(request.user, seller, SellerPermission.SELLER_UPDATE)
            values = data.model_dump()
            for field, value in values.items():
                setattr(seller, field, value)
            seller.save(update_fields=[*values, 'updated_at'])
        return seller

    """Контроллер для работы с продавцами"""

    @staticmethod
    def _reviews_queryset():
        return (
            SellerReview.objects.select_related('order__customer')
            .prefetch_related(
                'images',
                Prefetch(
                    'order__items',
                    queryset=OrderItem.objects.select_related('product__brand')
                    .prefetch_related(
                        Prefetch(
                            'product__pictures',
                            queryset=Picture.objects.filter(is_active=True).order_by('sort_order', 'id'),
                            to_attr='prefetched_pictures',
                        ),
                    )
                    .order_by('id'),
                ),
            )
            .order_by('-created_at', '-id')
        )

    @staticmethod
    def _detail_queryset():
        """Собирает карточку продавца с активными точками для карты"""
        today = timezone.localdate()
        warehouse_queryset = (
            Warehouse.objects.filter(is_active=True, warehouse_type=WarehouseTypeChoices.OWN)
            .select_related('seller_branch', 'seller_branch__city')
            .prefetch_related(
                Prefetch('working_hours', queryset=WarehouseWorkingHours.objects.order_by('weekday')),
            )
            .order_by('name')
        )
        branch_queryset = SellerBranch.objects.filter(is_active=True).prefetch_related(
            Prefetch('warehouses', queryset=warehouse_queryset, to_attr='public_warehouses'),
        )
        contract_queryset = (
            PickupPointSellerContract.objects.filter(
                is_active=True,
                status=PickupContractStatusChoices.ACTIVE,
                pickup_point__is_active=True,
            )
            .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=today))
            .filter(Q(ends_at__isnull=True) | Q(ends_at__gte=today))
            .select_related('pickup_point', 'pickup_point__point_type')
            .prefetch_related(
                Prefetch(
                    'pickup_point__working_hours',
                    queryset=PickupPointWorkingHours.objects.order_by('weekday'),
                ),
            )
            .order_by('pickup_point__name')
        )
        queryset = annotate_seller_storefront_stats(Seller.objects.select_related('owner'))
        queryset = annotate_seller_order_statistics(queryset)
        return queryset.prefetch_related(
            'images',
            Prefetch('branches', queryset=branch_queryset, to_attr='public_branches'),
            Prefetch('pickup_contracts', queryset=contract_queryset, to_attr='public_pickup_contracts'),
            Prefetch(
                'tags',
                queryset=SellerTag.objects.filter(is_active=True).order_by('name'),
                to_attr='public_tags',
            ),
        )

    @http_get(path='sellers', summary='Получить список продавцов', response=list[SellerSchema])
    @decorate_view(cache_response(60))
    def get_sellers(self, tag: str | None = None):
        """Продавцы с витринными показателями.

        В каждом продавце: `on_site_display` — сколько магазин на сайте
        (от created_at: «меньше месяца» / «6 месяцев» / «1.5 года»),
        `orders_count` — заказов без учёта отменённых, `is_online` — владелец
        или сотрудник был в сети за последние 5 минут. Кеш 60 сек
        (короткий, чтобы is_online не устаревал).
        """
        queryset = Seller.objects.all()
        if tag:
            queryset = queryset.filter(tags__slug=tag, tags__is_active=True)
        return annotate_seller_storefront_stats(queryset).prefetch_related(
            'images',
            Prefetch(
                'tags',
                queryset=SellerTag.objects.filter(is_active=True).order_by('name'),
                to_attr='public_tags',
            ),
        )

    @http_get(path='sellers/search', summary='Найти продавца', response=list[SellerSchema])
    @paginate(PageNumberPagination)
    def search_seller(self, q: str, tag: str | None = None):
        """Поиск продавца по вхождению в название. Постраничная пагинация."""
        queryset = Seller.objects.select_related('owner').filter(name__icontains=q)
        if tag:
            queryset = queryset.filter(tags__slug=tag, tags__is_active=True)
        return annotate_seller_storefront_stats(queryset).prefetch_related(
            'images',
            Prefetch(
                'tags',
                queryset=SellerTag.objects.filter(is_active=True).order_by('name'),
                to_attr='public_tags',
            ),
        )

    @http_get(path='sellers/{seller_id}', summary='Получить продавца по ID', response=SellerDetailSchema)
    def get_seller(self, seller_id: int):
        """Карточка продавца с собственными складами и договорными сетевыми ПВЗ"""
        return get_object_or_404(self._detail_queryset(), id=seller_id)

    @http_get(
        path='sellers/{seller_id}/reviews',
        summary='Получить отзывы о продавце',
        response=list[SellerReviewSchema],
    )
    @paginate(PageNumberPagination)
    def get_seller_reviews(self, seller_id: int):
        get_object_or_404(Seller, id=seller_id, is_active=True)
        return self._reviews_queryset().filter(order__seller_id=seller_id, is_active=True)

    @http_get(
        path='sellers/{seller_id}/reviews/mine',
        summary='Мои отзывы о продавце, включая не одобренные',
        response=list[SellerOwnReviewSchema],
        auth=django_auth,
    )
    @paginate(PageNumberPagination)
    def get_my_seller_reviews(self, seller_id: int):
        get_object_or_404(Seller, id=seller_id, is_active=True)
        return self._reviews_queryset().filter(order__seller_id=seller_id, order__customer=self.context.request.user)

    @http_put(
        path='sellers/{seller_id}/reviews/{int:review_id}',
        summary='Изменить свой отзыв без изменения статуса модерации',
        response=SellerOwnReviewSchema,
        auth=django_auth,
    )
    def update_seller_review(self, request, seller_id: int, review_id: int, data: SellerReviewUpdateInput):
        get_object_or_404(Seller, id=seller_id, is_active=True)
        review = get_object_or_404(
            self._reviews_queryset(),
            id=review_id,
            order__seller_id=seller_id,
            order__customer=request.user,
            **{f'order__{key}': value for key, value in get_review_order_filters().items()},
        )
        review.rating = data.rating
        review.text = data.text.strip()
        review.updated_at = timezone.now()
        review.save(update_fields=['rating', 'text', 'updated_at'])
        return review

    @http_post(
        path='sellers/{seller_id}/reviews',
        summary='Оставить отзыв о продавце',
        response={201: SellerOwnReviewSchema},
        auth=django_auth,
    )
    def create_seller_review(self, request, seller_id: int, data: SellerReviewInput):
        seller = get_object_or_404(Seller, id=seller_id, is_active=True)
        order = get_object_or_404(
            Order,
            id=data.order_id,
            seller=seller,
            customer=request.user,
            **get_review_order_filters(),
        )
        review, created = SellerReview.objects.get_or_create(
            order=order,
            defaults={'rating': data.rating, 'text': data.text.strip()},
        )
        if not created:
            raise HttpError(status_code=409, message='Отзыв по этому заказу уже оставлен')
        return 201, self._reviews_queryset().get(pk=review.pk)

    @staticmethod
    def _editable_review(user, seller_id, review_id):
        return get_object_or_404(
            SellerReview.objects.select_for_update(of=('self',)),
            pk=review_id,
            order__seller_id=seller_id,
            order__seller__is_active=True,
            order__customer=user,
            **{f'order__{key}': value for key, value in get_review_order_filters().items()},
        )

    @http_post(
        path='sellers/{seller_id}/reviews/{int:review_id}/images',
        summary='Добавить фото к своему отзыву (до 5)',
        response={201: SellerOwnReviewSchema},
        auth=django_auth,
    )
    @transaction.atomic
    def upload_review_image(self, request, seller_id: int, review_id: int, file: File[UploadedFile]):
        review = self._editable_review(request.user, seller_id, review_id)
        sort_order = max((image.sort_order for image in review.images.all()), default=-1) + 1
        try:
            SellerReviewImage.objects.create(review=review, image=file, sort_order=sort_order)
        except ValidationError as exc:
            raise HttpError(400, '; '.join(exc.messages)) from exc
        review.updated_at = timezone.now()
        review.save(update_fields=['updated_at'])
        return 201, self._reviews_queryset().get(pk=review.pk)

    @http_delete(
        path='sellers/{seller_id}/reviews/{int:review_id}/images/{int:image_id}',
        summary='Удалить фото из своего отзыва',
        response=SellerOwnReviewSchema,
        auth=django_auth,
    )
    @transaction.atomic
    def delete_review_image(self, request, seller_id: int, review_id: int, image_id: int):
        review = self._editable_review(request.user, seller_id, review_id)
        get_object_or_404(SellerReviewImage, pk=image_id, review=review).delete()
        review.updated_at = timezone.now()
        review.save(update_fields=['updated_at'])
        return self._reviews_queryset().get(pk=review.pk)

    @http_post(
        path='sellers/{seller_id}/follow',
        summary='Подписаться на продавца',
        response=SellerFollowStateSchema,
        auth=django_auth,
    )
    def follow_seller(self, request, seller_id: int):
        seller = get_object_or_404(Seller, id=seller_id, is_active=True)
        follow, _ = SellerFollow.objects.get_or_create(user=request.user, seller=seller)
        if not follow.is_active:
            follow.is_active = True
            follow.save(update_fields=['is_active', 'updated_at'])
        return {
            'seller_id': seller.id,
            'is_followed': True,
            'followers_count': seller.followers.filter(is_active=True).count(),
        }

    @http_delete(
        path='sellers/{seller_id}/follow',
        summary='Отписаться от продавца',
        response=SellerFollowStateSchema,
        auth=django_auth,
    )
    def unfollow_seller(self, request, seller_id: int):
        seller = get_object_or_404(Seller, id=seller_id, is_active=True)
        follow = SellerFollow.objects.filter(user=request.user, seller=seller).first()
        if follow and follow.is_active:
            follow.is_active = False
            follow.save(update_fields=['is_active', 'updated_at'])
        return {
            'seller_id': seller.id,
            'is_followed': False,
            'followers_count': seller.followers.filter(is_active=True).count(),
        }


@api_controller('seller', tags=['seller', 'store'])
class StoreController:
    """Публичный список магазинов самовывоза"""

    @staticmethod
    def _base_queryset():
        return (
            Store.objects.filter(is_active=True, seller_branch__isnull=False)
            .select_related('seller_branch', 'seller_branch__seller')
            .prefetch_related(
                Prefetch('working_hours', queryset=StoreWorkingHours.objects.order_by('weekday')),
            )
            .order_by('name')
        )

    @http_get(
        path='stores',
        response=list[StoreSchema],
        summary='Магазины самовывоза с координатами и графиком работы',
    )
    @decorate_view(cache_response(60 * 15))
    def get_stores(self, city_id: int | None = None, seller_id: int | None = None):
        """Активные магазины самовывоза для выбора в чекауте и отрисовки на карте.

        Фильтры: `city_id`, `seller_id`. Для самовывоза (delivery_method=pickup_point)
        показывайте магазины продавца товаров корзины — seller_id есть в позициях
        корзины и preview. `location` — `{srid, longitude, latitude}`,
        `working_hours[]` — график по дням недели (незаполненные дни не возвращаются).
        `id` передаётся в checkout как `store_id`. Кеш 15 мин.
        """

        queryset = self._base_queryset()
        if city_id is not None:
            queryset = queryset.filter(seller_branch__city_id=city_id)
        if seller_id is not None:
            queryset = queryset.filter(seller_branch__seller_id=seller_id)

        return queryset

    @http_get(path='stores/{int:store_id}', response=StoreSchema, summary='Магазин самовывоза по ID')
    def get_store(self, store_id: int):
        """Магазин самовывоза по ID — той же формы, что элементы списка. 404 — не найден или неактивен."""
        return get_object_or_404(self._base_queryset(), id=store_id)
