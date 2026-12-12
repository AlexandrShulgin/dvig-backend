from typing import BinaryIO

from itertools import chain

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

from project.storages import public_media_direct_storage

from .models import JCProduct
from .normalizers import (
    get_marking,
    split_codes,
    format_codes,
    get_model_name,
    get_description,
    build_product_name,
    format_installation_for_name,
)


DROM_COLUMNS = (
    'Название',
    'Сторона',
    'Маркировка',
    'Марка',
    'Модель',
    'Номер кузова',
    'Модель двигателя',
    'Фотографии',
    'Описание',
    'Цена',
)


def _drom_price(price: int) -> int:
    if price < 500:
        multiplier = 200
    elif price < 11_000:
        multiplier = 140
    elif price < 20_000:
        multiplier = 130
    elif price < 30_000:
        multiplier = 125
    else:
        multiplier = 120

    steps, remainder = divmod(price * multiplier, 500 * 100)
    return (steps + (1 if remainder else 0)) * 500


def _product_row(product: JCProduct) -> tuple:
    data = product.data
    mark_name = product.mark.name_format or product.mark.name
    model_name = product.model.name if product.model else get_model_name(data)
    part_type_name = product.part_type.name
    description = get_description(data)
    return (
        build_product_name(part_type_name=part_type_name, data=data, mark_name=mark_name, model_name=model_name)
        or product.name,
        format_installation_for_name(data, part_type_name=part_type_name),
        get_marking(data) or product.marking or '',
        mark_name,
        model_name,
        format_codes(split_codes(data.get('bodyN'))),
        format_codes(split_codes(data.get('engineN'))),
        ', '.join(public_media_direct_storage.url(picture.image.name) for picture in product.pictures.all()),
        f'{description} Складской артикул: {product.pk}'.strip(),
        _drom_price(product.price),
    )


def write_drom_workbook(*, seller_id: int, file: BinaryIO) -> bool:
    products = (
        JCProduct.objects.filter(seller_id=seller_id, is_active=True)
        .select_related('part_type', 'mark', 'model')
        .prefetch_related('pictures')
        .order_by('pk')
        .iterator(chunk_size=500)
    )
    first_product = next(products, None)
    if first_product is None:
        return False

    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet('Лист1')
    sheet.append(DROM_COLUMNS)

    for product in chain((first_product,), products):
        *texts, price = _product_row(product)
        cells = []
        for value in texts:
            cell = WriteOnlyCell(sheet, value=value)
            cell.data_type = 's'
            cells.append(cell)
        sheet.append([*cells, price])
    workbook.save(file)
    return True
