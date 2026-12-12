from django.db import transaction
from django.dispatch import receiver
from django.db.models.signals import pre_save, post_save

from order.models import Order


@receiver(pre_save, sender=Order)
def mark_tracking_number_changed(sender, instance: Order, raw=False, using=None, update_fields=None, **kwargs):
    if raw or not instance.pk:
        return
    if update_fields is not None and 'tracking_number' not in update_fields:
        return

    old_tracking = (
        sender.objects.using(using).filter(pk=instance.pk).values_list('tracking_number', flat=True).first() or ''
    ).strip()
    new_tracking = (instance.tracking_number or '').strip()
    instance._tracking_number_changed_for_push = bool(new_tracking and old_tracking != new_tracking)


@receiver(post_save, sender=Order)
def notify_tracking_number_changed(sender, instance: Order, raw=False, **kwargs):
    if raw or not getattr(instance, '_tracking_number_changed_for_push', False):
        return

    order_id = instance.pk

    from order.notifications import notify_pvz_managers_tracking_number_changed

    transaction.on_commit(lambda: notify_pvz_managers_tracking_number_changed(order_id))
