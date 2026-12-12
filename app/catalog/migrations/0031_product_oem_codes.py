from django.db import models, migrations
from django.contrib.postgres.fields import ArrayField


class Migration(migrations.Migration):
    dependencies = [
        ('catalog', '0030_productanalogue_pair'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='oem_codes',
            field=ArrayField(
                base_field=models.TextField(),
                blank=True,
                db_default=[],
                default=list,
                editable=False,
                verbose_name='Коды OEM',
            ),
        ),
    ]
