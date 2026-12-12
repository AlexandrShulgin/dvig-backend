import logging

from itertools import islice
from contextlib import suppress
from dataclasses import dataclass
from collections.abc import Callable

from django.db import transaction
from django.utils import timezone
from django.core.exceptions import ValidationError

from catalog.models import (
    Product,
    Attribute,
    ProductStock,
    AttributeChoice,
    ProductAttributeValue,
)
from vehicle.models import Model as VehicleModel
from catalog.fitments import publish_supplier_fitments

from .client import Crowler, APIClient
from .images import (
    download_images,
    JAPANCAR_SOURCE,
    ImageDownloadError,
    replace_export_images,
    replace_product_pictures,
)
from .models import JCBody, JCMark, JCModel, JCEngine, JCSeller, JCProduct, JCPartType
from .pricing import calc_price
from .normalizers import (
    get_price,
    build_slug,
    get_marking,
    split_codes,
    get_mark_name,
    get_image_urls,
    get_model_name,
    get_description,
    get_japancar_id,
    get_photos_count,
    build_product_sku,
    build_product_name,
    get_part_type_name,
    SIDE_ATTRIBUTE_NAMES,
    iter_installation_attributes,
)


logger = logging.getLogger(__name__)


class ProductSkippedError(RuntimeError):
    """Товар нельзя сохранить даже как JCProduct из-за отсутствия базовых данных"""


@dataclass(slots=True)
class SavedJCProduct:
    product: JCProduct
    created: bool
    previous_photos_count: int | None


@dataclass(slots=True)
class ImportStats:
    seen: int = 0
    raw_saved: int = 0
    published: int = 0
    skipped: int = 0
    deactivated: int = 0
    photo_errors: int = 0


@dataclass(slots=True)
class FitmentStats:
    processed: int = 0
    created_or_updated: int = 0
    skipped: int = 0


@dataclass(slots=True)
class VehicleModelLinkStats:
    processed: int = 0
    linked: int = 0
    not_found: int = 0
    ambiguous: int = 0


def _normalize_model_name_for_match(name: str) -> str:
    return ' '.join(str(name).casefold().split())


def _get_jc_part_type(name: str) -> JCPartType | None:
    return JCPartType.objects.filter(name__iexact=name).first()


def _get_jc_mark(name: str) -> JCMark | None:
    return JCMark.objects.select_related('vehicle_mark', 'brand').filter(name__iexact=name).first()


def _get_jc_model(*, mark: JCMark, name: str) -> JCModel | None:
    return JCModel.objects.select_related('vehicle_model__mark').filter(mark=mark, name__iexact=name).first()


def _get_readable_vehicle_names(*, jc_mark: JCMark, jc_model: JCModel | None) -> tuple[str, str]:
    """Берём правильное написание марки/модели из vehicle, если связь уже проставлена"""

    if jc_model and jc_model.vehicle_model_id:
        vehicle_model = jc_model.vehicle_model
        return vehicle_model.mark.name, vehicle_model.name

    mark_name = jc_mark.vehicle_mark.name if jc_mark.vehicle_mark_id else jc_mark.name_format or jc_mark.name
    return mark_name, jc_model.name if jc_model else ''


def _get_or_create_jc_body(*, mark: JCMark, model: JCModel, code: str) -> JCBody:
    body, _ = JCBody.objects.get_or_create(mark=mark, model=model, code=code)
    return body


def _get_or_create_jc_engine(*, mark: JCMark, model: JCModel, code: str) -> JCEngine:
    engine, _ = JCEngine.objects.get_or_create(mark=mark, model=model, code=code)
    return engine


