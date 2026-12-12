from django.db import models, migrations
from django.contrib.postgres.operations import AddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('catalog', '0023_product_active_facets_index'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='productattributevalue',
            index=models.Index(
                fields=['attribute', 'value_choice'],
                include=['product'],
                condition=models.Q(value_choice__isnull=False),
                name='attr_value_facets_idx',
            ),
        ),
    ]
