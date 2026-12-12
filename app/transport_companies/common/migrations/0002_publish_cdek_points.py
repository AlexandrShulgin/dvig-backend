from django.db import migrations


def publish_points(apps, schema_editor):
    """Переносит существующий справочник CDEK без удаления внешних данных"""
    source = apps.get_model('cdek', 'CDEKPickupPoint')
    target = apps.get_model('transport_common', 'CarrierPickupPoint')
    database = schema_editor.connection.alias
    batch = []
    for point in source.objects.using(database).select_related('cdek_city').iterator(chunk_size=500):
        batch.append(target(
            carrier_code='cdek', external_code=point.code, city_id=point.cdek_city.city_id,
            name=point.name, address=point.address_full or point.address, location=point.location,
            point_type=point.pvz_type, work_time=point.work_time, work_time_list=point.work_time_list,
            work_time_exceptions=point.work_time_exception_list, phones=point.phones,
            is_active=point.is_active, is_handout=point.is_handout, is_reception=point.is_reception,
            weight_min=point.weight_min, weight_max=point.weight_max, last_seen_at=point.last_seen_at,
        ))
        if len(batch) == 500:
            target.objects.using(database).bulk_create(batch, ignore_conflicts=True)
            batch = []
    target.objects.using(database).bulk_create(batch, ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [
        ('transport_common', '0001_initial'),
        ('cdek', '0003_remove_cdekcity_cdek_region_and_more'),
    ]
    operations = [migrations.RunPython(publish_points, migrations.RunPython.noop)]