def _save_jc_product(*, jc_seller: JCSeller, data: dict, export_only: bool = False) -> SavedJCProduct:
    raw_product_id = get_japancar_id(data)
    if not raw_product_id:
        raise ProductSkippedError('Нет JapanCar ID')

    try:
        product_id = int(raw_product_id)
    except ValueError as exc:
        raise ProductSkippedError(f'Некорректный JapanCar ID: {raw_product_id}') from exc

    part_type_name = get_part_type_name(data)
    if not part_type_name:
        raise ProductSkippedError(f'Нет типа запчасти: product_id={product_id}')

    mark_name = get_mark_name(data)
    model_name = get_model_name(data)
    if not mark_name or (not model_name and not export_only):
        raise ProductSkippedError(f'Нет марки или модели: product_id={product_id}')

    price = get_price(data)
    if price is None:
        raise ProductSkippedError(f'Нет цены: product_id={product_id}')

    jc_part_type = _get_jc_part_type(part_type_name)
    if not jc_part_type:
        raise ProductSkippedError(f'Не удалось найти тип запчасти: {product_id=} {part_type_name=}')

    jc_mark = _get_jc_mark(mark_name)
    if not jc_mark:
        raise ProductSkippedError(f'Не удалось найти марку машины: {product_id=} {mark_name=}')

    jc_model = _get_jc_model(mark=jc_mark, name=model_name)
    if not jc_model and not export_only:
        raise ProductSkippedError(f'Не удалось найти модель машины: {product_id=} {mark_name=} {model_name=}')

    readable_mark_name, readable_model_name = _get_readable_vehicle_names(jc_mark=jc_mark, jc_model=jc_model)
    product_name = build_product_name(
        part_type_name=jc_part_type.name,
        data=data,
        mark_name=readable_mark_name,
        model_name=readable_model_name,
    )
    if not product_name:
        raise ProductSkippedError(f'Не удалось собрать название: product_id={product_id}')

    body_codes = split_codes(data.get('bodyN'))
    engine_codes = split_codes(data.get('engineN'))

    bodies = (
        [_get_or_create_jc_body(mark=jc_mark, model=jc_model, code=code) for code in body_codes] if jc_model else []
    )
    engines = (
        [_get_or_create_jc_engine(mark=jc_mark, model=jc_model, code=code) for code in engine_codes] if jc_model else []
    )

    existing = JCProduct.objects.filter(id=product_id).first()
    previous_photos_count = existing.photos_count if existing else None

    jc_product, created = JCProduct.objects.update_or_create(
        id=product_id,
        defaults={
            'seller': jc_seller,
            'part_type': jc_part_type,
            'mark': jc_mark,
            'model': jc_model,
            'name': product_name[:64],
            'marking': get_marking(data)[:32] or None,
            'price': price,
            'photos_count': get_photos_count(data),
            'data': data,
            'is_active': True,
        },
    )
    jc_product.bodies.set(bodies)
    jc_product.engines.set(engines)

    return SavedJCProduct(product=jc_product, created=created, previous_photos_count=previous_photos_count)


def _sync_installation_attributes(*, product: Product, data: dict) -> None:
    desired = list(iter_installation_attributes(data))

    attributes = {
        attribute.name: attribute
        for attribute in Attribute.objects.filter(name__in=SIDE_ATTRIBUTE_NAMES).prefetch_related('choices')
    }
    choices = {
        (choice.attribute_id, choice.value): choice
        for choice in AttributeChoice.objects.filter(attribute__name__in=SIDE_ATTRIBUTE_NAMES)
    }

    desired_attribute_ids: set[int] = set()
    for item in desired:
        attribute = attributes.get(item.attribute_name)
        if not attribute:
            logger.warning('Не найден атрибут стороны установки: %s', item.attribute_name)
            continue

        choice = choices.get((attribute.id, item.choice_value))
        if not choice:
            logger.warning('Не найден вариант стороны установки: %s -> %s', item.attribute_name, item.choice_value)
            continue

        desired_attribute_ids.add(attribute.id)
        ProductAttributeValue.objects.update_or_create(
            product=product,
            attribute=attribute,
            defaults={
                'value_choice': choice,
                'value_string': None,
                'value_integer': None,
                'value_float': None,
                'value_boolean': None,
                'value_date': None,
            },
        )

    stale_values = ProductAttributeValue.objects.filter(product=product, attribute__name__in=SIDE_ATTRIBUTE_NAMES)
    if desired_attribute_ids:
        stale_values = stale_values.exclude(attribute_id__in=desired_attribute_ids)
    stale_values.delete()


