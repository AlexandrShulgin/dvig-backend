import common.fields
import django.db.models.deletion
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ('forum_auto', '0002_faproduct_images_checked_at_fapicture'),
        ('catalog', '0019_category_code_category_node_type_category_sort_order_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='faproduct',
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
