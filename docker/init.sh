#!/bin/sh
set -eu

python /app/scripts/wait_for_db.py
python manage.py migrate --noinput
# Без --clear: во время rolling-деплоя (docker rollout) старые контейнеры ещё
# обслуживают трафик и ссылаются на прежние хэшированные файлы статики.
python manage.py collectstatic --noinput
