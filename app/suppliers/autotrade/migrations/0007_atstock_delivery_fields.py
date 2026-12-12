# Generated manually for AutoTrade stock delivery fields on 2026-06-07

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('autotrade', '0006_alter_atpart_name'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='atpart',
            name='price',
        ),
        migrations.AlterField(
            model_name='atstock',
            name='quantity_packed',
            field=models.PositiveIntegerField(verbose_name='Запакованных'),
        ),
        migrations.AlterField(
            model_name='atstock',
            name='quantity_unpacked',
            field=models.PositiveIntegerField(verbose_name='Распакованных'),
        ),
        migrations.AddField(
            model_name='atstock',
            name='delivery_period',
            field=models.PositiveSmallIntegerField(
                blank=True,
                null=True,
                verbose_name='Срок перемещения, дней',
            ),
        ),
        migrations.AddField(
            model_name='atstock',
            name='in_way',
            field=models.BooleanField(default=False, verbose_name='Есть поступления в пути?'),
        ),
    ]
