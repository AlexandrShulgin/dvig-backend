import common.fields
import django.db.models.deletion
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('autotrade', '0014_clear_vendor_ids_from_product_oem'),
        ('catalog', '0019_category_code_category_node_type_category_sort_order_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='atparttype',
            name='part_type',
            field=common.fields.SmartForeignKey(
                blank=True,
                default=1,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to='catalog.parttype',
                verbose_name='Тип запчасти каталога',
            ),
        ),
    ]
