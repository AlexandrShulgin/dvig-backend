from django.db import migrations
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.operations import AddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False
    dependencies = [
        ('catalog', '0032_backfill_product_oem_codes'),
    ]
    operations = [
        AddIndexConcurrently(
            model_name='product',
            index=GinIndex(fields=['oem_codes'], name='product_oem_codes_gin_idx'),
        ),
    ]
