from uuid import UUID

from django.db import migrations, models


def backfill_fias_id(apps, schema_editor):
    """Переносит ФИАС из сохранённых данных DaData в отдельное поле"""

    City = apps.get_model('geo', 'City')
    database = schema_editor.connection.alias

    for city in City.objects.using(database).only('id', 'extra_data').iterator(chunk_size=1000):
        data = city.extra_data or {}
        value = data.get('settlement_fias_id') or data.get('city_fias_id')
        try:
            fias_id = UUID(value) if value else None
        except (TypeError, ValueError, AttributeError):
            continue

        if not City.objects.using(database).filter(fias_id=fias_id).exists():
            City.objects.using(database).filter(pk=city.pk).update(fias_id=fias_id)


class Migration(migrations.Migration):
    dependencies = [
        ('geo', '0004_city_name_gent'),
    ]

    operations = [
        migrations.AddField(
            model_name='city',
            name='fias_id',
            field=models.UUIDField(blank=True, null=True, unique=True, verbose_name='ФИАС'),
        ),
        migrations.RunPython(backfill_fias_id, migrations.RunPython.noop),
        migrations.AlterUniqueTogether(
            name='city',
            unique_together=set(),
        ),
        migrations.AlterField(
            model_name='city',
            name='slug',
            field=models.SlugField(blank=True, max_length=32, null=True, verbose_name='Slug'),
        ),
    ]
