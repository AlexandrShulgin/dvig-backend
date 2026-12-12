from typing import Any

from math import isnan
from time import sleep
from uuid import uuid4
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from pathlib import Path
from datetime import timedelta
from itertools import batched

from django import forms
from django.db import transaction
from django.utils import timezone
from django.db.models import Q
from django.core.files.storage import storages

from httpx import TimeoutException
from openpyxl import load_workbook

from etl.wrapper import flow, ETLWrapper, ETLParameter
from etl.registry import register_etl
from suppliers.common.excel import open_excel_source

from .models import FABrand, FAStock, FAProduct, FAWarehouse


BULK_BATCH_SIZE = 1000
PRICE_QUANTUM = Decimal('0.01')
EXCEL_COLUMNS = {
    'brand': 'ГРУППА',
    'article': '№ ПРОИЗВ.',
    'name': 'НАИМЕНОВАНИЕ',
    'applicability': 'МОДЕЛЬ',
    'price': 'ЦЕНА, РУБ',
    'quantity': 'НАЛичие',
    'minimum_order_quantity': 'КРАТНОСТЬ',
    'external_id': 'КОД',
    'is_returnable': 'Возможность возврата',
}

ForumAutoItem = dict[str, Any]


def normalize_text(value: Any) -> str:
    if value is None or (isinstance(value, float) and isnan(value)):
        return ''
    return str(value).strip()


def parse_integer(value: Any, *, field_name: str, row_number: int, minimum: int = 0, maximum: int = 2147483647) -> int:
    try:
        parsed = Decimal(str(value).strip())
    except InvalidOperation:
        raise ValueError(f'Строка {row_number}: поле «{field_name}» должно быть целым числом') from None

    if not parsed.is_finite() or parsed != parsed.to_integral_value() or not minimum <= parsed <= maximum:
        raise ValueError(f'Строка {row_number}: некорректное значение поля «{field_name}»: {value}')
    return int(parsed)


