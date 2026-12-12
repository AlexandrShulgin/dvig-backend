from django.db import models, migrations


class Migration(migrations.Migration):
    dependencies = [
        ('catalog', '0025_remove_category_position'),
    ]

    operations = [
        migrations.AddField(
            model_name='brand',
            name='is_oem',
            field=models.BooleanField(default=False, verbose_name='OEM производитель'),
        ),
    ]
