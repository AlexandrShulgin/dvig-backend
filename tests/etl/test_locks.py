import os
import sys
import subprocess

from time import sleep, monotonic
from uuid import uuid4
from unittest.mock import Mock, patch

from django.conf import settings
from django.test import SimpleTestCase

from django_redis import get_redis_connection

from etl.locks import etl_lock, ETL_LOCK_TIMEOUT, ETLLockHeartbeat
from common.locks import LockNotAcquiredError


class ETLLockTests(SimpleTestCase):
    def test_lock_renews_in_separate_thread_and_releases_on_exception(self):
        redis = Mock()
        with (
            patch('etl.locks.get_redis_connection', return_value=redis),
            patch('etl.locks.ETLLockHeartbeat') as heartbeat,
            self.assertRaisesRegex(ValueError, 'failed'),
        ):
            with etl_lock('supplier:forum_auto'):
                raise ValueError('failed')
        redis.lock.assert_called_once_with(
            name='lock:supplier:forum_auto',
            timeout=ETL_LOCK_TIMEOUT,
            blocking=False,
            thread_local=False,
        )
        heartbeat.return_value.thread.start.assert_called_once()
        heartbeat.return_value.stop.assert_called_once()
        redis.lock.return_value.release.assert_called_once()

    def test_busy_lock_does_not_start_heartbeat_or_release_another_owner(self):
        redis = Mock()
        redis.lock.return_value.acquire.return_value = False
        with (
            patch('etl.locks.get_redis_connection', return_value=redis),
            patch('etl.locks.ETLLockHeartbeat') as heartbeat,
            self.assertRaises(LockNotAcquiredError),
        ):
            with etl_lock('supplier:forum_auto'):
                self.fail('Busy lock acquired')
        heartbeat.assert_not_called()
        redis.lock.return_value.release.assert_not_called()

    def test_renewal_replaces_ttl_and_rearms_watchdog(self):
        heartbeat = ETLLockHeartbeat.__new__(ETLLockHeartbeat)
        heartbeat.lock = Mock()
        heartbeat.stopped = Mock()
        heartbeat.stopped.wait.side_effect = [False, True]
        heartbeat.arm_watchdog = Mock()
        heartbeat.renew()
        heartbeat.lock.extend.assert_called_once_with(ETL_LOCK_TIMEOUT, replace_ttl=True)
        heartbeat.arm_watchdog.assert_called_once()

    def test_lease_loss_terminates_process_instead_of_continuing_writes(self):
        heartbeat = ETLLockHeartbeat.__new__(ETLLockHeartbeat)
        heartbeat.lock = Mock()
        heartbeat.lock.extend.side_effect = RuntimeError('Redis unavailable')
        heartbeat.stopped = Mock()
        heartbeat.stopped.wait.return_value = False
        with patch('etl.locks._terminate_etl_process') as terminate, patch('etl.locks.logger'):
            heartbeat.renew()
        terminate.assert_called_once()

    def test_watchdog_exits_before_lease_expires_if_renewal_hangs(self):
        heartbeat = ETLLockHeartbeat.__new__(ETLLockHeartbeat)
        heartbeat.watchdog = Mock()
        old_watchdog = heartbeat.watchdog
        with patch('etl.locks.Timer') as timer, patch('etl.locks.monotonic', return_value=100):
            heartbeat.arm_watchdog(100)
        self.assertEqual(timer.call_args.args[0], ETL_LOCK_TIMEOUT * 0.75)
        old_watchdog.cancel.assert_called_once()
        timer.return_value.start.assert_called_once()


class ETLLockProcessTests(SimpleTestCase):
    def test_lock_survives_long_work_but_expires_after_sigkill(self):
        """Проверяет реальное продление Redis-блокировки и освобождение после гибели процесса"""

        key = f'lock:etl-test:{uuid4().hex}'
        redis = get_redis_connection('default')
        code = f"""
import os, redis, time
import etl.locks as locks
client = redis.Redis.from_url(os.environ['ETL_TEST_REDIS_URL'])
locks.get_redis_connection = lambda alias: client
locks.ETL_LOCK_TIMEOUT = 2
locks.ETL_LOCK_RENEW_INTERVAL = 0.2
with locks.etl_lock({key.removeprefix('lock:')!r}):
    time.sleep(30)
"""
        process = subprocess.Popen(
            [sys.executable, '-c', code],
            env={**os.environ, 'ETL_TEST_REDIS_URL': settings.CACHES['default']['LOCATION']},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = monotonic() + 20
            while not redis.exists(key) and monotonic() < deadline and process.poll() is None:
                sleep(0.1)
            self.assertTrue(redis.exists(key), 'Child did not acquire Redis lock')
            sleep(3)
            self.assertIsNone(process.poll(), 'Heartbeat terminated healthy child')
            self.assertTrue(redis.exists(key), 'Lock expired during live import')
            contender = redis.lock(key, timeout=2, blocking=False)
            self.assertFalse(contender.acquire(), 'Concurrent import acquired live lock')
            process.kill()
            process.wait(timeout=5)
            deadline = monotonic() + 4
            while redis.exists(key) and monotonic() < deadline:
                sleep(0.1)
            self.assertFalse(redis.exists(key), 'Dead worker left a lock')
            self.assertTrue(contender.acquire(), 'Next import is still blocked')
            contender.release()
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
            redis.delete(key)
