import logging

import re
import csv

from io import TextIOWrapper
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zipfile import ZipFile, BadZipFile
from contextlib import ExitStack

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator


CSV_COLUMNS = (
    'Бренд',
    'Каталожный номер',
    'Описание',
    'Остаток',
    'Кратность отгрузки',
    'Валюта',
    'Цена',
    'Штрихкод',
    'ТН ВЭД',
    'Требуется сертификат',
    'Ссылка на сертификат',
)
MAX_CSV_SIZE = 250 * 1024 * 1024
logger = logging.getLogger(__name__)


def read_shatem_price(source, *, filename: str | None = None) -> list[dict]:
    """Читает и проверяет CSV Windows-1251 или ZIP с единственным CSV без распаковки на диск"""
    filename = filename or str(getattr(source, 'name', source))
    try:
        with ExitStack() as stack:
            if Path(filename).suffix.lower() == '.zip':
                archive = stack.enter_context(ZipFile(source))
                members = [
                    item
                    for item in archive.infolist()
                    if not item.is_dir() and Path(item.filename).suffix.lower() == '.csv'
                ]
                if len(members) != 1:
                    raise ValueError(f'В ZIP должен быть ровно один CSV-файл, найдено: {len(members)}')
                if members[0].file_size > MAX_CSV_SIZE:
                    raise ValueError('CSV в ZIP превышает 250 МБ')
                binary = stack.enter_context(archive.open(members[0]))
            else:
                binary = stack.enter_context(Path(source).open('rb')) if isinstance(source, (str, Path)) else source
            text = TextIOWrapper(binary, encoding='cp1251', newline='')
            try:
                return _read_csv(text)
            finally:
                text.detach()
    except BadZipFile as exc:
        raise ValueError('Повреждённый ZIP-файл') from exc
    except (UnicodeDecodeError, csv.Error) as exc:
        raise ValueError('Некорректный CSV Windows-1251') from exc


def _read_csv(source) -> list[dict]:
    """Проверяет заголовки, числовые значения и уникальность товаров до сохранения снимка"""
    reader = csv.DictReader(source, delimiter=';', strict=True)
    headers = reader.fieldnames or []
    missing = set(CSV_COLUMNS) - set(headers)
    if missing or len(headers) != len(set(headers)):
        raise ValueError(f'Некорректные заголовки CSV, отсутствуют: {", ".join(sorted(missing))}')
    items = []
    seen = set()
    duplicates = set()
    for raw_row in reader:
        row_number = reader.line_num
        if not any(raw_row.values()):
            continue
        if None in raw_row or any(value is None for value in raw_row.values()):
            raise ValueError(f'Строка {row_number}: число колонок не совпадает с заголовком')
        row = {key: value.strip() for key, value in raw_row.items()}
        brand, article = row['Бренд'], row['Каталожный номер']
        if not brand or not article or len(brand) > 64 or len(article) > 64:
            raise ValueError(f'Строка {row_number}: некорректный бренд или каталожный номер')
        key = (brand, article)
        if key in seen:
            duplicates.add(key)
            logger.warning(
                'Строка %s: повторный товар %s %s — все строки этого товара исключены', row_number, brand, article
            )
            continue
        seen.add(key)
        quantity = row['Остаток']
        if not re.fullmatch(r'[0-9]+>?', quantity):
            raise ValueError(f'Строка {row_number}: некорректный остаток {quantity}')
        count = _integer(quantity.removesuffix('>'), minimum=0, maximum=32767, row_number=row_number)
        minimum = _integer(row['Кратность отгрузки'], minimum=0, row_number=row_number) or 1
        price = _price(row['Цена'], row_number=row_number)
        if row['Валюта'] != 'RUB':
            raise ValueError(f'Строка {row_number}: поддерживается только RUB')
        if row['Требуется сертификат'] not in {'Да', 'Нет'}:
            raise ValueError(f'Строка {row_number}: требуется сертификат должно быть «Да» или «Нет»')
        if len(row['Штрихкод']) > 64 or len(row['ТН ВЭД']) > 32:
            raise ValueError(f'Строка {row_number}: превышена длина поля')
        if row['Ссылка на сертификат']:
            try:
                URLValidator(schemes=['http', 'https'])(row['Ссылка на сертификат'])
            except ValidationError:
                logger.warning(
                    'Строка %s: пропущен товар %s %s — некорректная ссылка на сертификат', row_number, brand, article
                )
                continue
        items.append(
            {
                'brand': brand,
                'article': article,
                'description': row['Описание'],
                'quantity': count,
                'quantity_type': 'more_than' if quantity.endswith('>') else 'exact',
                'price': price,
                'minimum_order_quantity': minimum,
                'barcode': row['Штрихкод'],
                'customs_code': row['ТН ВЭД'],
                'certificate_required': row['Требуется сертификат'] == 'Да',
                'certificate_url': row['Ссылка на сертификат'],
            }
        )
    items = [item for item in items if (item['brand'], item['article']) not in duplicates]
    if not items:
        raise ValueError('Прайс Шате-М не содержит товаров')
    return items


def _integer(value: str, *, minimum: int, row_number: int, maximum: int = 999999999) -> int:
    if not value.isascii() or not value.isdecimal() or not minimum <= int(value) <= maximum:
        raise ValueError(f'Строка {row_number}: некорректное количество {value}')
    return int(value)


def _price(value: str, *, row_number: int) -> Decimal:
    try:
        price = Decimal(value.replace(',', '.'))
        if not price.is_finite() or not 0 < price <= Decimal('99999999.9999'):
            raise ValueError(f'Строка {row_number}: некорректная цена')
        if price != price.quantize(Decimal('0.0001')):
            raise ValueError(f'Строка {row_number}: у цены больше четырёх знаков после запятой')
    except InvalidOperation as exc:
        raise ValueError(f'Строка {row_number}: некорректная цена') from exc
    return price
