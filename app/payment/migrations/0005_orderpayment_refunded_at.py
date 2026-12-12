from django.db import migrations, models


def fill_refunded_at(apps, schema_editor):
    OrderPayment = apps.get_model('payment', 'OrderPayment')
    OrderPayment.objects.filter(refunded_amount__gt=0, refunded_at__isnull=True).update(refunded_at=models.F('updated_at'))


class Migration(migrations.Migration):
    dependencies = [('payment', '0004_random_orderpayment_id')]

    operations = [
        migrations.AddField(
            model_name='orderpayment',
            name='refunded_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Последний возврат'),
        ),
        migrations.RunPython(fill_refunded_at, migrations.RunPython.noop),
    ]