def _resolve_existing_catalog_product(*, jc_product: JCProduct, seller_id: int, sku: str) -> Product | None:
    if jc_product.product_id:
        if jc_product.product.seller_id != seller_id:
            raise ValidationError('Товар JapanCar уже опубликован у другого продавца. Проверьте привязку склада.')
        return jc_product.product

    return Product.objects.filter(seller_id=seller_id, sku=sku).first()


def _publish_jc_product(*, saved: SavedJCProduct, http_client) -> bool:
    """Публикует товар с заполненными маппингами, ценой, OEM-брендом и фотографиями"""
    jc_product = saved.product
    jc_seller = jc_product.seller
    warehouse = jc_seller.warehouse

    if warehouse is None:
        logger.warning('У JCSeller %s не задан склад, товар %s не опубликован', jc_seller.id, jc_product.id)
        return False

    if jc_product.mark.brand_id is None:
        logger.warning(
            'У JCMark %s нет связи с OEM-брендом каталога, товар %s не опубликован',
            jc_product.mark_id,
            jc_product.id,
        )
        return False

    catalog_part_type = jc_product.part_type.part_type
    if catalog_part_type is None:
        logger.info(
            'У JCPartType %s нет связи с каталогом, товар %s не опубликован',
            jc_product.part_type_id,
            jc_product.id,
        )
        return False

    image_urls = get_image_urls(jc_product.data)

    if jc_product.photos_count is not None and jc_product.photos_count != len(image_urls):
        logger.warning(
            'Количество HTML-фото не совпало с photos_count: product_id=%s photos_count=%s image_urls=%s',
            jc_product.id,
            jc_product.photos_count,
            len(image_urls),
        )

    seller = warehouse.seller_branch.seller
    sku = build_product_sku(jc_seller_id=jc_seller.id, product_id=jc_product.id)
    product = _resolve_existing_catalog_product(jc_product=jc_product, seller_id=seller.id, sku=sku)
    current_picture_count = product.pictures.filter(source=JAPANCAR_SOURCE).count() if product else 0
    needs_photo_reload = (
        product is None
        or saved.created
        or saved.previous_photos_count != jc_product.photos_count
        or current_picture_count != len(image_urls)
    )
    readable_mark_name, readable_model_name = _get_readable_vehicle_names(
        jc_mark=jc_product.mark,
        jc_model=jc_product.model,
    )
    product_name = build_product_name(
        part_type_name=jc_product.part_type.name,
        data=jc_product.data,
        mark_name=readable_mark_name,
        model_name=readable_model_name,
    )
    if not product_name:
        product_name = jc_product.name

    wholesale_price = jc_product.price
    retail_price = calc_price(wholesale_price)

    with transaction.atomic():
        product_defaults = {
            'brand': jc_product.mark.brand,
            'category': catalog_part_type.category,
            'part_type': catalog_part_type,
            'name': product_name,
            'slug': build_slug(product_name, fallback=sku),
            'description': get_description(jc_product.data),
            'is_original': True,
            'is_used': True,
            'is_discounted': False,
            'is_active': True,
        }

        if product is None:
            product = Product.objects.create(seller=seller, sku=sku, **product_defaults)
        else:
            product.update_if_changed(data=product_defaults)

        ProductStock.objects.update_or_create(
            product=product,
            warehouse=warehouse,
            defaults={
                'qty': 1,
                'price': retail_price,
                'wholesale_price': wholesale_price,
                'is_active': True,
            },
        )

        _sync_installation_attributes(product=product, data=jc_product.data)

        if jc_product.product_id != product.id:
            jc_product.product = product
            jc_product.save(update_fields=['product', 'updated_at'])

    if needs_photo_reload and image_urls:
        try:
            downloaded_images = download_images(http_client=http_client, image_urls=image_urls)
            with transaction.atomic():
                replace_product_pictures(product=product, images=downloaded_images)
        except ImageDownloadError:
            logger.warning('Не удалось обновить фото JapanCar товара %s', jc_product.id, exc_info=True)

    return True


