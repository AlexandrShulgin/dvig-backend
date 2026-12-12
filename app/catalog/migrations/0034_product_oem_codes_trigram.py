from django.db import migrations
from django.db.models.functions import Upper
from django.contrib.postgres.indexes import OpClass, GinIndex
from django.contrib.postgres.operations import AddIndexConcurrently

from catalog.oem import OemCodesText


class Migration(migrations.Migration):
    atomic = False
    dependencies = [
        ('catalog', '0033_product_oem_codes_index'),
    ]
    operations = [
        migrations.RunSQL(
            sql="""
                CREATE OR REPLACE FUNCTION catalog_oem_codes_text(codes text[]) RETURNS text
                LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
                AS $$ SELECT array_to_string(codes, ' ') $$;
            """,
            reverse_sql='DROP FUNCTION catalog_oem_codes_text(text[]);',
        ),
        AddIndexConcurrently(
            model_name='product',
            index=GinIndex(
                OpClass(Upper(OemCodesText('oem_codes')), name='gin_trgm_ops'),
                name='product_oem_codes_trgm_idx',
            ),
        ),
    ]
