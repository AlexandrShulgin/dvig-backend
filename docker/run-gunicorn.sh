#!/bin/sh
set -eu

set -- \
  gunicorn project.wsgi:application \
  --bind 0.0.0.0:8000 \
  --workers "${GUNICORN_WORKERS:-3}" \
  --threads "${GUNICORN_THREADS:-4}" \
  --timeout "${GUNICORN_TIMEOUT:-60}" \
  --graceful-timeout "${GUNICORN_GRACEFUL_TIMEOUT:-30}" \
  --max-requests "${GUNICORN_MAX_REQUESTS:-700}" \
  --max-requests-jitter "${GUNICORN_MAX_REQUESTS_JITTER:-100}" \
  --log-level "${GUNICORN_LOG_LEVEL:-info}" \
  --access-logfile - \
  --error-logfile -

if [ "${LOG_FORMAT:-text}" = "json" ]; then
  set -- "$@" --logger-class project.gunicorn_logging.StructuredGunicornLogger
fi

if [ "${GUNICORN_RELOAD:-0}" = "1" ]; then
  set -- "$@" --reload
fi

exec "$@"