def _deactivate_missing_products(*, jc_seller: JCSeller, seen_product_ids: set[int], export_only: bool) -> int:
    stale_products = JCProduct.objects.filter(seller=jc_seller)
    if seen_product_ids:
        stale_products = stale_products.exclude(id__in=seen_product_ids)

    if export_only:
        return stale_products.update(is_active=False)

    product_ids = list(stale_products.exclude(product__isnull=True).values_list('product_id', flat=True))
    updated_count = stale_products.update(is_active=False)

    if product_ids:
        if jc_seller.warehouse_id:
            ProductStock.objects.filter(product_id__in=product_ids, warehouse_id=jc_seller.warehouse_id).update(
                is_active=False,
            )
        Product.objects.filter(id__in=product_ids).update(is_active=False)

    return updated_count


def _sync_export_photos(*, product: JCProduct, client: APIClient) -> None:
    image_urls = get_image_urls(product.data)
    if not image_urls and product.photos_count:
        raise ImageDownloadError('JapanCar сообщил о фото, но не вернул ссылки')

    images = download_images(http_client=client, image_urls=image_urls) if image_urls else []
    replace_export_images(product=product, images=images)


def _validate_catalog_destination(jc_seller: JCSeller) -> None:
    if not jc_seller.warehouse_id:
        return
    if not jc_seller.warehouse.seller_branch_id:
        raise ValidationError('Укажите для продавца JapanCar склад, привязанный к филиалу продавца DVIG')
    if (
        JCProduct.objects.filter(seller=jc_seller, product__isnull=False)
        .exclude(product__seller_id=jc_seller.warehouse.seller_branch.seller_id)
        .exists()
    ):
        raise ValidationError('Товары JapanCar уже опубликованы у другого продавца. Проверьте привязку склада.')


def import_japancar_seller(
    jc_seller_id: int,
    *,
    api_client: APIClient | None = None,
    crawler_cls: type[Crowler] = Crowler,
    max_products: int | None = None,
    export_only: bool = False,
    report_progress: Callable[[ImportStats], None] = lambda _stats: None,
) -> ImportStats:
    """Импортирует товары продавца для каталога или выгрузки, сохраняя ассортимент при пробном запуске"""
    if max_products is not None and max_products < 1:
        raise ValueError('Лимит товаров должен быть положительным')
    jc_seller = JCSeller.objects.select_related(
        'warehouse',
        'warehouse__seller_branch',
        'warehouse__seller_branch__seller',
    ).get(id=jc_seller_id)
    if not export_only:
        _validate_catalog_destination(jc_seller)

    client = api_client or APIClient()
    crawler = crawler_cls(seller_id=jc_seller.id, api_client=client)
    if export_only:
        crawler.include_without_photos = True
    stats = ImportStats()
    seen_product_ids: set[int] = set()

    products = crawler.get_products()
    if max_products is not None:
        products = islice(products, max_products)
    for data in products:
        report_progress(stats)
        raw_product_id = get_japancar_id(data)
        if raw_product_id:
            with suppress(ValueError):
                seen_product_ids.add(int(raw_product_id))
            stats.seen += 1

        try:
            saved = _save_jc_product(jc_seller=jc_seller, data=data, export_only=export_only)
            stats.raw_saved += 1
        except ProductSkippedError as exc:
            stats.skipped += 1
            logger.info('JapanCar товар пропущен: %s', exc)
            continue

        if export_only:
            try:
                _sync_export_photos(product=saved.product, client=client)
            except ImageDownloadError:
                stats.photo_errors += 1
                logger.warning('Не удалось подготовить фото для выгрузки товара %s', saved.product.pk, exc_info=True)
            continue

        try:
            if _publish_jc_product(saved=saved, http_client=client):
                stats.published += 1
            else:
                stats.skipped += 1
        except ImageDownloadError:
            stats.skipped += 1
            logger.warning('Не удалось подготовить фото для товара %s', saved.product.id, exc_info=True)

    if max_products is None:
        stats.deactivated = _deactivate_missing_products(
            jc_seller=jc_seller, seen_product_ids=seen_product_ids, export_only=export_only
        )

    if not export_only:
        sync_japancar_fitments(jc_seller_id=jc_seller_id)
    report_progress(stats)
    return stats


