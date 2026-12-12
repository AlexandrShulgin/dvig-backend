#!/bin/sh
# Скопировать в /opt/dvig/backup-db.sh и запускать от пользователя deploy
set -eu
umask 077

dvig_root=${DVIG_ROOT:-/opt/dvig}
ops_dir="$dvig_root/dvig-ops"
backup_dir="$dvig_root/backups"

if [ ! -r "$ops_dir/.env" ] || [ ! -r "$ops_dir/docker-compose.yml" ]; then
    printf '%s\n' "Не найдены .env или docker-compose.yml в $ops_dir" >&2
    exit 1
fi

command -v docker >/dev/null 2>&1 || {
    printf '%s\n' 'Не установлен Docker' >&2
    exit 1
}

mkdir -p "$backup_dir"
stamp=$(date '+%Y-%m-%d_%H-%M-%S')
partial_file=$(mktemp "$backup_dir/dvig_${stamp}_XXXXXX.dump.partial")
dump_file=${partial_file%.partial}
log_file=${dump_file%.dump}.log

printf 'Начало выгрузки: %s\nЛог: %s\n' "$dump_file" "$log_file"

# Compose читает .env сам; файл не исполняется как shell-код
# Только pg_dump: entrypoint приложения и его миграции не запускаются
if docker compose --project-directory "$ops_dir" --env-file "$ops_dir/.env" \
    -f "$ops_dir/docker-compose.yml" \
    run --rm --no-deps -T --interactive=false --entrypoint python django-init -c '
import os
from psycopg.conninfo import conninfo_to_dict, make_conninfo

parameters = conninfo_to_dict(os.environ["DATABASE_URL"])
os.environ["PGPASSWORD"] = parameters.pop("password", os.environ.get("POSTGRES_PASS", ""))
os.execvp("pg_dump", [
    "pg_dump", "--dbname=" + make_conninfo(**parameters),
    "--format=custom", "--no-acl", "--verbose", "--no-password",
])
    ' >"$partial_file" 2>"$log_file"; then
    if [ "$(head -c 5 "$partial_file")" != 'PGDMP' ]; then
        printf 'Некорректный заголовок дампа. Лог: %s\nФайл: %s\n' "$log_file" "$partial_file" >&2
        exit 1
    fi
    mv "$partial_file" "$dump_file"
    printf 'Дамп готов: %s\n' "$dump_file"
    du -h "$dump_file"
else
    printf 'Выгрузка завершилась с ошибкой. Лог: %s\nНеполный файл: %s\n' "$log_file" "$partial_file" >&2
    exit 1
fi
