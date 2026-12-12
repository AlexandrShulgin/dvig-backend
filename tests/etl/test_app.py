from logging import getLogger

from sys import getsizeof
from types import SimpleNamespace
from datetime import timedelta
from contextlib import nullcontext
from unittest.mock import patch

from django import forms
from django.db import connection
from django.test import TestCase, RequestFactory
from django.urls import reverse
from django.utils import timezone
from django.test.utils import CaptureQueriesContext
from django.contrib.auth import get_user_model
from django.contrib.admin import AdminSite
from django.contrib.auth.models import Permission

from celery.utils.serialization import get_pickleable_exception

from etl.admin import ETLAdmin, ETLStepAdmin, ETLStepsSection
from etl.forms import build_etl_run_form
from etl.tasks import run_registered_etl
from etl.models import ETL, ETLStep, ETLStatus
from etl.wrapper import flow, ETLError, ETLWrapper, ETLParameter, ETLConfigError
from etl.registry import get_registered_etls

from unfold.widgets import UnfoldAdminIntegerFieldWidget


class SuccessfulETL(ETLWrapper):
    """Успешный тестовый ETL."""

    @flow(1)
    def extract(self, items):
        """Получение данных."""

        return [1, 2, 3]

    @flow(2)
    def transform(self, items):
        """Преобразование данных."""

        return [item * 2 for item in items]


class FailingETL(ETLWrapper):
    """Падающий тестовый ETL."""

    @flow(1)
    def fail(self, items):
        """Падающий этап."""

        raise ValueError('boom')


class InterruptingETL(ETLWrapper):
    """Прерываемый тестовый ETL."""

    @flow(1)
    def interrupt(self, items):
        """Прерываемый этап."""

        raise KeyboardInterrupt


class ProgressingETL(ETLWrapper):
    """ETL с внутренним прогрессом."""

    @flow(1)
    def passthrough(self, items):
        """Обработка с прогрессом."""

        for index, _ in enumerate(items, start=1):
            self.current_step.update_progress(index / len(items) * 100)

        return items


class LoggingLevelETL(ETLWrapper):
    """ETL для проверки уровня логирования."""

    @flow(1)
    def log_messages(self, items):
        """Логирование сообщений."""

        self.logger.debug('debug message')
        self.logger.info('info message')
        self.logger.warning('warning message')

        return []


class ParameterizedETL(ETLWrapper):
    """ETL с параметрами запуска."""

    input_parameters = (ETLParameter(name='value', field_class=forms.IntegerField, label='Значение'),)

    def start(self, *args, **kwargs):
        return kwargs

    @flow(1)
    def passthrough(self, items):
        """Параметризованный этап."""

        return items


class PermissionedETL(ETLWrapper):
    """ETL с отдельным правом запуска."""

    permission_required = 'etl.view_etl'

    @flow(1)
    def passthrough(self, items):
        """Проверка прав."""

        return items


class SupplierTaskETL:
    concurrency_key = 'supplier:rossko'
    concurrency_timeout = 60 * 60 * 6

    def __init__(self, **kwargs):
        pass

    def bind_etl_run(self, etl):
        pass

    @staticmethod
    def deserialize_run_parameters(parameters):
        return parameters

    def start_with_parameters(self, **parameters):
        pass


SupplierTaskETL.__module__ = 'suppliers.rossko.etl'


class ETLTaskTest(TestCase):
    def test_supplier_etl_uses_only_its_own_lock(self):
        etl = ETL.objects.create(name='RosskoExcelETL', description='', steps_count=0)

        with (
            patch('etl.tasks.get_registered_etl', return_value=SupplierTaskETL),
            patch('etl.tasks.etl_lock', return_value=nullcontext()) as lock,
        ):
            run_registered_etl.run(etl_id=etl.pk, slug='RosskoExcelETL', wrapper_kwargs={}, parameters={})

        lock.assert_called_once_with('supplier:rossko')

    def test_deleted_etl_retry_is_ignored(self):
        run_registered_etl.run(etl_id=999999, slug='RosskoExcelETL', wrapper_kwargs={}, parameters={})


