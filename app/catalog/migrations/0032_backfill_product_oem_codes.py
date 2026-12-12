import re

from django.db import migrations
from django.db.models import Case, When, Value


def backfill_oem_codes(apps, schema_editor):
    Product = apps.get_model('catalog', 'Product')
    products = Product.objects.using(schema_editor.connection.alias).filter(oem_codes=[]).exclude(oem='')
    field = Product._meta.get_field('oem_codes')
    last_id = 0
    while rows := list(products.filter(pk__gt=last_id).order_by('pk').values_list('pk', 'oem')[:2000]):
        updates = []
        for pk, value in rows:
            codes = list(
                dict.fromkeys(code for part in re.split(r'[,;\r\n]+', value) if (code := part.strip().upper()))
            )
            if codes:
                updates.append(When(pk=pk, oem=value, then=Value(codes, output_field=field)))
        if updates:
            products.filter(pk__in=[pk for pk, _ in rows]).update(
                oem_codes=Case(*updates, default='oem_codes', output_field=field)
            )
        last_id = rows[-1][0]


class Migration(migrations.Migration):
    atomic = False
    dependencies = [
        ('autotrade', '0014_clear_vendor_ids_from_product_oem'),
        ('catalog', '0031_product_oem_codes'),
    ]
    operations = [migrations.RunPython(backfill_oem_codes, migrations.RunPython.noop)]
