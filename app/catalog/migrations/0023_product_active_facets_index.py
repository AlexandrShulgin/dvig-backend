from django.db import models, migrations
from django.contrib.postgres.operations import AddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ('catalog', '0022_batch_available_stock_refresh'),
    ]

    operations = [
        AddIndexConcurrently(
            model_name='product',
            index=models.Index(
                fields=['category', 'brand', 'part_type'],
                include=['id', 'min_price', 'in_stock'],
                condition=models.Q(is_active=True),
                name='product_active_facets_idx',
            ),
        ),
    ]