class ETLWrapperTest(TestCase):
    def test_partial_step_does_not_stop_following_steps_and_can_be_repeated(self):
        class PartialETL(SuccessfulETL):
            """Тестовый ETL с частично выполненным первым шагом"""

            @flow(1)
            def extract(self, items):
                """Получение данных с пропусками"""
                if items is None:
                    self.mark_partial('Не удалось обновить карточку #42')
                self.current_step.update_processed_count(12)
                return [1, 2, 3]

        wrapper = PartialETL()
        self.assertEqual(wrapper.run(), [2, 4, 6])
        self.assertEqual(wrapper.etl.status, ETLStatus.PARTIAL)
        self.assertIsNotNone(wrapper.etl.finished_at)
        steps = list(wrapper.etl.steps.order_by('step'))
        self.assertEqual([step.status for step in steps], [ETLStatus.PARTIAL, ETLStatus.SUCCESS])
        self.assertIn('карточку #42', steps[0].log)
        self.assertEqual(steps[0].progress, 100)
        self.assertEqual(steps[0].processed_count, 12)
        wrapper.run(items=[1])
        self.assertEqual(wrapper.etl.status, ETLStatus.SUCCESS)

    def test_etl_error_is_pickleable_for_celery(self):
        error = ETLError(message='failed', result=['item'])

        self.assertIsInstance(get_pickleable_exception(error), ETLError)

    def test_successful_run_updates_lifecycle(self):
        logger = getLogger(SuccessfulETL.__name__)
        handlers_count = len(logger.handlers)

        wrapper = SuccessfulETL()
        result = wrapper.run()

        self.assertEqual(result, [2, 4, 6])
        self.assertIsNone(wrapper.handler)
        self.assertEqual(len(logger.handlers), handlers_count)

        etl = ETL.objects.get(name=SuccessfulETL.__name__)
        self.assertEqual(etl.status, ETLStatus.SUCCESS)
        self.assertIsNotNone(etl.started_at)
        self.assertIsNotNone(etl.finished_at)

        steps = list(etl.steps.order_by('step'))
        self.assertEqual(len(steps), 2)
        self.assertTrue(all(step.status == ETLStatus.SUCCESS for step in steps))
        self.assertTrue(all(step.progress == 100 for step in steps))
        self.assertTrue(all(step.data_size is not None for step in steps))
        self.assertGreater(steps[0].data_size, getsizeof([1, 2, 3]))
        self.assertEqual([step.processed_count for step in steps], [3, 3])
        self.assertTrue(all(step.average_time_per_item is not None for step in steps))

    def test_failed_run_marks_error_and_reraises(self):
        wrapper = FailingETL()

        with self.assertRaises(ETLError):
            wrapper.run()

        etl = ETL.objects.get(name=FailingETL.__name__)
        step = etl.steps.get()

        self.assertEqual(etl.status, ETLStatus.ERROR)
        self.assertEqual(step.status, ETLStatus.ERROR)
        self.assertIsNotNone(etl.finished_at)
        self.assertIsNotNone(step.finished_at)
        self.assertIsNone(wrapper.handler)

    def test_failed_run_can_suppress_exception_explicitly(self):
        wrapper = FailingETL(raise_errors=False)

        self.assertIsNone(wrapper.run())
        self.assertEqual(ETL.objects.get(name=FailingETL.__name__).status, ETLStatus.ERROR)

    def test_interrupted_run_marks_cancelled(self):
        wrapper = InterruptingETL()

        with self.assertRaises(KeyboardInterrupt):
            wrapper.run()

        etl = ETL.objects.get(name=InterruptingETL.__name__)
        step = etl.steps.get()

        self.assertEqual(etl.status, ETLStatus.CANCELLED)
        self.assertEqual(step.status, ETLStatus.CANCELLED)
        self.assertIsNotNone(etl.finished_at)
        self.assertIsNotNone(step.finished_at)

    def test_config_error_does_not_create_etl_run(self):
        class DuplicateStepETL(ETLWrapper):
            """ETL с некорректной конфигурацией."""

            @flow(1)
            def first(self, items):
                """Первый этап."""

                return items

            @flow(1)
            def second(self, items):
                """Второй этап."""

                return items

        with self.assertRaises(ETLConfigError):
            DuplicateStepETL()

        self.assertFalse(ETL.objects.filter(name='DuplicateStepETL').exists())

    def test_step_progress_uses_values_reported_by_etl(self):
        original_update_progress = ETLStep.update_progress
        progress_values = []

        def capture_progress(step, progress):
            progress_values.append(round(float(progress), 2))
            return original_update_progress(step, progress)

        with patch.object(ETLStep, 'update_progress', autospec=True, side_effect=capture_progress):
            result = ProgressingETL().run([1, 2, 3, 4, 5])

        self.assertEqual(result, [1, 2, 3, 4, 5])
        self.assertEqual(progress_values, [20, 40, 60, 80, 100])

    def test_step_progress_limits_database_updates(self):
        etl = ETL.objects.create(name='ProgressETL', description='Progress ETL', steps_count=1)
        step = ETLStep.objects.create(etl=etl, name='Progress', func='progress', step=1, progress=0)

        with patch('etl.models.monotonic', side_effect=[0, 0.1, 1.1, 1.2]), patch.object(step, 'save') as save:
            step.update_progress(1)
            step.update_progress(2)
            step.update_progress(3)
            step.update_progress(100)

        self.assertEqual(save.call_count, 3)
        self.assertEqual(step.progress, 100)

    def test_step_progress_skips_unchanged_value(self):
        etl = ETL.objects.create(name='ProgressETL', description='Progress ETL', steps_count=1)
        step = ETLStep.objects.create(etl=etl, name='Progress', func='progress', step=1, progress=10)

        with patch.object(step, 'save') as save:
            step.update_progress(10)

        save.assert_not_called()

    def test_bound_etl_run_reuses_existing_record(self):
        wrapper = SuccessfulETL()
        etl = wrapper.create_etl_run()

        wrapper.bind_etl_run(etl)
        result = wrapper.run()

        self.assertEqual(result, [2, 4, 6])
        self.assertEqual(ETL.objects.count(), 1)

        etl.refresh_from_db()
        self.assertEqual(etl.status, ETLStatus.SUCCESS)
        self.assertIsNotNone(etl.started_at)
        self.assertEqual(etl.steps.count(), 2)

    def test_build_etl_run_form_includes_wrapper_and_input_parameters(self):
        form_cls = build_etl_run_form(ParameterizedETL)
        form = form_cls(
            data={
                'value': '7',
                'etl_logging_extra': 'on',
                'etl_log_level': 'WARNING',
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['value'], 7)
        self.assertTrue(form.cleaned_data['etl_logging_extra'])
        self.assertEqual(form.cleaned_data['etl_log_level'], 'WARNING')
        self.assertIsInstance(form.fields['value'].widget, UnfoldAdminIntegerFieldWidget)

    def test_log_messages_include_level_name(self):
        original_add_log = ETLStep.add_log
        writes = []

        def capture_log(step, text):
            writes.append(text)
            return original_add_log(step, text)

        with patch.object(ETLStep, 'add_log', autospec=True, side_effect=capture_log):
            LoggingLevelETL().run()

        step = ETL.objects.get(name=LoggingLevelETL.__name__).steps.get()

        self.assertEqual(len(writes), 1)
        self.assertIn('INFO | info message', step.log)
        self.assertIn('WARNING | warning message', step.log)

    def test_log_level_filters_step_log(self):
        LoggingLevelETL(log_level='WARNING').run()

        step = ETL.objects.get(name=LoggingLevelETL.__name__).steps.get()

        self.assertNotIn('INFO | info message', step.log)
        self.assertIn('WARNING | warning message', step.log)

    def test_debug_log_level_captures_debug_and_restores_logger_level(self):
        logger = getLogger(LoggingLevelETL.__name__)
        original_level = logger.level

        LoggingLevelETL(log_level='DEBUG').run()

        step = ETL.objects.get(name=LoggingLevelETL.__name__).steps.get()
        self.assertIn('DEBUG | debug message', step.log)
        self.assertEqual(logger.level, original_level)

    def test_start_with_parameters_delegates_to_start(self):
        self.assertEqual(ParameterizedETL().start_with_parameters(value=7), {'value': 7})

    def test_run_permission_uses_class_permission_or_superuser_default(self):
        user = get_user_model().objects.create_user(
            username='etl-permission-user',
            email='etl-permission-user@example.com',
            password='password',
            first_name='ETL',
            last_name='Permission',
            phone='+79990000007',
            is_staff=True,
        )
        superuser = get_user_model().objects.create_superuser(
            username='etl-permission-superuser',
            email='etl-permission-superuser@example.com',
            password='password',
            first_name='ETL',
            last_name='Superuser',
            phone='+79990000008',
        )

        self.assertFalse(SuccessfulETL.has_run_permission(user))
        self.assertTrue(SuccessfulETL.has_run_permission(superuser))
        self.assertFalse(PermissionedETL.has_run_permission(user))

        user.user_permissions.add(Permission.objects.get(codename='view_etl'))
        user = get_user_model().objects.get(pk=user.pk)

        self.assertTrue(PermissionedETL.has_run_permission(user))

    def test_registry_autodiscovers_supplier_etls(self):
        registered_etls = get_registered_etls()

        self.assertIn('AutoTradeWarehouseETL', registered_etls)
        self.assertIn('AutoTradeExcelETL', registered_etls)
        self.assertIn('JapanCarCountriesETL', registered_etls)
        self.assertIn('JapanCarModelsETL', registered_etls)

    def test_admin_run_views_render_for_superuser(self):
        user = get_user_model().objects.create_superuser(
            username='admin',
            email='admin@example.com',
            password='password',
            first_name='Admin',
            last_name='User',
            phone='+79990000000',
        )
        self.client.force_login(user)

        response = self.client.get(reverse('admin:etl_etl_changelist'), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Запустить ETL')
        self.assertContains(response, 'Сбросить блокировки ETL')

        response = self.client.get(reverse('admin:etl_etl_run_list'), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'AutoTradeWarehouseETL')

        response = self.client.get(reverse('admin:etl_etl_run', args=('AutoTradeWarehouseETL',)), secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Загрузка доступных складов')

    def test_admin_reset_locks_deletes_registered_etl_locks_for_superuser(self):
        user = get_user_model().objects.create_superuser(
            username='lock-reset-admin',
            email='lock-reset-admin@example.com',
            password='password',
            first_name='Lock',
            last_name='Reset',
            phone='+79990000009',
        )
        self.client.force_login(user)
        with patch('etl.admin.delete_redis_locks', return_value=4) as delete_locks:
            response = self.client.post(reverse('admin:etl_etl_reset_locks'), {'_form_submitted': '1'}, secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['HX-Redirect'], '/admin/etl/etl/')
        delete_locks.assert_called_once_with(
            {
                'catalog:openai-part-type-classification',
                'supplier:autotrade',
                'supplier:forum_auto',
                'supplier:japancar',
                'supplier:rossko',
                'supplier:shatem',
            }
        )

    def test_admin_reset_locks_requires_superuser(self):
        user = get_user_model().objects.create_user(
            username='lock-reset-staff',
            email='lock-reset-staff@example.com',
            password='password',
            first_name='Lock',
            last_name='Staff',
            phone='+79990000010',
            is_staff=True,
        )
        self.client.force_login(user)

        response = self.client.post(reverse('admin:etl_etl_reset_locks'), {'_form_submitted': '1'}, secure=True)

        self.assertEqual(response.status_code, 403)

    def test_admin_run_post_queues_celery_task_for_superuser(self):
        user = get_user_model().objects.create_superuser(
            username='queue-admin',
            email='queue-admin@example.com',
            password='password',
            first_name='Queue',
            last_name='Admin',
            phone='+79990000001',
        )
        self.client.force_login(user)

        with patch('etl.services.run_registered_etl.delay', return_value=SimpleNamespace(id='task-1')) as delay:
            response = self.client.post(
                reverse('admin:etl_etl_run', args=('AutoTradeWarehouseETL',)),
                secure=True,
                follow=False,
            )

        etl = ETL.objects.get(name='AutoTradeWarehouseETL')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(etl.status, ETLStatus.NEW)
        self.assertEqual(etl.queued_by, user)
        self.assertIsNotNone(etl.queued_at)
        self.assertEqual(etl.celery_task_id, 'task-1')
        self.assertEqual(
            etl.run_parameters,
            {
                'wrapper_kwargs': {'logging_extra': False, 'log_level': 'INFO'},
                'parameters': {},
            },
        )
        delay.assert_called_once_with(
            etl_id=etl.pk,
            slug='AutoTradeWarehouseETL',
            wrapper_kwargs={'logging_extra': False, 'log_level': 'INFO'},
            parameters={},
        )

    def test_admin_run_post_requires_superuser(self):
        user = get_user_model().objects.create_user(
            username='staff',
            email='staff@example.com',
            password='password',
            first_name='Staff',
            last_name='User',
            phone='+79990000002',
            is_staff=True,
        )
        self.client.force_login(user)

        response = self.client.post(reverse('admin:etl_etl_run', args=('AutoTradeWarehouseETL',)), secure=True)

        self.assertEqual(response.status_code, 403)
        self.assertFalse(ETL.objects.filter(name='AutoTradeWarehouseETL').exists())

    def test_admin_repeat_run_requeues_saved_parameters(self):
        user = get_user_model().objects.create_superuser(
            username='repeat-admin',
            email='repeat-admin@example.com',
            password='password',
            first_name='Repeat',
            last_name='Admin',
            phone='+79990000003',
        )
        self.client.force_login(user)

        original = ETL.objects.create(
            name='AutoTradeWarehouseETL',
            description='Загрузка доступных складов',
            steps_count=2,
            status=ETLStatus.SUCCESS,
            run_parameters={
                'wrapper_kwargs': {'logging_extra': True},
                'parameters': {'foo': 'bar'},
            },
        )

        with patch('etl.services.run_registered_etl.delay', return_value=SimpleNamespace(id='task-repeat')) as delay:
            response = self.client.post(reverse('admin:etl_etl_repeat', args=(original.pk,)), secure=True)

        repeated = ETL.objects.exclude(pk=original.pk).get()
        expected_run_parameters = {
            'wrapper_kwargs': {'logging_extra': True},
            'parameters': {'foo': 'bar'},
        }
        self.assertEqual(response.status_code, 302)
        self.assertEqual(repeated.status, ETLStatus.NEW)
        self.assertEqual(repeated.queued_by, user)
        self.assertEqual(repeated.celery_task_id, 'task-repeat')
        self.assertEqual(repeated.run_parameters, expected_run_parameters)
        delay.assert_called_once_with(
            etl_id=repeated.pk,
            slug='AutoTradeWarehouseETL',
            wrapper_kwargs={'logging_extra': True},
            parameters={'foo': 'bar'},
        )

    def test_admin_repeat_run_view_shows_saved_parameters_and_steps(self):
        user = get_user_model().objects.create_superuser(
            username='repeat-view-admin',
            email='repeat-view-admin@example.com',
            password='password',
            first_name='Repeat',
            last_name='View',
            phone='+79990000005',
        )
        self.client.force_login(user)

        started_at = timezone.now() - timedelta(seconds=10)
        finished_at = timezone.now()
        etl = ETL.objects.create(
            name='AutoTradeWarehouseETL',
            description='Загрузка доступных складов',
            steps_count=1,
            status=ETLStatus.SUCCESS,
            started_at=started_at,
            finished_at=finished_at,
            run_parameters={
                'wrapper_kwargs': {'logging_extra': True},
                'parameters': {'warehouse_id': 7},
            },
        )
        ETLStep.objects.create(
            etl=etl,
            name='Сохранение доступных складов',
            func='flow_save',
            step=1,
            status=ETLStatus.SUCCESS,
            progress=100,
            processed_count=25,
            started_at=started_at,
            finished_at=finished_at,
        )

        response = self.client.get(reverse('admin:etl_etl_repeat', args=(etl.pk,)), secure=True)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Параметры wrapper')
        self.assertContains(response, '&quot;warehouse_id&quot;: 7')
        self.assertContains(response, 'Сохранение доступных складов')
        self.assertContains(response, '25')

    def test_admin_cancel_run_revokes_celery_task(self):
        user = get_user_model().objects.create_superuser(
            username='cancel-admin',
            email='cancel-admin@example.com',
            password='password',
            first_name='Cancel',
            last_name='Admin',
            phone='+79990000004',
        )
        self.client.force_login(user)

        etl = ETL.objects.create(
            name='AutoTradeWarehouseETL',
            description='Загрузка доступных складов',
            steps_count=2,
            status=ETLStatus.NEW,
            celery_task_id='task-cancel',
        )

        with patch('etl.admin.AsyncResult') as async_result_cls:
            response = self.client.post(reverse('admin:etl_etl_cancel', args=(etl.pk,)), secure=True)

        self.assertEqual(response.status_code, 302)
        async_result_cls.assert_called_once_with('task-cancel')
        async_result_cls.return_value.revoke.assert_called_once_with(terminate=False, signal=None)

        etl.refresh_from_db()
        self.assertEqual(etl.status, ETLStatus.CANCELLED)
        self.assertIsNotNone(etl.finished_at)

    def test_admin_cancel_in_progress_run_marks_active_step_cancelled(self):
        user = get_user_model().objects.create_superuser(
            username='cancel-progress-admin',
            email='cancel-progress-admin@example.com',
            password='password',
            first_name='Cancel',
            last_name='Progress',
            phone='+79990000005',
        )
        self.client.force_login(user)

        etl = ETL.objects.create(
            name='AutoTradeWarehouseETL',
            description='Загрузка доступных складов',
            steps_count=2,
            status=ETLStatus.IN_PROGRESS,
            celery_task_id='task-progress-cancel',
            started_at=timezone.now(),
        )
        step = ETLStep.objects.create(
            etl=etl,
            name='Active step',
            func='flow_active',
            step=1,
            status=ETLStatus.IN_PROGRESS,
            started_at=timezone.now(),
        )

        with patch('etl.admin.AsyncResult') as async_result_cls:
            response = self.client.post(reverse('admin:etl_etl_cancel', args=(etl.pk,)), secure=True)

        self.assertEqual(response.status_code, 302)
        async_result_cls.assert_called_once_with('task-progress-cancel')
        async_result_cls.return_value.revoke.assert_called_once_with(terminate=True, signal='SIGTERM')

        etl.refresh_from_db()
        step.refresh_from_db()
        self.assertEqual(etl.status, ETLStatus.CANCELLED)
        self.assertEqual(step.status, ETLStatus.CANCELLED)
        self.assertIsNotNone(etl.finished_at)
        self.assertIsNotNone(step.finished_at)

    def test_etl_step_admin_formats_log_with_line_breaks(self):
        etl = ETL.objects.create(name='LogETL', description='Log ETL', steps_count=1, status=ETLStatus.SUCCESS)
        step = ETLStep.objects.create(
            etl=etl,
            name='Log step',
            func='run',
            step=1,
            status=ETLStatus.SUCCESS,
            log='first line\nsecond line',
        )

        html = str(ETLStepAdmin(ETLStep, AdminSite()).formatted_log(step))

        self.assertIn('<pre', html)
        self.assertIn('white-space: pre-wrap', html)
        self.assertIn('first line\nsecond line', html)

    def test_etl_admin_steps_log_renders_progress_summary(self):
        started_at = timezone.now() - timedelta(seconds=10)
        etl = ETL.objects.create(
            name='ProgressETL',
            description='Progress ETL',
            steps_count=2,
            status=ETLStatus.IN_PROGRESS,
            started_at=started_at,
        )
        ETLStep.objects.create(
            etl=etl,
            name='Done step',
            func='done',
            step=1,
            status=ETLStatus.SUCCESS,
            progress=100,
            processed_count=10,
            started_at=started_at,
            finished_at=started_at + timedelta(seconds=2),
        )
        ETLStep.objects.create(
            etl=etl,
            name='Current step',
            func='current',
            step=2,
            status=ETLStatus.IN_PROGRESS,
            progress=50,
            processed_count=5,
            started_at=started_at,
        )

        html = str(ETLAdmin(ETL, AdminSite()).steps_log(etl))

        self.assertIn('75%', html)
        self.assertIn('style="width: 75%"', html)
        self.assertIn('1/2 шагов', html)
        self.assertIn('Current step', html)
        self.assertIn('5 строк', html)
        model_admin = ETLAdmin(ETL, AdminSite())
        self.assertEqual(model_admin.status_badge(etl), (ETLStatus.IN_PROGRESS, 'В процессе'))
        self.assertEqual(model_admin.status_badge.label[ETLStatus.IN_PROGRESS], 'warning')

    def test_etl_steps_section_renders_step_table(self):
        started_at = timezone.now() - timedelta(seconds=2)
        etl = ETL.objects.create(name='SectionETL', description='Section ETL', steps_count=1, status=ETLStatus.SUCCESS)
        ETLStep.objects.create(
            etl=etl,
            name='Section step',
            func='section',
            step=1,
            status=ETLStatus.SUCCESS,
            progress=100,
            processed_count=4,
            started_at=started_at,
            finished_at=started_at + timedelta(seconds=2),
        )

        request = RequestFactory().get('/admin/etl/etl/')
        html = ETLStepsSection(request, etl).render()

        self.assertIn('Section step', html)
        self.assertIn('Шаг', html)
        self.assertIn('Прогресс', html)
        self.assertIn('100%', html)
        self.assertIn('style="width: 100%"', html)
        self.assertIn('Размер', html)
        self.assertIn('Успешно', html)
        self.assertIn('bg-green-100', html)
        self.assertIn('500.0 мс/строку', html)
        self.assertNotIn('Data size humanize', html)

    def test_etl_admin_queryset_prefetches_changelist_data(self):
        user = get_user_model().objects.create_superuser(
            username='query-admin',
            email='query-admin@example.com',
            password='password',
            first_name='Query',
            last_name='Admin',
            phone='+79990000006',
        )
        started_at = timezone.now() - timedelta(seconds=2)

        for index in range(2):
            etl = ETL.objects.create(
                name=f'QueryETL{index}',
                description='Query ETL',
                steps_count=2,
                status=ETLStatus.SUCCESS,
                queued_by=user,
                started_at=started_at,
                finished_at=started_at + timedelta(seconds=2),
            )
            for step_number in range(1, 3):
                ETLStep.objects.create(
                    etl=etl,
                    name=f'Step {step_number}',
                    func='run',
                    step=step_number,
                    status=ETLStatus.SUCCESS,
                    progress=100,
                    processed_count=10,
                    started_at=started_at,
                    finished_at=started_at + timedelta(seconds=step_number),
                )

        request = RequestFactory().get('/admin/etl/etl/')
        request.user = user
        model_admin = ETLAdmin(ETL, AdminSite())
        etls = list(model_admin.get_queryset(request).filter(name__startswith='QueryETL').order_by('id'))

        with CaptureQueriesContext(connection) as queries:
            for etl in etls:
                self.assertEqual(etl.queued_by.email, 'query-admin@example.com')
                str(model_admin.steps_log(etl))
                ETLStepsSection(request, etl).render()

        self.assertEqual(len(queries), 0)

    def test_etl_step_admin_displays_average_time_per_item(self):
        started_at = timezone.now()
        etl = ETL.objects.create(name='MetricsETL', description='Metrics ETL', steps_count=1, status=ETLStatus.SUCCESS)
        step = ETLStep.objects.create(
            etl=etl,
            name='Metrics step',
            func='run',
            step=1,
            status=ETLStatus.SUCCESS,
            processed_count=4,
            started_at=started_at,
            finished_at=started_at + timedelta(seconds=2),
        )

        value = ETLStepAdmin(ETLStep, AdminSite()).average_time_per_item_display(step)

        self.assertEqual(value, '500.0 мс/строку')
