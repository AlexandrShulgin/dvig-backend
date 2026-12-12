from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('order', '0015_alter_order_status_ordercargoplace'),
    ]

    operations = [
        migrations.AddField(
            model_name='order',
            name='completed_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Завершен'),
        ),
        migrations.AddField(
            model_name='order',
            name='ready_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Готов к выдаче или отправке'),
        ),
        migrations.AddField(
            model_name='order',
            name='transferred_to_delivery_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Передан в доставку'),
        ),
    ]
