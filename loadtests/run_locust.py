"""Запускает Locust с безопасным завершением CSV writer greenlet"""

import gevent

from locust import stats
from locust.main import main


_spawn = gevent.spawn
_close_files = stats.StatsCSVFileWriter.close_files


def _spawn_with_writer_tracking(*args, **kwargs):
    greenlet = _spawn(*args, **kwargs)
    target = args[0] if args else None
    writer = getattr(target, '__self__', None)
    if isinstance(writer, stats.StatsCSVFileWriter):
        writer._loadtest_greenlet = greenlet
    return greenlet


def _close_files_safely(writer):
    greenlet = getattr(writer, '_loadtest_greenlet', None)
    if greenlet is not None and not greenlet.dead:
        greenlet.kill(block=True)
    _close_files(writer)


gevent.spawn = _spawn_with_writer_tracking
stats.StatsCSVFileWriter.close_files = _close_files_safely


if __name__ == '__main__':
    main()