def parse_price(value: Any, *, row_number: int) -> Decimal:
    try:
        price = Decimal(str(value).strip().replace(',', '.')).quantize(PRICE_QUANTUM, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise ValueError(f'Строка {row_number}: некорректная цена: {value}') from None

    if not price.is_finite() or not 0 < price <= Decimal('99999999.99'):
        raise ValueError(f'Строка {row_number}: цена должна быть больше нуля и не превышать 99999999.99')
    return price


def parse_returnable(value: Any, *, row_number: int) -> bool:
    normalized = normalize_text(value).upper()
    if normalized == 'ДА':
        return True
    if normalized == 'НЕТ':
        return False
    raise ValueError(f'Строка {row_number}: возможность возврата должна быть «ДА» или «НЕТ»')


def read_forum_auto_excel(file, *, filename: str | None = None) -> list[ForumAutoItem]:
    """Читает и полностью валидирует Excel ForumAuto"""

    filename = filename or str(getattr(file, 'name', file))
    with open_excel_source(file, filename=filename) as source:
        return _read_forum_auto_workbook(source)


def _read_forum_auto_workbook(file) -> list[ForumAutoItem]:
    """Читает и полностью валидирует строки прайс-листа ForumAuto"""
    workbook = load_workbook(file, read_only=True, data_only=True)
    try:
        if 'PRICE' not in workbook.sheetnames:
            raise ValueError('В Excel отсутствует лист PRICE')
        worksheet = workbook['PRICE']
        header_row = next(worksheet.iter_rows(min_row=3, max_row=3, values_only=True), ())
        headers = {normalize_text(value): index for index, value in enumerate(header_row)}
        missing_columns = set(EXCEL_COLUMNS.values()) - set(headers)
        if missing_columns:
            raise ValueError(f'В Excel отсутствуют колонки: {", ".join(sorted(missing_columns))}')

        items: list[ForumAutoItem] = []
        seen_external_ids: set[int] = set()
        for row_number, row in enumerate(worksheet.iter_rows(min_row=4, values_only=True), start=4):
            if not any(value is not None for value in row):
                continue

            def value(key, row=row):
                return row[headers[EXCEL_COLUMNS[key]]]

            brand = normalize_text(value('brand'))
            article = normalize_text(value('article'))
            if not brand or not article:
                raise ValueError(f'Строка {row_number}: бренд и артикул обязательны')
            name = normalize_text(value('name'))
            if len(brand) > 64 or len(article) > 64 or len(name) > 255:
                raise ValueError(f'Строка {row_number}: превышена длина бренда, артикула или названия')

            external_id = parse_integer(
                value('external_id'),
                field_name=EXCEL_COLUMNS['external_id'],
                row_number=row_number,
                minimum=1,
                maximum=9223372036854775807,
            )
            if external_id in seen_external_ids:
                raise ValueError(f'Строка {row_number}: код ForumAuto {external_id} повторяется в файле')
            seen_external_ids.add(external_id)
            items.append(
                {
                    'external_id': external_id,
                    'brand': brand,
                    'article': article,
                    'name': name,
                    'applicability': normalize_text(value('applicability')),
                    'price': parse_price(value('price'), row_number=row_number),
                    'quantity': parse_integer(
                        value('quantity'), field_name=EXCEL_COLUMNS['quantity'], row_number=row_number
                    ),
                    'minimum_order_quantity': parse_integer(
                        value('minimum_order_quantity'),
                        field_name=EXCEL_COLUMNS['minimum_order_quantity'],
                        row_number=row_number,
                        minimum=1,
                    ),
                    'is_returnable': parse_returnable(value('is_returnable'), row_number=row_number),
                }
            )
        if not items:
            raise ValueError('Excel ForumAuto не содержит товаров')
        return items
    finally:
        workbook.close()


def get_product_ids(external_ids) -> dict[int, int]:
    product_ids = {}
    for external_id_batch in batched(external_ids, BULK_BATCH_SIZE, strict=False):
        product_ids.update(FAProduct.objects.filter(external_id__in=external_id_batch).values_list('external_id', 'id'))
    return product_ids


@transaction.atomic
def save_forum_auto_products(items: list[ForumAutoItem]) -> dict[str, int]:
    """Создаёт и обновляет карточки товаров ForumAuto"""

    brand_names = sorted({item['brand'] for item in items})
    FABrand.objects.bulk_create(
        [FABrand(name=name) for name in brand_names],
        batch_size=BULK_BATCH_SIZE,
        ignore_conflicts=True,
    )
    brand_ids = {}
    for brand_batch in batched(brand_names, BULK_BATCH_SIZE, strict=False):
        brand_ids.update(FABrand.objects.filter(name__in=brand_batch).values_list('name', 'id'))
    external_ids = {item['external_id'] for item in items}
    existing_ids = set()
    for external_id_batch in batched(external_ids, BULK_BATCH_SIZE, strict=False):
        existing_ids.update(
            FAProduct.objects.filter(external_id__in=external_id_batch).values_list('external_id', flat=True)
        )
    for item_batch in batched(items, BULK_BATCH_SIZE, strict=False):
        FAProduct.objects.bulk_create(
            [
                FAProduct(
                    external_id=item['external_id'],
                    brand_id=brand_ids[item['brand']],
                    article=item['article'],
                    name=item['name'],
                    applicability=item['applicability'],
                    minimum_order_quantity=item['minimum_order_quantity'],
                    is_returnable=item['is_returnable'],
                )
                for item in item_batch
            ],
            update_conflicts=True,
            unique_fields=['external_id'],
            update_fields=[
                'brand',
                'article',
                'name',
                'applicability',
                'minimum_order_quantity',
                'is_returnable',
                'updated_at',
            ],
        )
    return {'created': len(external_ids - existing_ids), 'updated': len(existing_ids)}


def save_forum_auto_stocks(items: list[ForumAutoItem], warehouse_id: int, *, logger=None) -> dict[str, int]:
    """Сохраняет полный снимок цен и остатков выбранного склада"""

    from .publisher import sync_catalog_stocks

    if not items:
        raise ValueError('Пустой снимок ForumAuto: остатки не изменены')
    external_ids = {item['external_id'] for item in items}
    product_ids = get_product_ids(external_ids)
    cutoff = timezone.now()
    with transaction.atomic():
        warehouse = FAWarehouse.objects.select_for_update().get(pk=warehouse_id, is_active=True)
        existing_positive = set(
            FAStock.objects.filter(warehouse_id=warehouse_id, quantity__gt=0).values_list(
                'product__external_id', flat=True
            )
        )
        FAStock.objects.filter(warehouse_id=warehouse_id, quantity__gt=0).update(quantity=0, updated_at=cutoff)
        for item_batch in batched(items, BULK_BATCH_SIZE, strict=False):
            FAStock.objects.bulk_create(
                [
                    FAStock(
                        product_id=product_ids[item['external_id']],
                        warehouse_id=warehouse_id,
                        wholesale_price=item['price'],
                        quantity=item['quantity'],
                    )
                    for item in item_batch
                ],
                update_conflicts=True,
                unique_fields=['product', 'warehouse'],
                update_fields=['wholesale_price', 'quantity', 'updated_at'],
            )
        if warehouse.warehouse_id:
            sync_catalog_stocks(warehouse_ids=[warehouse.warehouse_id], logger=logger)
    return {'saved': len(items), 'zeroed': len(existing_positive - external_ids)}


@register_etl
class ForumAutoExcelETL(ETLWrapper):
    """Загрузка полного прайс-листа ForumAuto из Excel"""

    file_path: str | None = None
    file_storage_name: str | None = None
    warehouse_id: int | None = None
    product_ids: list[int]
    concurrency_key = 'supplier:forum_auto'
    concurrency_timeout = 60 * 60 * 48

    input_parameters = (
        ETLParameter(
            name='file',
            field_class=forms.FileField,
            label='Excel файл',
            help_text='Excel или ZIP с одним Excel-файлом ForumAuto с листом PRICE.',
        ),
        ETLParameter(
            name='warehouse',
            field_class=forms.ModelChoiceField,
            label='Склад',
            help_text='Склад ForumAuto, для которого загружаются цены и остатки.',
            field_kwargs={
                'queryset': FAWarehouse.objects.filter(is_active=True).order_by('name'),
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
        suffix = Path(uploaded_file.name).suffix or '.xlsx'
        storage_name = storages['private'].save(
            name=f'etl/forum_auto/{uuid4().hex}{suffix}',
            content=uploaded_file,
        )
        return {'file_storage_name': storage_name, 'warehouse_id': parameters['warehouse'].pk}

    @classmethod
    def cleanup_serialized_run_parameters(cls, parameters: dict[str, Any]):
        if storage_name := parameters.get('file_storage_name'):
            storages['private'].delete(storage_name)

    def start_with_parameters(self, **parameters):
        if 'file' in parameters:
            parameters = self.serialize_run_parameters(parameters)
            try:
                return self.start(**parameters)
            finally:
                self.cleanup_serialized_run_parameters(parameters)
        return self.start(**parameters)

    @flow(step=1)
    def flow_load_excel(self, items) -> list[ForumAutoItem]:
        """Загрузка и проверка Excel"""

        if not self.file_path and not self.file_storage_name:
            raise ValueError('file_path or file_storage_name is required')
        if self.file_path:
            return read_forum_auto_excel(self.file_path)
        with storages['private'].open(self.file_storage_name, mode='rb') as file:
            return read_forum_auto_excel(file, filename=self.file_storage_name)

    @flow(step=2)
    def flow_save_snapshot(self, items: list[ForumAutoItem]) -> dict[str, int]:
        """Атомарное сохранение товаров, цен и остатков выбранного склада"""

        if self.warehouse_id is None:
            raise ValueError('warehouse_id is required')
        if self.current_step:
            self.current_step.update_progress(0)
        self.logger.info('Сохранение снимка ForumAuto: %s строк, склад %s', len(items), self.warehouse_id)
        self._flush_log_buffer()
        external_ids = {item['external_id'] for item in items}
        existing_external_ids = set(
            FAProduct.objects.filter(external_id__in=external_ids).values_list('external_id', flat=True)
        )
        with transaction.atomic():
            FAWarehouse.objects.select_for_update().get(pk=self.warehouse_id, is_active=True)
            self.logger.info('Сохранение товаров ForumAuto')
            product_stats = save_forum_auto_products(items)
            self.logger.info('Товары ForumAuto сохранены; сохранение остатков')
            stats = {**product_stats, **save_forum_auto_stocks(items, self.warehouse_id, logger=self.logger)}
        product_ids = get_product_ids(external_ids)
        self.product_ids = list(product_ids.values())
        self.new_product_ids = [
            product_id for external_id, product_id in product_ids.items() if external_id not in existing_external_ids
        ]
        self.logger.info('Импорт ForumAuto: %s', stats)
        return stats

    @flow(step=3)
    def flow_load_new_product_images(self, stats):
        """Загрузка фотографий новых товаров"""

        if not self.new_product_ids:
            return stats

        product_ids = self.product_ids
        self.product_ids = self.new_product_ids
        self.refresh = True
        try:
            image_stats = ForumAutoImagesETL.flow_images(self, None)
        finally:
            self.product_ids = product_ids

        stats.update({f'images_{key}': value for key, value in image_stats.items()})
        return stats

    @flow(step=4)
    def flow_sync_catalog(self, stats):
        """Публикация товаров и обновление остатков каталога"""

        from .publisher import publish_products

        def update_progress(processed: int, total: int):
            if self.current_step and total:
                self.current_step.update_progress(processed / total * 100)

        publish_stats = publish_products(
            product_ids=self.product_ids, progress_callback=update_progress, logger=self.logger
        )
        stats.update({f'catalog_{key}': value for key, value in publish_stats.items()})
        return stats


@register_etl
class ForumAutoCatalogPublishETL(ETLWrapper):
    """Публикация товаров ForumAuto в каталог"""

    concurrency_key = 'supplier:forum_auto'
    # ponytail: full photo import can take more than six hours; split runs if it exceeds two days
    concurrency_timeout = 60 * 60 * 48

    def start(self, *args, product_ids=None, **kwargs):
        self.product_ids = product_ids
        return self.run()

    def start_with_parameters(self, **parameters):
        return self.start(product_ids=parameters.get('product_ids'))

    @flow(step=1)
    def flow_publish(self, items):
        """Публикация сопоставленных товаров и синхронизация остатков"""

        from .publisher import publish_products

        def update_progress(processed, total):
            if self.current_step and total:
                self.current_step.update_progress(processed / total * 100)

        stats = publish_products(product_ids=self.product_ids, progress_callback=update_progress, logger=self.logger)
        self.logger.info('Публикация ForumAuto: %s', stats)
        return stats


@register_etl
class ForumAutoImagesETL(ETLWrapper):
    """Загрузка фотографий ForumAuto"""

    concurrency_key = 'supplier:forum_auto'
    concurrency_timeout = ForumAutoCatalogPublishETL.concurrency_timeout
    input_parameters = (
        ETLParameter(
            name='refresh',
            field_class=forms.BooleanField,
            label='Повторно проверить уже обработанные товары',
            field_kwargs={'required': False},
        ),
    )

    def start(self, *args, product_ids=None, refresh=False, **kwargs):
        self.product_ids = product_ids
        self.refresh = refresh
        return self.run()

    def start_with_parameters(self, **parameters):
        return self.start(**parameters)

    @flow(step=1)
    def flow_images(self, items):
        """Сохранение оригиналов фотографий из авторизованных карточек"""

        from .images import ForumAutoImageClient, update_product_images

        products = FAProduct.objects.filter(is_active=True)
        if self.product_ids is not None:
            products = products.filter(pk__in=self.product_ids)
        if not self.refresh:
            retry_before = timezone.now() - timedelta(days=7)
            products = products.filter(Q(images_checked_at__isnull=True) | Q(images_checked_at__lt=retry_before))
        total = products.count()
        stats = {'checked': 0, 'pictures': 0, 'errors': 0, 'timeouts': 0}
        with ForumAutoImageClient() as client:
            for source in products.iterator(chunk_size=1000):
                try:
                    stats['pictures'] += update_product_images(source, client)
                except TimeoutException:
                    stats['timeouts'] += 1
                except Exception:
                    stats['errors'] += 1
                    self.logger.warning('Не удалось обновить фото ForumAuto товара %s', source.id, exc_info=True)
                stats['checked'] += 1
                if self.current_step and total:
                    self.current_step.update_progress(stats['checked'] / total * 100)
                sleep(0.5)
        self.logger.info('Фотографии ForumAuto: %s', stats)
        return stats


@register_etl
class ForumAutoAllImagesRefreshETL(ForumAutoImagesETL):
    """Принудительная перезагрузка фотографий всех активных товаров ForumAuto"""

    input_parameters = ()

    def start(self, *args, product_ids=None, **kwargs):
        return super().start(product_ids=product_ids, refresh=True)
