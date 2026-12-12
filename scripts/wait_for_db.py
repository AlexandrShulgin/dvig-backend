import os
import sys
import time

from urllib.parse import urlparse

import psycopg


def main() -> None:
    database_url = os.getenv('DATABASE_URL', '')
    if not database_url:
        raise SystemExit('DATABASE_URL is not set.')

    parsed = urlparse(database_url)
    if parsed.scheme == 'sqlite':
        sys.stdout.write('SQLite detected, skipping database wait\n')
        return

    timeout = int(os.getenv('DB_WAIT_TIMEOUT', '60'))
    interval = int(os.getenv('DB_WAIT_INTERVAL', '2'))
    deadline = time.time() + timeout

    while time.time() < deadline:
        try:
            with psycopg.connect(database_url, connect_timeout=3):
                sys.stdout.write('Database is ready\n')
                return
        except psycopg.OperationalError as exc:
            sys.stdout.write(f'Waiting for database: {exc}\n')
            time.sleep(interval)

    raise SystemExit(f'Database did not become ready within {timeout} seconds.')


if __name__ == '__main__':
    main()
