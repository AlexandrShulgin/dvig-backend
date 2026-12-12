from decimal import ROUND_HALF_EVEN
from itertools import batched

from django.db import migrations, models


def round_existing_prices(apps, schema_editor):
    price_model = apps.get_model('shatem', 'SMPrice')
    prices = price_model.objects.using(schema_editor.connection.alias).only(
        'pk', 'price_value', 'quantity_available'
    ).iterator(chunk_size=1000)
    for batch in batched(prices, 1000, strict=False):
        for price in batch:
            quantity = price.quantity_available
            if quantity != int(quantity) or not 0 <= quantity <= 32767:
                raise ValueError(f'SMPrice #{price.pk}: количество {quantity} не помещается в positive smallint')
            price.price_value = int(price.price_value.to_integral_value(rounding=ROUND_HALF_EVEN))
        price_model.objects.using(schema_editor.connection.alias).bulk_update(batch, ['price_value'])


class Migration(migrations.Migration):
    dependencies = [('shatem', '0001_initial')]

    operations = [
        migrations.RunPython(round_existing_prices, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='smprice', name='price_value',
            field=models.PositiveIntegerField(verbose_name='Оптовая цена'),
        ),
        migrations.AlterField(
            model_name='smprice', name='quantity_available',
            field=models.PositiveSmallIntegerField(default=0, verbose_name='Доступное количество'),
        ),
    ]
