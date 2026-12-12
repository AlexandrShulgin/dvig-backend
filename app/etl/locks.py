import logging

import os

from time import monotonic
from threading import Event, Timer, Thread
from contextlib import contextmanager

from django_redis import get_redis_connection

from common.locks import LockNotAcquiredError


logger = logging.getLogger(__name__)
ETL_LOCK_TIMEOUT = 600
ETL_LOCK_RENEW_INTERVAL = 30


def _terminate_etl_process():
    # Процесс должен прекратить записи до истечения блокировки, даже если Redis не отвечает
    os._exit(1)


class ETLLockHeartbeat:
    def __init__(self, lock, acquired_at):
        self.lock = lock
        self.stopped = Event()
        self.watchdog = None
        self.arm_watchdog(acquired_at)
        self.thread = Thread(target=self.renew, name='etl-lock-heartbeat', daemon=True)

    def arm_watchdog(self, renewed_at):
        watchdog = Timer(
            max(0, renewed_at + ETL_LOCK_TIMEOUT * 0.75 - monotonic()),
            _terminate_etl_process,
        )
        watchdog.daemon = True
        watchdog.start()
        if self.watchdog:
            self.watchdog.cancel()
        self.watchdog = watchdog

    def renew(self):
        while not self.stopped.wait(ETL_LOCK_RENEW_INTERVAL):
            renewed_at = monotonic()
            try:
                if not self.lock.extend(ETL_LOCK_TIMEOUT, replace_ttl=True):
                    raise RuntimeError('Redis не продлил блокировку ETL')
            except Exception:
                logger.exception('Потеря блокировки ETL: остановка процесса до истечения lease')
                _terminate_etl_process()
                return
            self.arm_watchdog(renewed_at)

    def stop(self):
        self.stopped.set()
        self.thread.join()
        self.watchdog.cancel()


@contextmanager
def etl_lock(lock_key):
    """Продлевает блокировку ETL и останавливает процесс при потере владения"""

    lock = get_redis_connection('default').lock(
        name=f'lock:{lock_key}', timeout=ETL_LOCK_TIMEOUT, blocking=False, thread_local=False
    )
    acquired_at = monotonic()
    if not lock.acquire():
        raise LockNotAcquiredError(f'Could not acquire lock: lock:{lock_key}')
    heartbeat = ETLLockHeartbeat(lock, acquired_at)
    heartbeat.thread.start()
    try:
        yield
    finally:
        heartbeat.stop()
        lock.release()
