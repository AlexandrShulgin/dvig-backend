"""Синхронизация кроссов Rossko (RSCross) в связи каталога (catalog.ProductAnalogue)."""

import logging

from itertools import chain, islice
from collections.abc import Iterable

from django.db import transaction
from django.db.models import Q

from catalog.models import ProductAnalogue, ProductAnalogueSource, ProductRelationTypeChoices

from .models import RSCross, RSProduct, ROSSKO_PAIR_SNAPSHOT_FILTER


logger = logging.getLogger(__name__)

# Секция ответа Rossko → тип связи каталога (все известные секции — явно)
SECTION_TO_RELATION = {
    'crosses': ProductRelationTypeChoices.CROSS,
    'originals': ProductRelationTypeChoices.CROSS,
    'analogues': ProductRelationTypeChoices.REPLACE,
    'kits': ProductRelationTypeChoices.RELATED,
}
# Неизвестные секции консервативно считаем сопутствующими товарами.
_DEFAULT_RELATION = ProductRelationTypeChoices.RELATED
# CROSS/REPLACE пишутся в обе стороны; RELATED — только от источника к цели.
_BIDIRECTIONAL = (ProductRelationTypeChoices.CROSS, ProductRelationTypeChoices.REPLACE)
_SYNC_BATCH_SIZE = 2_000


def is_pair_detail(row: dict) -> bool:
    return row.get('crossType') == 'PairDetail' or row.get('isPair') is True


def rossko_pair_snapshots():
    return RSProduct.objects.filter(ROSSKO_PAIR_SNAPSHOT_FILTER).order_by()


def iter_pair_guids(guid: str, snapshot: dict) -> Iterable[tuple[str, str]]:
    """Извлекает GUID обеих деталей из ответа Crosses"""
    for row in snapshot.get('pair') or []:
        if isinstance(row, dict) and (row.get('pairGuid') or guid) == guid:
            target = row.get('guid')
            if isinstance(target, str) and target and target != guid:
                yield guid, target

    for row in snapshot.get('crosses') or []:
        if isinstance(row, dict) and is_pair_detail(row):
            anchor, target = row.get('pairGuid'), row.get('guid')
            if all(isinstance(value, str) and value for value in (anchor, target)) and anchor != target:
                yield anchor, target


def _iter_pair_keys(batch_size: int) -> Iterable[tuple[int, int, str]]:
    snapshots = rossko_pair_snapshots().values_list('guid', 'raw_crosses').iterator(chunk_size=batch_size)
    pairs = (pair for guid, snapshot in snapshots for pair in iter_pair_guids(guid, snapshot))
    while batch := list(islice(pairs, batch_size)):
        guids = {guid for pair in batch for guid in pair}
        product_ids = dict(
            RSProduct.objects.filter(guid__in=guids, product__isnull=False).values_list('guid', 'product_id')
        )
        for anchor, target in batch:
            left_id, right_id = product_ids.get(anchor), product_ids.get(target)
            if left_id is not None and right_id is not None and left_id != right_id:
                yield left_id, right_id, ProductRelationTypeChoices.PAIR
                yield right_id, left_id, ProductRelationTypeChoices.PAIR


def _iter_analogue_keys(
    cross_rows: Iterable[tuple[int, int, int, str]],
    selected_rs_product_ids: set[int] | None,
) -> Iterable[tuple[int, int, str]]:
    for source_rs_product_id, source_product_id, target_product_id, section in cross_rows:
        if source_product_id == target_product_id:
            continue

        relation_type = SECTION_TO_RELATION.get(section, _DEFAULT_RELATION)
        is_selected_source = selected_rs_product_ids is None or source_rs_product_id in selected_rs_product_ids
        if is_selected_source or relation_type in _BIDIRECTIONAL:
            yield source_product_id, target_product_id, relation_type
        if relation_type in _BIDIRECTIONAL:
            yield target_product_id, source_product_id, relation_type


def _bulk_create_analogues(keys: Iterable[tuple[int, int, str]], *, batch_size: int) -> int:
    pending: dict[tuple[int, int, str], ProductAnalogue] = {}
    processed = 0

    for product_id, analogue_id, relation_type in keys:
        key = product_id, analogue_id, relation_type
        if key not in pending:
            pending[key] = ProductAnalogue(
                product_id=product_id,
                analogue_id=analogue_id,
                source=ProductAnalogueSource.ROSSKO,
                relation_type=relation_type,
            )
        if len(pending) < batch_size:
            continue

        ProductAnalogue.objects.bulk_create(list(pending.values()), ignore_conflicts=True, batch_size=batch_size)
        processed += len(pending)
        pending.clear()

    if pending:
        ProductAnalogue.objects.bulk_create(list(pending.values()), ignore_conflicts=True, batch_size=batch_size)
        processed += len(pending)

    return processed


def sync_rossko_product_analogues(
    *,
    rs_product_ids: list[int] | None = None,
    batch_size: int = _SYNC_BATCH_SIZE,
) -> int:
    """Потоково синхронизирует RSCross в catalog.ProductAnalogue

    Полный запуск пересобирает все связи Rossko. Частичный запуск пересобирает
    исходящие связи выбранных товаров и двусторонние связи, которые их касаются.
    Пары пересобираются по последним ответам Crosses, включая карточки аналогов.
    """

    source = ProductAnalogueSource.ROSSKO
    selected_rs_product_ids = set(rs_product_ids) if rs_product_ids else None
    cross_queryset = RSCross.objects.filter(
        source_product__product__isnull=False,
        product__product__isnull=False,
    ).exclude(Q(section='pair') | Q(cross_type='PairDetail') | Q(is_pair=True))

    with transaction.atomic():
        if selected_rs_product_ids is None:
            ProductAnalogue.objects.filter(source=source).delete()
        else:
            selected_product_ids = set(
                RSProduct.objects.filter(id__in=selected_rs_product_ids, product__isnull=False).values_list(
                    'product_id',
                    flat=True,
                )
            )
            if not selected_product_ids:
                return 0
            # Пара аналогов может прийти в ответе по третьей карточке.
            ProductAnalogue.objects.filter(source=source, relation_type=ProductRelationTypeChoices.PAIR).delete()

            ProductAnalogue.objects.filter(
                Q(product_id__in=selected_product_ids) | Q(analogue_id__in=selected_product_ids),
                source=source,
                relation_type__in=_BIDIRECTIONAL,
            ).delete()
            ProductAnalogue.objects.filter(
                product_id__in=selected_product_ids,
                source=source,
                relation_type=ProductRelationTypeChoices.RELATED,
            ).delete()
            cross_queryset = cross_queryset.filter(
                Q(source_product_id__in=selected_rs_product_ids) | Q(product_id__in=selected_rs_product_ids)
            )

        cross_rows = (
            cross_queryset.order_by()
            .values_list(
                'source_product_id',
                'source_product__product_id',
                'product__product_id',
                'section',
            )
            .iterator(chunk_size=batch_size)
        )
        processed = _bulk_create_analogues(
            chain(_iter_analogue_keys(cross_rows, selected_rs_product_ids), _iter_pair_keys(batch_size)),
            batch_size=batch_size,
        )

    logger.info('Синхронизировано аналогов Rossko: %s', processed)
    return processed
