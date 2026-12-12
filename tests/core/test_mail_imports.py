from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError

from etl.models import ETL, ETLStatus
from core.models import MailImportRun, MailImportRoute, MailImportStatusChoices
from project.storages import mailbox_attachment_storage
from suppliers.rossko.models import RSWarehouse
from suppliers.shatem.models import SMWarehouse
from core.services.mail_imports import process_incoming_message
from suppliers.autotrade.models import ATWarehouse
from suppliers.forum_auto.models import FAWarehouse

from django_mailbox.models import Mailbox, Message, MessageAttachment


class MailImportTestCase(TestCase):
    @patch.object(MessageAttachment, 'get_filename', return_value='export_Tumen_RUB_RS73450.zip')
    @patch('core.services.mail_imports._prepare_private_file', return_value=('etl/mail/price.zip', 'e' * 64))
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_shatem_route_queues_zip(self, enqueue, prepare_file, get_filename):
        warehouse = SMWarehouse.objects.create(name='Тюмень', code='RS73450')
        self.route.processor = 'shatem_csv_zip'
        self.route.config = {'warehouse_id': warehouse.pk}
        self.route.allowed_senders = ['prices_export@shate-m.com']
        self.route.attachment_pattern = r'(?i)^export_Tumen_RUB_.*\.zip$'
        self.route.full_clean()
        self.route.save()
        enqueue.return_value = self.make_etl('ShateMPriceETL')
        message = self.make_message(
            message_id='<shatem-zip>', sender='"prices_export@shate-m.com" <prices_export@shate-m.com>'
        )

        [run] = process_incoming_message(message.pk)

        self.assertEqual(run.status, MailImportStatusChoices.QUEUED)
        prepare_file.assert_called_once_with(self.route, message.attachments.get())
        enqueue.assert_called_once_with(
            slug='ShateMPriceETL',
            parameters={'file_storage_name': 'etl/mail/price.zip', 'warehouse_id': warehouse.pk},
            wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
        )

    def test_shatem_route_rejects_invalid_config(self):
        warehouse = SMWarehouse.objects.create(name='Тюмень', code='RS73450', is_active=False)
        self.route.processor = 'shatem_csv_zip'
        for config in [
            [],
            {},
            {'warehouse_id': True},
            {'warehouse_id': '1'},
            {'warehouse_id': warehouse.pk},
            {'warehouse_id': -1},
        ]:
            with self.subTest(config=config), self.assertRaises(ValidationError):
                self.route.config = config
                self.route.full_clean()

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports._prepare_private_file', return_value=('etl/mail/retry.xlsx', 'a' * 64))
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_resend_after_failed_or_cancelled_etl_is_queued(self, enqueue, prepare_file, get_filename):
        for status in [ETLStatus.ERROR, ETLStatus.CANCELLED, ETLStatus.PARTIAL]:
            with self.subTest(status=status):
                previous = self.make_etl()
                previous.status = status
                previous.save()
                MailImportRun.objects.create(
                    route=self.route,
                    message=self.make_message(message_id=f'<failed-{status}>'),
                    etl=previous,
                    status=MailImportStatusChoices.QUEUED,
                    checksum='a' * 64,
                )
                enqueue.return_value = self.make_etl()
                message = self.make_message(message_id=f'<resend-{status}>')
                [run] = process_incoming_message(message.pk)
                self.assertEqual(run.status, MailImportStatusChoices.QUEUED)
                enqueue.assert_called_once()
                enqueue.return_value.status = ETLStatus.SUCCESS
                enqueue.return_value.save()
                enqueue.reset_mock()

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports._prepare_private_file', return_value=('etl/mail/retry.xlsx', 'a' * 64))
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_failed_same_message_can_retry_but_successful_message_is_idempotent(
        self, enqueue, prepare_file, get_filename
    ):
        message = self.make_message(message_id='<same-retry>')
        for status in [ETLStatus.ERROR, ETLStatus.CANCELLED, ETLStatus.SUCCESS]:
            enqueue.return_value = self.make_etl()
            [run] = process_incoming_message(message.pk)
            self.assertEqual(run.status, MailImportStatusChoices.QUEUED)
            enqueue.assert_called_once()
            run.etl.status = status
            run.etl.save()
            enqueue.reset_mock()
        [repeated] = process_incoming_message(message.pk)
        self.assertEqual(repeated.pk, run.pk)
        enqueue.assert_not_called()

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports._prepare_private_file')
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_history_does_not_block_a_b_a_snapshots(self, enqueue, prepare_file, get_filename):
        for number, checksum in enumerate(['a' * 64, 'b' * 64, 'a' * 64]):
            prepare_file.return_value = (f'etl/mail/{number}.xlsx', checksum)
            enqueue.return_value = self.make_etl()
            [run] = process_incoming_message(self.make_message(message_id=f'<snapshot-{number}>').pk)
            self.assertEqual(run.status, MailImportStatusChoices.QUEUED)
            enqueue.assert_called_once()
            run.etl.status = ETLStatus.SUCCESS
            run.etl.save()
            enqueue.reset_mock()

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports._prepare_private_file', return_value=('etl/mail/duplicate.xlsx', 'a' * 64))
    @patch('core.services.mail_imports.enqueue_registered_etl')
    @patch('core.services.mail_imports.storages')
    def test_equivalent_active_import_is_not_queued_twice(self, storages, enqueue, prepare_file, get_filename):
        for status in [ETLStatus.NEW, ETLStatus.WAITING, ETLStatus.IN_PROGRESS]:
            with self.subTest(status=status):
                previous = self.make_etl()
                previous.status = status
                previous.save()
                MailImportRun.objects.create(
                    route=self.route,
                    message=self.make_message(message_id=f'<active-{status}>'),
                    etl=previous,
                    status=MailImportStatusChoices.QUEUED,
                    checksum='a' * 64,
                )
                [run] = process_incoming_message(self.make_message(message_id=f'<duplicate-{status}>').pk)
                self.assertEqual(run.status, MailImportStatusChoices.SUPERSEDED)
                enqueue.assert_not_called()
                storages['private'].delete.assert_called_with('etl/mail/duplicate.xlsx')
                previous.status = ETLStatus.SUCCESS
                previous.save()

    def setUp(self):
        self.mailbox = Mailbox.objects.create(name='Rossko EKB')
        self.warehouse = RSWarehouse.objects.create(name='Основной — Екатеринбург', code='ОТ0000114')
        self.route = MailImportRoute.objects.create(
            name='Rossko — Екатеринбург',
            mailbox=self.mailbox,
            processor='rossko_excel',
            allowed_senders=['prices@rossko.ru'],
            config={'warehouse_id': self.warehouse.pk, 'load_api_details': False},
        )

    def make_message(self, *, message_id: str, sender: str = 'Rossko <prices@rossko.ru>') -> Message:
        message = Message.objects.create(
            mailbox=self.mailbox,
            subject='Актуальный прайс Rossko',
            message_id=message_id,
            from_header=sender,
            to_header='rossko_ekb@dvig.ru',
            body='',
        )
        MessageAttachment.objects.create(message=message, document=f'mailbox/{message_id}.xlsx')
        return message

    def test_message_admin_change_page_renders(self):
        user = get_user_model().objects.create_superuser(
            username='admin',
            email='admin@example.com',
            phone='+79990002100',
            first_name='Admin',
            last_name='User',
            password='password',
        )
        self.client.force_login(user)
        message = self.make_message(message_id='<admin-view>')

        response = self.client.get(
            reverse('admin:django_mailbox_message_change', args=(message.pk,)),
            secure=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'prices@rossko.ru')
        self.assertContains(response, 'rossko_ekb@dvig.ru')

    @staticmethod
    def make_etl(name: str = 'RosskoExcelETL') -> ETL:
        return ETL.objects.create(
            name=name,
            description='Загрузка прайса поставщика из Excel',
            steps_count=5,
        )

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports._prepare_private_file', return_value=('etl/mail/price.xlsx', 'a' * 64))
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_message_queues_rossko_etl(self, enqueue, prepare_file, get_filename):
        etl = self.make_etl()
        enqueue.return_value = etl
        message = self.make_message(message_id='<price-1>')

        [run] = process_incoming_message(message.pk)

        self.assertEqual(run.status, MailImportStatusChoices.QUEUED)
        self.assertEqual(run.etl, etl)
        self.assertEqual(run.private_storage_name, 'etl/mail/price.xlsx')
        enqueue.assert_called_once_with(
            slug='RosskoExcelETL',
            parameters={
                'file_storage_name': 'etl/mail/price.xlsx',
                'load_api_details': False,
                'warehouse_id': self.warehouse.pk,
            },
            wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
        )

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports._prepare_private_file')
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_message_queues_autotrade_and_forum_auto_etl(self, enqueue, prepare_file, get_filename):
        cases = (
            (
                'autotrade_excel_price_stock',
                ATWarehouse.objects.create(name='AutoTrade EKB', legend='EKB'),
                'AutoTradeExcelPriceStockUpdateETL',
            ),
            (
                'forum_auto_excel',
                FAWarehouse.objects.create(name='ForumAuto EKB'),
                'ForumAutoExcelETL',
            ),
        )
        for index, (processor, warehouse, etl_slug) in enumerate(cases, start=1):
            with self.subTest(processor=processor):
                self.route.processor = processor
                self.route.config = {'warehouse_id': warehouse.pk}
                self.route.save(update_fields=['processor', 'config'])
                prepare_file.return_value = (f'etl/mail/price-{index}.xlsx', str(index) * 64)
                enqueue.return_value = self.make_etl(etl_slug)

                [run] = process_incoming_message(self.make_message(message_id=f'<price-{processor}>').pk)

                self.assertEqual(run.status, MailImportStatusChoices.QUEUED)
                enqueue.assert_called_once_with(
                    slug=etl_slug,
                    parameters={
                        'file_storage_name': f'etl/mail/price-{index}.xlsx',
                        'warehouse_id': warehouse.pk,
                    },
                    wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
                )
                enqueue.reset_mock()

    @patch.object(MessageAttachment, 'get_filename', return_value='FORUM_AUTO_PRICE_EKT.zip')
    @patch('core.services.mail_imports._prepare_private_file', return_value=('etl/mail/price.zip', 'f' * 64))
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_forum_auto_route_with_zip_pattern_queues_zip(self, enqueue, prepare_file, get_filename):
        warehouse = FAWarehouse.objects.create(name='ForumAuto EKB')
        self.route.processor = 'forum_auto_excel'
        self.route.config = {'warehouse_id': warehouse.pk}
        self.route.attachment_pattern = r'(?i).*\.(xlsx|zip)$'
        self.route.save(update_fields=['processor', 'config', 'attachment_pattern'])
        enqueue.return_value = self.make_etl('ForumAutoExcelETL')

        [run] = process_incoming_message(self.make_message(message_id='<forum-zip>').pk)

        self.assertEqual(run.status, MailImportStatusChoices.QUEUED)
        enqueue.assert_called_once_with(
            slug='ForumAutoExcelETL',
            parameters={'file_storage_name': 'etl/mail/price.zip', 'warehouse_id': warehouse.pk},
            wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
        )

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports._prepare_private_file', return_value=('etl/mail/price.xlsx', 'a' * 64))
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_duplicate_signal_does_not_queue_etl_twice(self, enqueue, prepare_file, get_filename):
        enqueue.return_value = self.make_etl()
        message = self.make_message(message_id='<price-duplicate>')

        process_incoming_message(message.pk)
        process_incoming_message(message.pk)

        self.assertEqual(MailImportRun.objects.filter(route=self.route, message=message).count(), 1)
        enqueue.assert_called_once()

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports.send_to_log')
    def test_unknown_sender_is_rejected(self, send_to_log, get_filename):
        message = self.make_message(message_id='<spam>', sender='attacker@example.com')

        [run] = process_incoming_message(message.pk)

        self.assertEqual(run.status, MailImportStatusChoices.REJECTED)
        self.assertIn('не входит в разрешённый список', run.error)
        send_to_log.assert_called_once()

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports._prepare_private_file')
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_new_file_supersedes_not_started_import(self, enqueue, prepare_file, get_filename):
        old_message = self.make_message(message_id='<old>')
        old_etl = self.make_etl()
        MailImportRun.objects.create(
            route=self.route,
            message=old_message,
            attachment=old_message.attachments.get(),
            etl=old_etl,
            status=MailImportStatusChoices.QUEUED,
            private_storage_name='etl/mail/old.xlsx',
            checksum='a' * 64,
        )
        prepare_file.return_value = ('etl/mail/new.xlsx', 'b' * 64)
        enqueue.return_value = self.make_etl()
        new_message = self.make_message(message_id='<new>')

        process_incoming_message(new_message.pk)

        old_etl.refresh_from_db()
        old_run = MailImportRun.objects.get(message=old_message)
        self.assertEqual(old_etl.status, ETLStatus.CANCELLED)
        self.assertEqual(old_run.status, MailImportStatusChoices.SUPERSEDED)

    @patch.object(MessageAttachment, 'get_filename', return_value='price.xlsx')
    @patch('core.services.mail_imports._prepare_private_file')
    @patch('core.services.mail_imports.enqueue_registered_etl')
    def test_older_message_cannot_supersede_newer_import(self, enqueue, prepare_file, get_filename):
        older_message = self.make_message(message_id='<older-delayed>')
        newer_message = self.make_message(message_id='<newer-first>')
        prepare_file.return_value = ('etl/mail/new.xlsx', 'b' * 64)
        enqueue.return_value = self.make_etl()
        process_incoming_message(newer_message.pk)

        [older_run] = process_incoming_message(older_message.pk)

        self.assertEqual(older_run.status, MailImportStatusChoices.SUPERSEDED)
        enqueue.assert_called_once()

    def test_route_validates_rossko_warehouse(self):
        route = MailImportRoute(
            name='Invalid',
            mailbox=self.mailbox,
            processor='rossko_excel',
            config={'warehouse_id': 999999},
        )

        with self.assertRaises(ValidationError):
            route.full_clean()

    def test_routes_validate_autotrade_and_forum_auto_warehouses(self):
        for processor in ('autotrade_excel_price_stock', 'forum_auto_excel'):
            with self.subTest(processor=processor), self.assertRaises(ValidationError):
                MailImportRoute(
                    name='Invalid',
                    mailbox=self.mailbox,
                    processor=processor,
                    config={'warehouse_id': 999999},
                ).full_clean()

    def test_django_mailbox_attachments_use_private_storage_router(self):
        field = MessageAttachment._meta.get_field('document')

        self.assertIs(field.storage, mailbox_attachment_storage)


class MailImportSignalTests(TestCase):
    @patch('core.tasks.process_incoming_mail_task.delay')
    @patch('core.signals.send_to_log')
    def test_message_received_queues_processing_after_commit(self, send_to_log, delay):
        from django_mailbox.signals import message_received

        mailbox = Mailbox.objects.create(name='Inbox')
        message = Message.objects.create(
            mailbox=mailbox,
            subject='Price',
            message_id='<signal>',
            from_header='sender@example.com',
            to_header='inbox@example.com',
            body='',
        )

        with self.captureOnCommitCallbacks(execute=True):
            message_received.send(sender=mailbox, message=message)

        delay.assert_called_once_with(message_id=message.pk)
