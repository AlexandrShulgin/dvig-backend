from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('order', '0005_alter_order_delivery_address'),
    ]

    operations = [
        migrations.AddField(
            model_name='orderitem',
            name='reserved_quantity',
            field=models.PositiveIntegerField(
                default=0,
                editable=False,
                help_text='Сколько единиц позиции сейчас удерживается в резерве остатка',
                verbose_name='Зарезервировано',
            ),
        ),
    ]
