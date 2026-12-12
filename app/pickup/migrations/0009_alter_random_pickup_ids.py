import common.models

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('pickup', '0008_random_pickup_ids'),
    ]

    operations = [
        migrations.AlterField(
            model_name='pickuppoint',
            name='id',
            field=models.PositiveBigIntegerField(
                default=common.models.generate_random_id,
                editable=False,
                primary_key=True,
                serialize=False,
                verbose_name='ID',
            ),
        ),
        migrations.AlterField(
            model_name='pickupissuesession',
            name='id',
            field=models.PositiveBigIntegerField(
                default=common.models.generate_random_id,
                editable=False,
                primary_key=True,
                serialize=False,
                verbose_name='ID',
            ),
        ),
        migrations.RemoveField(
            model_name='pickupissuesession',
            name='public_token',
        ),
    ]
