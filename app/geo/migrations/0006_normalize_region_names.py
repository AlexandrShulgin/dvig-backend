from django.db import migrations
from django.db.models import Q


def normalize_region_name(name: str) -> str:
    """Разворачивает старые сокращения в названии региона"""

    normalized_name = name.strip()
    lower_name = normalized_name.lower()

    if lower_name.startswith('респ '):
        return f'Республика {normalized_name[5:].strip()}'
    if lower_name.endswith(' обл') and 'область' not in lower_name:
        return f'{normalized_name[:-4].rstrip()} область'

    return normalized_name


def forwards(apps, schema_editor):
    Region = apps.get_model('geo', 'Region')
    regions = Region.objects.filter(Q(name__istartswith='Респ ') | Q(name__iendswith=' обл')).only('id', 'name')

    for region in regions.iterator():
        name = normalize_region_name(region.name)
        if name == region.name:
            continue

        region.name = name
        region.save(update_fields=['name'])


class Migration(migrations.Migration):
    dependencies = [
        ('geo', '0005_city_fias_id_and_non_unique_name'),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]
