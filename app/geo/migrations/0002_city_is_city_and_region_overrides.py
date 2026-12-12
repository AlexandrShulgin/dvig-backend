from django.db import migrations, models


MOSCOW_CITY_FIAS_ID = '0c5b2444-70a0-4932-980c-b4dc0d3f02b5'
SAINT_PETERSBURG_CITY_FIAS_ID = 'c2deb16a-0330-4f05-821f-1d09c93331e6'

FORWARD_REGION_OVERRIDES = {
    MOSCOW_CITY_FIAS_ID: {
        'city_name': 'Москва',
        'target_region_iso': 'RU-MOS',
        'region': 'Московская',
        'region_type': 'обл',
        'region_type_full': 'область',
        'region_with_type': 'Московская область',
        'region_iso_code': 'RU-MOS',
        'is_capital': True,
    },
    SAINT_PETERSBURG_CITY_FIAS_ID: {
        'city_name': 'Санкт-Петербург',
        'target_region_iso': 'RU-LEN',
        'region': 'Ленинградская',
        'region_type': 'обл',
        'region_type_full': 'область',
        'region_with_type': 'Ленинградская область',
        'region_iso_code': 'RU-LEN',
        'is_capital': True,
    },
}

REVERSE_REGION_OVERRIDES = {
    MOSCOW_CITY_FIAS_ID: {
        'city_name': 'Москва',
        'target_region_iso': 'RU-MOW',
        'region': 'Москва',
        'region_type': 'г',
        'region_type_full': 'город',
        'region_with_type': 'г Москва',
        'region_iso_code': 'RU-MOW',
        'is_capital': True,
    },
    SAINT_PETERSBURG_CITY_FIAS_ID: {
        'city_name': 'Санкт-Петербург',
        'target_region_iso': 'RU-SPE',
        'region': 'Санкт-Петербург',
        'region_type': 'г',
        'region_type_full': 'город',
        'region_with_type': 'г Санкт-Петербург',
        'region_iso_code': 'RU-SPE',
        'is_capital': True,
    },
}


def _set_city_flags(City, *, forward: bool) -> None:
    for city in City.objects.all().only('id', 'is_city', 'extra_data').iterator():
        data = city.extra_data or {}
        if forward:
            if data.get('settlement_fias_id'):
                is_city = False
            elif data.get('city_fias_id'):
                is_city = True
            else:
                is_city = not city.is_city
        else:
            is_city = not city.is_city

        if city.is_city != is_city:
            city.is_city = is_city
            city.save(update_fields=['is_city'])


def _move_special_cities(City, Region, overrides: dict[str, dict[str, str]]) -> None:
    for city_fias_id, override in overrides.items():
        target_region = Region.objects.filter(iso_code=override['target_region_iso']).first()
        if target_region is None:
            continue

        city = City.objects.filter(extra_data__city_fias_id=city_fias_id).first()
        if city is None:
            city = City.objects.filter(name=override['city_name']).first()
        if city is None:
            continue

        duplicate_exists = City.objects.filter(region=target_region, name=city.name).exclude(pk=city.pk).exists()
        if duplicate_exists:
            raise RuntimeError(f'Cannot move {city.name} to {target_region.iso_code}: duplicate city exists')

        data = dict(city.extra_data or {})
        data.setdefault('source_region', data.get('region'))
        data.setdefault('source_region_type', data.get('region_type'))
        data.setdefault('source_region_type_full', data.get('region_type_full'))
        data.setdefault('source_region_with_type', data.get('region_with_type'))
        data.setdefault('source_region_iso_code', data.get('region_iso_code'))
        data.update(
            {
                'region': override['region'],
                'region_type': override['region_type'],
                'region_type_full': override['region_type_full'],
                'region_with_type': override['region_with_type'],
                'region_iso_code': override['region_iso_code'],
            }
        )

        city.region = target_region
        city.extra_data = data
        update_fields = ['region', 'extra_data']
        if 'is_capital' in override and city.is_capital != override['is_capital']:
            city.is_capital = override['is_capital']
            update_fields.append('is_capital')
        city.save(update_fields=update_fields)


def forwards(apps, schema_editor):
    City = apps.get_model('geo', 'City')
    Region = apps.get_model('geo', 'Region')

    _set_city_flags(City, forward=True)
    _move_special_cities(City, Region, FORWARD_REGION_OVERRIDES)


def backwards(apps, schema_editor):
    City = apps.get_model('geo', 'City')
    Region = apps.get_model('geo', 'Region')

    _move_special_cities(City, Region, REVERSE_REGION_OVERRIDES)
    _set_city_flags(City, forward=False)


class Migration(migrations.Migration):

    dependencies = [
        ('geo', '0001_initial'),
    ]

    operations = [
        migrations.RenameField(
            model_name='city',
            old_name='is_settlement',
            new_name='is_city',
        ),
        migrations.AlterField(
            model_name='city',
            name='is_city',
            field=models.BooleanField(db_index=True, default=True, verbose_name='Город?'),
        ),
        migrations.RunPython(forwards, backwards),
    ]