def _create_or_update_fitment(*, jc_product: JCProduct, vehicle_body, vehicle_engine) -> bool:
    return bool(
        publish_supplier_fitments(
            product=jc_product.product,
            source='japancar',
            source_id=str(jc_product.pk),
            candidates=[{'generation': vehicle_body.generation, 'body': vehicle_body, 'engine': vehicle_engine}],
        )
    )


def sync_japancar_fitments(jc_seller_id: int | None = None) -> FitmentStats:
    queryset = JCProduct.objects.filter(is_active=True, product__isnull=False, product__is_active=True)
    if jc_seller_id is not None:
        queryset = queryset.filter(seller_id=jc_seller_id)

    queryset = queryset.select_related('product').prefetch_related(
        'bodies__vehicle_body__generation',
        'engines__vehicle_engine',
    )

    stats = FitmentStats()
    for jc_product in queryset.iterator(chunk_size=500):
        stats.processed += 1

        mapped_bodies = [body.vehicle_body for body in jc_product.bodies.all() if body.vehicle_body_id]
        raw_engines = list(jc_product.engines.all())
        mapped_engines = [engine.vehicle_engine for engine in raw_engines if engine.vehicle_engine_id]

        if not mapped_bodies:
            stats.skipped += 1
            continue

        if raw_engines and not mapped_engines:
            stats.skipped += 1
            continue

        engines = mapped_engines or [None]
        created_any = False
        for vehicle_body in mapped_bodies:
            for vehicle_engine in engines:
                created_any = (
                    _create_or_update_fitment(
                        jc_product=jc_product,
                        vehicle_body=vehicle_body,
                        vehicle_engine=vehicle_engine,
                    )
                    or created_any
                )

        if created_any:
            stats.created_or_updated += 1
        else:
            stats.skipped += 1

    return stats


def sync_japancar_vehicle_models_by_name(jc_mark_id: int | None = None) -> VehicleModelLinkStats:
    """Автосвязь JCModel -> vehicle.Model по уже связанной марке и точному имени модели"""

    queryset = JCModel.objects.filter(vehicle_model__isnull=True, mark__vehicle_mark__isnull=False)
    if jc_mark_id is not None:
        queryset = queryset.filter(mark_id=jc_mark_id)

    queryset = queryset.select_related('mark__vehicle_mark').order_by('mark_id', 'name')
    jc_models = list(queryset)
    stats = VehicleModelLinkStats(processed=len(jc_models))
    if not jc_models:
        return stats

    vehicle_mark_ids = {jc_model.mark.vehicle_mark_id for jc_model in jc_models}
    vehicle_models_by_key: dict[tuple[int, str], list[VehicleModel]] = {}
    for vehicle_model in VehicleModel.objects.filter(mark_id__in=vehicle_mark_ids).only('id', 'mark_id', 'name'):
        key = (vehicle_model.mark_id, _normalize_model_name_for_match(vehicle_model.name))
        vehicle_models_by_key.setdefault(key, []).append(vehicle_model)

    now = timezone.now()
    models_to_update: list[JCModel] = []
    for jc_model in jc_models:
        key = (jc_model.mark.vehicle_mark_id, _normalize_model_name_for_match(jc_model.name))
        vehicle_models = vehicle_models_by_key.get(key, [])

        if not vehicle_models:
            stats.not_found += 1
            continue

        if len(vehicle_models) > 1:
            stats.ambiguous += 1
            continue

        jc_model.vehicle_model = vehicle_models[0]
        jc_model.updated_at = now
        models_to_update.append(jc_model)

    if models_to_update:
        JCModel.objects.bulk_update(models_to_update, fields=['vehicle_model', 'updated_at'], batch_size=1000)
        stats.linked = len(models_to_update)

    return stats
