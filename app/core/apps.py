import sys

from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = 'core'
    verbose_name = 'Ядро'

    def ready(self):
        if 'makemigrations' not in sys.argv:
            from project.storages import mailbox_attachment_storage

            from django_mailbox.models import MessageAttachment

            MessageAttachment._meta.get_field('document').storage = mailbox_attachment_storage

        from . import (
            checks,
            signals,
        )
