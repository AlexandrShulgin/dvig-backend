from pathlib import Path
from dataclasses import dataclass

from django.db import transaction
from django.core.management.base import BaseCommand, CommandError

from slugify import slugify
from openpyxl import load_workbook

from catalog.models import Category, PartType, CatalogPartTypeBatch, PartTypeBatchStatusChoices


CATEGORY_HEADERS = {
    'Вид',
    'ID категории',
    'ID родителя',
    'Уровень',
    'Название категории',
    'Порядок',
}
PART_TYPE_HEADERS = {
    'Нормализованный тип',
    'ID категории',
    'Синонимы и входящие названия',
    'Правило назначения',
    'Порядок',
}
NODE_TYPES = {'Раздел': 'section', 'Товарная': 'product'}


@dataclass(frozen=True)
class CategoryRow:
    code: str
    parent_code: str | None
    level: int
    name: str
    node_type: str
    sort_order: int


@dataclass(frozen=True)
class PartTypeRow:
    category_code: str
    name: str
    aliases: list[str]
    assignment_rule: str
    sort_order: int


def _sheet_rows(workbook, sheet_name: str, required_headers: set[str]) -> list[dict]:
    if sheet_name not in workbook.sheetnames:
        raise CommandError(f'В файле нет листа «{sheet_name}»')

    sheet = workbook[sheet_name]
    headers = [cell.value for cell in sheet[5]]
    missing_headers = required_headers - set(headers)
    if missing_headers:
        raise CommandError(f'На листе «{sheet_name}» нет колонок: {", ".join(sorted(missing_headers))}')

    rows = []
    for values in sheet.iter_rows(min_row=6, values_only=True):
        row = dict(zip(headers, values, strict=True))
        if any(value is not None for value in values):
            rows.append(row)
    return rows


def _parse_categories(rows: list[dict]) -> list[CategoryRow]:
    result: list[CategoryRow] = []
    seen_codes: set[str] = set()
    seen_siblings: set[tuple[str | None, str]] = set()
    levels: dict[str, int] = {}

    for row in rows:
        code = str(row['ID категории'] or '').strip()
        parent_code = str(row['ID родителя']).strip() if row['ID родителя'] else None
        name = str(row['Название категории'] or '').strip()
        node_type = NODE_TYPES.get(row['Вид'])
        level = int(row['Уровень'] or 0)
        sort_order = int(row['Порядок'] or 0)

        if not code or not name or not node_type or level < 1 or sort_order < 1:
            raise CommandError(f'Некорректная категория: {row}')
        if code in seen_codes:
            raise CommandError(f'Повторяется ID категории: {code}')
        if parent_code and parent_code not in seen_codes:
            raise CommandError(f'Родитель {parent_code} должен находиться раньше категории {code}')
        if parent_code and levels[parent_code] + 1 != level:
            raise CommandError(f'Некорректный уровень категории {code}')
        if not parent_code and level != 1:
            raise CommandError(f'Корневая категория {code} должна иметь уровень 1')

        sibling_key = (parent_code, name.casefold())
        if sibling_key in seen_siblings:
            raise CommandError(f'У одного родителя повторяется категория «{name}»')

        seen_codes.add(code)
        seen_siblings.add(sibling_key)
        levels[code] = level
        result.append(CategoryRow(code, parent_code, level, name, node_type, sort_order))

    return result


def _parse_part_types(rows: list[dict], categories: list[CategoryRow]) -> list[PartTypeRow]:
    product_codes = {row.code for row in categories if row.node_type == 'product'}
    result: list[PartTypeRow] = []
    seen_codes: set[str] = set()

    for row in rows:
        category_code = str(row['ID категории'] or '').strip()
        name = str(row['Нормализованный тип'] or '').strip()
        assignment_rule = str(row['Правило назначения'] or '').strip()
        raw_aliases = str(row['Синонимы и входящие названия'] or '').split(';')
        aliases = [value.strip() for value in raw_aliases if value.strip()]
        sort_order = int(row['Порядок'] or 0)

        if category_code not in product_codes:
            raise CommandError(f'Тип «{name}» ссылается не на товарную категорию: {category_code}')
        if category_code in seen_codes:
            raise CommandError(f'Для категории {category_code} задано несколько типов')
        if not name or not assignment_rule or sort_order < 1:
            raise CommandError(f'Некорректный тип товара: {row}')

        seen_codes.add(category_code)
        result.append(PartTypeRow(category_code, name, aliases, assignment_rule, sort_order))

    missing_codes = product_codes - seen_codes
    if missing_codes:
        raise CommandError(f'Не заданы типы для товарных категорий: {", ".join(sorted(missing_codes))}')
    return result


def read_taxonomy(path: Path) -> tuple[list[CategoryRow], list[PartTypeRow]]:
    """Читает и проверяет дерево категорий и типы из Excel"""

    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except (OSError, ValueError) as error:
        raise CommandError(f'Не удалось открыть Excel: {error}') from error

    try:
        categories = _parse_categories(_sheet_rows(workbook, 'Дерево категорий', CATEGORY_HEADERS))
        part_types = _parse_part_types(_sheet_rows(workbook, 'Типы товаров', PART_TYPE_HEADERS), categories)
    finally:
        workbook.close()
    return categories, part_types


