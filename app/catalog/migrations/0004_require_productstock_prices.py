# Generated manually for required stock prices on 2026-06-03

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('catalog', '0003_remove_product_uq_catalog_product_9ffc58_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='productstock',
            name='price',
            field=models.PositiveIntegerField(verbose_name='Цена'),
        ),
        migrations.AlterField(
            model_name='productstock',
            name='wholesale_price',
            field=models.PositiveIntegerField(verbose_name='Оптовая цена'),
        ),
    ]
