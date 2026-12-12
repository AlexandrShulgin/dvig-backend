from pathlib import Path

from django.db import connection, transaction
from django.db.models import Q
from django.core.management.base import BaseCommand, CommandError

from catalog.models import (
    Product,
    Category,
    PartType,
    CategoryAttribute,
    CatalogPartTypeBatch,
    CatalogPartTypePrediction,
    PartTypeBatchStatusChoices,
)

from .catalog_import_taxonomy import read_taxonomy, import_taxonomy


SERVICE_CATEGORY_ID = 1
SERVICE_PART_TYPE_ID = 1


def _remap_reverse_foreign_keys(model, target, skipped_models: set[type]) -> int:
    total = 0
    for related in model._meta.related_objects:
        if related.related_model in skipped_models or related.many_to_many:
            continue
        field_name = related.field.name
        total += related.related_model.objects.all().update(**{field_name: target})
    return total


@transaction.atomic
def replace_taxonomy(categories, part_types) -> dict[str, int]:
    """Атомарно заменяет справочник, сохраняя товары и внешние связи"""

    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL statement_timeout = '15min'")

    try:
        service_category = Category.objects.select_for_update().get(pk=SERVICE_CATEGORY_ID)
        service_part_type = PartType.objects.select_for_update().get(pk=SERVICE_PART_TYPE_ID)
    except (Category.DoesNotExist, PartType.DoesNotExist) as error:
        raise CommandError('Не найдена служебная категория или тип с ID=1') from error
    if service_category.depth != 1:
        raise CommandError('Служебная категория с ID=1 должна быть корневой')
    terminal_batch_statuses = {
        PartTypeBatchStatusChoices.COMPLETED,
        PartTypeBatchStatusChoices.FAILED,
        PartTypeBatchStatusChoices.EXPIRED,
        PartTypeBatchStatusChoices.CANCELLED,
    }
    if CatalogPartTypeBatch.objects.exclude(status__in=terminal_batch_statuses).exists():
        raise CommandError('Сначала дождитесь завершения или отмените активные OpenAI batches')
    if (
        CatalogPartTypeBatch.objects.exists()
        or CatalogPartTypePrediction.objects.exists()
        or Product.objects.exclude(
            Q(category_id=SERVICE_CATEGORY_ID) & Q(part_type_id=SERVICE_PART_TYPE_ID) & Q(classification_locked=False)
        ).exists()
    ):
        raise CommandError(
            'Справочник уже используется товарами или AI-классификацией. '
            'Для обновления используйте catalog_import_taxonomy --apply --activate'
        )

    predictions_deleted, _ = CatalogPartTypePrediction.objects.all().delete()
    batches_deleted, _ = CatalogPartTypeBatch.objects.all().delete()
    attributes_deleted, _ = CategoryAttribute.objects.all().delete()
    products_moved = Product.objects.update(
        category=service_category,
        part_type=service_part_type,
        classification_locked=False,
    )
    part_type_links_moved = _remap_reverse_foreign_keys(
        PartType,
        service_part_type,
        {Product, CatalogPartTypePrediction},
    )
    category_links_moved = _remap_reverse_foreign_keys(
        Category,
        service_category,
        {Product, PartType, CategoryAttribute, Category},
    )

    old_part_types_deleted, _ = PartType.objects.exclude(pk=SERVICE_PART_TYPE_ID).delete()
    old_categories_deleted, _ = Category.objects.exclude(pk=SERVICE_CATEGORY_ID).delete()
    Category.objects.filter(pk=SERVICE_CATEGORY_ID).update(
        name='Служебное',
        slug='service',
        code='SERVICE',
        node_type='product',
        sort_order=0,
        is_active=True,
        numchild=0,
        description=None,
    )
    PartType.objects.filter(pk=SERVICE_PART_TYPE_ID).update(
        category_id=SERVICE_CATEGORY_ID,
        name='Служебное',
        slug='service',
        aliases=[],
        assignment_rule='',
        is_active=True,
        description=None,
    )

    imported = import_taxonomy(categories, part_types, activate=True)
    return {
        **imported,
        'products_moved': products_moved,
        'part_type_links_moved': part_type_links_moved,
        'category_links_moved': category_links_moved,
        'predictions_deleted': predictions_deleted,
        'batches_deleted': batches_deleted,
        'attributes_deleted': attributes_deleted,
        'old_part_types_deleted': old_part_types_deleted,
        'old_categories_deleted': old_categories_deleted,
    }


class Command(BaseCommand):
    help = 'Заменяет каталог справочником из Excel, сохраняя товары на служебной категории'

    def add_arguments(self, parser):
        parser.add_argument('file', type=Path)
        parser.add_argument(
            '--apply',
            action='store_true',
            help='Выполнить замену. Без флага команда показывает план',
        )

    def handle(self, *args, **options):
        path: Path = options['file']
        if not path.is_file():
            raise CommandError(f'Файл не найден: {path}')

        categories, part_types = read_taxonomy(path)
        if any(row.code == 'SERVICE' for row in categories):
            raise CommandError('Код SERVICE зарезервирован для служебной категории')

        self.stdout.write(
            f'Excel: категорий {len(categories)}, типов {len(part_types)}. '
            f'В БД: товаров {Product.objects.count()}, категорий {Category.objects.count()}, '
            f'типов {PartType.objects.count()}.'
        )
        if not options['apply']:
            self.stdout.write(self.style.WARNING('Dry-run: база данных не изменена'))
            return

        stats = replace_taxonomy(categories, part_types)
        self.stdout.write(
            self.style.SUCCESS(
                f'Готово: товаров переведено {stats["products_moved"]}, '
                f'категорий импортировано {stats["created_categories"]}, '
                f'типов импортировано {stats["created_part_types"]}. '
                'Справочник активен.'
            )
        )
