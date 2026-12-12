from django.db import migrations
from django.db.models import Max


def backfill_milestones(apps, schema_editor):
    """Переносит старую дату выдачи перевозчику в этап доставки"""

    Order = apps.get_model('order', 'Order')
    FulfillmentUnit = apps.get_model('fulfillment', 'FulfillmentUnit')

    for order in Order.objects.filter(
        status__in=('ready_for_pickup', 'ready_to_ship', 'transferred_to_delivery', 'completed')
    ).iterator():
        issued_at = FulfillmentUnit.objects.filter(order_id=order.pk).aggregate(value=Max('issued_at'))['value']
        milestone_at = issued_at or order.updated_at
        fields = []
        if not order.ready_at:
            order.ready_at = milestone_at
            fields.append('ready_at')
        is_carrier = order.delivery_method in ('transport_company', 'city_courier')
        if is_carrier and order.status in ('transferred_to_delivery', 'completed') and not order.transferred_to_delivery_at:
            order.transferred_to_delivery_at = milestone_at
            fields.append('transferred_to_delivery_at')
        if order.status == 'completed' and not order.completed_at:
            order.completed_at = milestone_at
            fields.append('completed_at')
        if fields:
            order.save(update_fields=fields)

    FulfillmentUnit.objects.filter(status='in_delivery').update(issued_at=None, issued_by=None)


class Migration(migrations.Migration):
    dependencies = [
        ('fulfillment', '0010_alter_fulfillmentunit_transport_company_code'),
        ('order', '0016_order_delivery_milestones'),
    ]

    operations = [
        migrations.RunPython(backfill_milestones, migrations.RunPython.noop),
    ]
