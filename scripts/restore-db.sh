#!/bin/sh
set -eu

jobs=${1:-2}
case "$jobs" in
    ''|*[!0-9]*) printf '%s\n' 'Число процессов должно быть положительным целым' >&2; exit 1 ;;
esac
if [ "$jobs" -lt 1 ]; then
    printf '%s\n' 'Число процессов должно быть больше нуля' >&2
    exit 1
fi

# Проверяем формат и читаемость архива до удаления объектов локальной базы
pg_restore --list /backup.dump >/dev/null

export PGPASSWORD="$POSTGRES_PASSWORD"
exec pg_restore \
    --host=postgres \
    --username="$POSTGRES_USER" \
    --dbname="$POSTGRES_DB" \
    --clean --if-exists --no-owner --no-acl \
    --exit-on-error --jobs="$jobs" \
    /backup.dump
