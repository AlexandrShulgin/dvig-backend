from django.db import migrations


def rebuild(apps, schema_editor):
    Category = apps.get_model('catalog', 'Category')
    PartType = apps.get_model('catalog', 'PartType')
    Product = apps.get_model('catalog', 'Product')
    CategoryAttribute = apps.get_model('catalog', 'CategoryAttribute')

    from django.db import connection

    # --- 1. Создаём «Разное» категорию ---
    with connection.cursor() as cursor:
        cursor.execute(
            'INSERT INTO catalog_category (id, path, depth, numchild, name, slug, is_active, created_at, updated_at) '
            "VALUES (1, '0001', 1, 0, 'Разное', 'other', TRUE, now(), now()) "
            'ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name, slug = EXCLUDED.slug'
        )

    misc_category = Category.objects.get(pk=1)

    # --- 2. Создаём «Разное» тип запчастей ---
    misc_part_type, _ = PartType.objects.update_or_create(
        id=1, defaults={'name': 'Разное', 'slug': 'other', 'category': misc_category}
    )

    # --- 3. Переносим всё в «Разное» ---
    # Товары
    Product.objects.all().update(category=misc_category, part_type=misc_part_type)
    # Атрибуты категорий: удаляем дубликаты, оставляя по одному на attribute
    from django.db.models import Min

    duplicate_ids = (
        CategoryAttribute.objects
        .values('attribute_id')
        .annotate(min_id=Min('id'))
        .values_list('min_id', flat=True)
    )
    CategoryAttribute.objects.exclude(id__in=duplicate_ids).delete()
    CategoryAttribute.objects.all().update(category=misc_category)
    # Supplier-модели
    _remap_supplier_part_types_historical(PartType, misc_part_type, apps)

    # --- 4. Удаляем всё кроме «Разное» ---
    PartType.objects.exclude(pk=1).delete()
    Category.objects.exclude(pk=1).delete()

    # --- 5. Сбрасываем счётчики ---
    with connection.cursor() as cursor:
        cursor.execute("SELECT setval('catalog_category_id_seq', 2, False)")
        cursor.execute("SELECT setval('catalog_parttype_id_seq', 2, False)")


def _remap_supplier_part_types_historical(PartType, misc_part_type, apps):
    """Переносит supplier-модели на misc_part_type. Версия для миграций (apps.get_model)"""

    for related in PartType._meta.related_objects:
        if related.related_model in (apps.get_model('catalog', 'Product'), apps.get_model('catalog', 'CategoryAttribute')):
            continue
        if related.many_to_many:
            continue
        field_name = related.field.name
        related.related_model.objects.filter(
            **{f'{field_name}__isnull': False}
        ).update(**{field_name: misc_part_type})


class Migration(migrations.Migration):
    dependencies = [
        ('catalog', '0005_remove_productvehiclefitment_catalog_pro_product_ca70ed_idx_and_more'),
    ]

    operations = [
        migrations.RunPython(rebuild, migrations.RunPython.noop),
    ]
