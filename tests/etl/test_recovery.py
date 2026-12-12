from types import SimpleNamespace
from datetime import timedelta
from contextlib import nullcontext
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from kombu import Message
from celery.signals import task_failure
from billiard.exceptions import WorkerLostError
from celery.worker.request import Request

from etl.tasks import run_registered_etl, recover_interrupted_etls
from etl.models import ETL, ETLStep, ETLStatus, TERMINAL_STATUSES
from common.locks import LockNotAcquiredError
from etl.recovery import mark_interrupted_runs


class ETLRecoveryTests(TestCase):
    def setUp(self):
        self.etl_cls = SimpleNamespace(__name__='ForumAutoExcelETL', concurrency_key='supplier:forum_auto')
        self.registry = {'ForumAutoExcelETL': self.etl_cls}
        self.run = ETL.objects.create(
            name='ForumAutoExcelETL',
            steps_count=2,
            status=ETLStatus.IN_PROGRESS,
            celery_task_id='lost-task',
            started_at=timezone.now() - timedelta(hours=8),
        )
        self.completed = ETLStep.objects.create(
            etl=self.run,
            name='Read',
            func='read',
            step=1,
            status=ETLStatus.SUCCESS,
            progress=100,
        )
        self.active = ETLStep.objects.create(
            etl=self.run,
            name='Save',
            func='save',
            step=2,
            status=ETLStatus.IN_PROGRESS,
            progress=0,
        )

    def test_worker_loss_signal_finishes_only_matching_active_run(self):
        other = ETL.objects.create(
            name=self.run.name, steps_count=0, status=ETLStatus.IN_PROGRESS, celery_task_id='other-task'
        )
        for _ in range(2):
            responses = task_failure.send(
                sender=self.__class__, task_id='lost-task', exception=WorkerLostError('signal 9 (SIGKILL)')
            )
            self.assertFalse(any(isinstance(response, Exception) for _, response in responses))
        self.run.refresh_from_db()
        self.active.refresh_from_db()
        self.completed.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(self.run.status, ETLStatus.ERROR)
        self.assertIsNotNone(self.run.finished_at)
        self.assertEqual(self.active.status, ETLStatus.ERROR)
        self.assertIsNotNone(self.active.finished_at)
        self.assertEqual(self.active.log.count('Процесс worker аварийно завершён'), 1)
        self.assertEqual(self.completed.status, ETLStatus.SUCCESS)
        self.assertEqual(other.status, ETLStatus.IN_PROGRESS)

    def test_worker_loss_preserves_terminal_runs(self):
        for status in TERMINAL_STATUSES:
            self.run.status = status
            self.run.save(update_fields=['status'])
            task_failure.send(sender=self.__class__, task_id='lost-task', exception=WorkerLostError('lost'))
            self.run.refresh_from_db()
            self.assertEqual(self.run.status, status)

    def test_parent_request_reports_lost_worker_without_child_cleanup(self):
        message = Message(
            headers={'id': 'lost-task', 'task': run_registered_etl.name},
            body=([], {}, {}),
        )
        request = Request(message, decoded=True, app=run_registered_etl.app, task=run_registered_etl)
        error = WorkerLostError('signal 9 (SIGKILL)')
        with patch.object(run_registered_etl.backend, 'mark_as_failure'):
            request.on_failure(SimpleNamespace(exception=error, traceback=''), return_ok=True)
        self.run.refresh_from_db()
        self.active.refresh_from_db()
        self.assertEqual(self.run.status, ETLStatus.ERROR)
        self.assertIn('SIGKILL', self.active.log)

    def test_regular_failure_is_left_to_wrapper(self):
        task_failure.send(sender=self.__class__, task_id='lost-task', exception=ValueError('ordinary error'))
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, ETLStatus.IN_PROGRESS)

    def test_scheduled_run_captures_current_task_id(self):
        from tests.etl.test_app import SuccessfulETL

        with patch('etl.wrapper.current_task', request=SimpleNamespace(id='scheduled-task')):
            wrapper = SuccessfulETL()
            wrapper.run()
        self.assertEqual(wrapper.etl.celery_task_id, 'scheduled-task')

    def test_direct_run_has_no_task_id(self):
        from tests.etl.test_app import SuccessfulETL

        with patch('etl.wrapper.current_task', None):
            wrapper = SuccessfulETL()
            wrapper.run()
        self.assertIsNone(wrapper.etl.celery_task_id)

    def test_dead_worker_run_and_active_step_become_errors(self):
        with (
            patch('etl.registry.get_registered_etls', return_value=self.registry),
            patch('etl.recovery.get_registered_etls', return_value=self.registry),
            patch('etl.tasks.etl_lock', return_value=nullcontext()) as lock,
        ):
            recover_interrupted_etls.run()
        lock.assert_called_once_with('supplier:forum_auto')
        self.run.refresh_from_db()
        self.active.refresh_from_db()
        self.completed.refresh_from_db()
        self.assertEqual(self.run.status, ETLStatus.ERROR)
        self.assertIsNotNone(self.run.finished_at)
        self.assertEqual(self.active.status, ETLStatus.ERROR)
        self.assertIsNotNone(self.active.finished_at)
        self.assertIn('процесс потерял блокировку', self.active.log)
        self.assertEqual(self.completed.status, ETLStatus.SUCCESS)
        self.assertEqual(self.completed.progress, 100)

    def test_live_worker_is_preserved_even_after_eight_hours(self):
        with (
            patch('etl.registry.get_registered_etls', return_value=self.registry),
            patch('etl.tasks.etl_lock', side_effect=LockNotAcquiredError('busy')),
        ):
            recover_interrupted_etls.run()
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, ETLStatus.IN_PROGRESS)

    def test_new_run_recovers_all_classes_sharing_supplier_lock(self):
        self.registry['ForumAutoImagesETL'] = SimpleNamespace(
            __name__='ForumAutoImagesETL',
            concurrency_key='supplier:forum_auto',
        )
        self.run.name = 'ForumAutoImagesETL'
        self.run.save(update_fields=['name'])
        next_run = ETL.objects.create(name='ForumAutoExcelETL', steps_count=0, status=ETLStatus.WAITING)
        with (
            patch('etl.recovery.get_registered_etls', return_value=self.registry),
            patch('etl.tasks.get_registered_etl') as get_class,
            patch('etl.tasks.etl_lock', return_value=nullcontext()),
        ):
            get_class.return_value.concurrency_key = 'supplier:forum_auto'
            run_registered_etl.run(etl_id=next_run.pk, slug='ForumAutoExcelETL', wrapper_kwargs={}, parameters={})
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, ETLStatus.ERROR)
        get_class.return_value.return_value.start_with_parameters.assert_called_once()

    def test_terminal_run_is_not_executed_on_redelivery(self):
        for status in TERMINAL_STATUSES:
            with self.subTest(status=status), patch('etl.tasks.etl_lock') as lock:
                self.run.status = status
                self.run.save(update_fields=['status'])
                run_registered_etl.run(etl_id=self.run.pk, slug='ForumAutoExcelETL', wrapper_kwargs={}, parameters={})
                lock.assert_not_called()

    def test_recent_run_is_not_recovered_by_periodic_check(self):
        self.run.started_at = timezone.now()
        self.run.save(update_fields=['started_at'])
        with patch('etl.tasks.etl_lock') as lock:
            recover_interrupted_etls.run()
        lock.assert_not_called()

    def test_run_without_supplier_lock_is_recovered_by_run_id(self):
        self.etl_cls.concurrency_key = None
        with patch('etl.recovery.get_registered_etls', return_value=self.registry):
            mark_interrupted_runs(f'etl:run:{self.run.pk}')
        self.run.refresh_from_db()
        self.assertEqual(self.run.status, ETLStatus.ERROR)

    def test_waiting_and_direct_runs_are_not_marked_interrupted(self):
        waiting = ETL.objects.create(name=self.run.name, steps_count=0, status=ETLStatus.WAITING)
        self.run.celery_task_id = None
        self.run.save(update_fields=['celery_task_id'])
        with patch('etl.recovery.get_registered_etls', return_value=self.registry):
            mark_interrupted_runs('supplier:forum_auto')
        self.run.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(self.run.status, ETLStatus.IN_PROGRESS)
        self.assertEqual(waiting.status, ETLStatus.WAITING)
