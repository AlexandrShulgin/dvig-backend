# Generated manually for warehouse supplier binding on 2026-06-10

import suppliers.choices
from django.db import migrations, models


def _collect_supplier_warehouse_ids(apps) -> tuple[dict[str, set[int]], set[int]]:
    supplier_codes_by_warehouse_id: dict[int, set[str]] = {}

    def add_supplier_code(warehouse_id: int | None, supplier_code: str) -> None:
        if not warehouse_id:
            return
        supplier_codes_by_warehouse_id.setdefault(warehouse_id, set()).add(supplier_code)

    ATWarehouse = apps.get_model('autotrade', 'ATWarehouse')
    for warehouse_id in (
        ATWarehouse.objects.exclude(warehouse_id__isnull=True)
        .values_list('warehouse_id', flat=True)
        .distinct()
    ):
        add_supplier_code(warehouse_id, 'autotrade')

    JCSeller = apps.get_model('japancar', 'JCSeller')
    for warehouse_id in (
        JCSeller.objects.exclude(warehouse_id__isnull=True)
        .values_list('warehouse_id', flat=True)
        .distinct()
    ):
        add_supplier_code(warehouse_id, 'japancar')

    warehouse_ids_by_supplier_code: dict[str, set[int]] = {}
    ambiguous_warehouse_ids: set[int] = set()
    for warehouse_id, supplier_codes in supplier_codes_by_warehouse_id.items():
        if len(supplier_codes) != 1:
            ambiguous_warehouse_ids.add(warehouse_id)
            continue

        supplier_code = next(iter(supplier_codes))
        warehouse_ids_by_supplier_code.setdefault(supplier_code, set()).add(warehouse_id)

    return warehouse_ids_by_supplier_code, ambiguous_warehouse_ids


def backfill_supplier_code(apps, schema_editor):
    """Заполняет поставщика для однозначно связанных виртуальных складов"""

    Warehouse = apps.get_model('seller', 'Warehouse')
    warehouse_ids_by_supplier_code, ambiguous_warehouse_ids = _collect_supplier_warehouse_ids(apps)

    for supplier_code, warehouse_ids in warehouse_ids_by_supplier_code.items():
        clean_warehouse_ids = set(warehouse_ids) - ambiguous_warehouse_ids
        if not clean_warehouse_ids:
            continue

        Warehouse.objects.filter(id__in=clean_warehouse_ids).update(
            warehouse_type='virtual',
            supplier_code=supplier_code,
        )


def clear_supplier_code(apps, schema_editor):
    Warehouse = apps.get_model('seller', 'Warehouse')
    warehouse_ids_by_supplier_code, _ = _collect_supplier_warehouse_ids(apps)

    warehouse_ids: set[int] = set()
    for ids in warehouse_ids_by_supplier_code.values():
        warehouse_ids.update(ids)

    if warehouse_ids:
        Warehouse.objects.filter(id__in=warehouse_ids).update(supplier_code=None)


class Migration(migrations.Migration):

    dependencies = [
        ('autotrade', '0007_atstock_delivery_fields'),
        ('japancar', '0002_initial'),
        ('seller', '0005_alter_store_location_alter_warehouse_location'),
    ]

    operations = [
        migrations.AddField(
            model_name='warehouse',
            name='supplier_code',
            field=models.CharField(
                blank=True,
                choices=suppliers.choices.get_supplier_choices,
                help_text='Указывается только для виртуальных складов поставщика',
                max_length=32,
                null=True,
                verbose_name='Поставщик',
            ),
        ),
        migrations.RunPython(backfill_supplier_code, clear_supplier_code),
    ]