def _matching_category(row: CategoryRow, parent: Category | None) -> Category | None:
    by_code = Category.objects.filter(code=row.code).first()
    if by_code:
        actual_parent_id = by_code.get_parent().pk if by_code.depth > 1 else None
        expected_parent_id = parent.pk if parent else None
        if actual_parent_id != expected_parent_id:
            raise CommandError(f'Категория {row.code} уже находится у другого родителя')
        return by_code

    siblings = Category.get_root_nodes() if parent is None else parent.get_children()
    same_name = siblings.filter(name=row.name).first()
    if same_name and same_name.code not in (None, row.code):
        raise CommandError(f'Категория «{row.name}» уже имеет другой код: {same_name.code}')
    return same_name


@transaction.atomic
def import_taxonomy(
    categories: list[CategoryRow],
    part_types: list[PartTypeRow],
    *,
    activate: bool = False,
) -> dict[str, int]:
    """Импортирует справочник и не меняет связи существующих товаров"""

    if CatalogPartTypeBatch.objects.filter(
        status__in={
            PartTypeBatchStatusChoices.VALIDATING,
            PartTypeBatchStatusChoices.IN_PROGRESS,
            PartTypeBatchStatusChoices.FINALIZING,
            PartTypeBatchStatusChoices.CANCELLING,
        }
    ).exists():
        raise CommandError('Сначала дождитесь завершения или отмените активные OpenAI batches')

    category_by_code: dict[str, Category] = {}
    created_categories = 0
    created_part_types = 0

    for row in categories:
        if row.code == 'SERVICE':
            raise CommandError('Код SERVICE зарезервирован для служебной категории')
        parent = category_by_code.get(row.parent_code) if row.parent_code else None
        category = _matching_category(row, parent)
        if category and category.pk == 1:
            raise CommandError('Служебную категорию нельзя изменять через Excel')
        if category is None:
            values = {
                'name': row.name,
                'slug': slugify(row.name)[:64] or row.code.lower(),
                'code': row.code,
                'node_type': row.node_type,
                'sort_order': row.sort_order,
                'is_active': activate,
            }
            category = Category.add_root(**values) if parent is None else parent.add_child(**values)
            created_categories += 1
        else:
            category.update_if_changed(
                data={
                    'code': row.code,
                    'name': row.name,
                    'node_type': row.node_type,
                    'sort_order': row.sort_order,
                    **({'is_active': True} if activate else {}),
                }
            )
        category_by_code[row.code] = category

    for row in part_types:
        category = category_by_code[row.category_code]
        existing_types = list(PartType.objects.filter(category=category)[:2])
        if len(existing_types) > 1:
            raise CommandError(f'У категории {row.category_code} несколько типов, обновление неоднозначно')
        part_type = existing_types[0] if existing_types else None
        if part_type is None:
            PartType.objects.create(
                category=category,
                name=row.name,
                slug=slugify(row.name)[:64] or row.category_code.lower(),
                aliases=row.aliases,
                assignment_rule=row.assignment_rule,
                is_active=activate,
            )
            created_part_types += 1
        else:
            part_type.update_if_changed(
                data={
                    'aliases': row.aliases,
                    'name': row.name,
                    'assignment_rule': row.assignment_rule,
                    **({'is_active': True} if activate else {}),
                }
            )

    return {
        'created_categories': created_categories,
        'reused_categories': len(categories) - created_categories,
        'created_part_types': created_part_types,
        'reused_part_types': len(part_types) - created_part_types,
    }


class Command(BaseCommand):
    help = 'Проверяет или импортирует дерево категорий и типы товаров из Excel'

    def add_arguments(self, parser):
        parser.add_argument('file', type=Path)
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Записать справочник в БД. Без флага команда только проверяет файл',
        )
        parser.add_argument('--activate', action='store_true', help='Активировать импортированные записи')

    def handle(self, *args, **options):
        path: Path = options['file']
        if not path.is_file():
            raise CommandError(f'Файл не найден: {path}')

        categories, part_types = read_taxonomy(path)
        self.stdout.write(f'Проверено: категорий {len(categories)}, типов {len(part_types)}')
        if not options['apply']:
            self.stdout.write(self.style.WARNING('Dry-run: база данных не изменена'))
            return

        stats = import_taxonomy(categories, part_types, activate=options['activate'])
        self.stdout.write(
            self.style.SUCCESS(
                'Импорт завершён: '
                f'категории +{stats["created_categories"]}/{stats["reused_categories"]} существующих, '
                f'типы +{stats["created_part_types"]}/{stats["reused_part_types"]} существующих. '
                f'Новые записи {"активны" if options["activate"] else "неактивны"}, товары не переносились.'
            )
        )
