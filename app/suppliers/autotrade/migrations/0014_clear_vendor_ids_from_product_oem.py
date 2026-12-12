from django.db import migrations
from django.db.models import F


def clear_vendor_ids_from_product_oem(apps, schema_editor):
    ATPart = apps.get_model('autotrade', 'ATPart')
    Product = apps.get_model('catalog', 'Product')
    db_alias = schema_editor.connection.alias

    product_ids = (
        ATPart.objects.using(db_alias)
        .filter(product_id__isnull=False, product__oem=F('vendor_id'))
        .values('product_id')
    )
    Product.objects.using(db_alias).filter(id__in=product_ids).update(oem='')


class Migration(migrations.Migration):
    dependencies = [
        ('autotrade', '0013_alter_atunit_options'),
        ('catalog', '0017_product_product_active_oem_upper_idx'),
    ]

    operations = [
        migrations.RunPython(clear_vendor_ids_from_product_oem, migrations.RunPython.noop),
    ]
