from datetime import timedelta

from django.db import migrations
from django.utils import timezone


def guard_unknown_payments(apps, schema_editor):
    """Запрещает повтор старых запросов с неизвестным результатом и прежним ключом провайдера"""
    payment = apps.get_model('payment', 'OrderPayment')
    payment.objects.using(schema_editor.connection.alias).filter(
        provider='yookassa',
        provider_payment_id='',
        status__in=('created', 'pending'),
        creation_started_at__isnull=True,
    ).update(creation_started_at=timezone.now() - timedelta(hours=24))


class Migration(migrations.Migration):
    dependencies = [('payment', '0007_paymentrefund_uq_external_refund_id')]
    operations = [migrations.RunPython(guard_unknown_payments, migrations.RunPython.noop)]
