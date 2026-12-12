set shell := ["powershell.exe", "-NoLogo", "-Command"] # For Windows

set dotenv-load

compose_file := "../dvig-ops/docker-compose.yml"
compose_target_file := "../dvig-ops/docker-compose.local.yml"

loadtest_compose_file := "loadtests/docker-compose.yml"

pc:
    pre-commit run --all-files

up:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} up -d --force-recreate

down:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} down

build:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} build

buildup:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} build
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} up -d --force-recreate

py +args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec django-web python {{ args }}

shell:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec django-web python manage.py shell_plus

dbshell:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec django-web python manage.py dbshell

collectstatic:
    cmd /c 'docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec -T django-web python manage.py collectstatic --clear --no-input

dbrestore file:
    cmd /c 'docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec -T django-web python manage.py dbshell < "{{ file }}"'

dbrestore-clean file:
    "DROP SCHEMA public CASCADE; CREATE SCHEMA public;" | docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec -T django-web python manage.py dbshell
    cmd /c 'docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec -T django-web python manage.py dbshell < "{{ file }}"'

idbrestore-clean file:
    "DROP SCHEMA public CASCADE; CREATE SCHEMA public;" | docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py dbshell
    cmd /c 'docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py dbshell < "{{ file }}"'

idbreset:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec -T postgres sh -ec 'dropdb --if-exists --force --maintenance-db=postgres --username="$POSTGRES_USER" -- "$POSTGRES_DB" && createdb --maintenance-db=postgres --username="$POSTGRES_USER" -- "$POSTGRES_DB"'

idbrestore-dump file jobs="2":
    $dumpFile = (Resolve-Path -LiteralPath '{{ file }}' -ErrorAction Stop).Path; docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm --no-deps -T --interactive=false --volume "${dumpFile}:/backup.dump:ro" --volume "${PWD}/scripts/restore-db.sh:/restore-db.sh:ro" --entrypoint sh postgres /restore-db.sh {{ jobs }}

exec +args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec {{ args }}

run +args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec django-web python manage.py {{ args }}

irun +args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py {{ args }}

test *args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py test {{ args }}

check:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py check

# Локальный набор проверок
verify:
    uv run --frozen --group lint pre-commit run --all-files
    uv run --frozen --group loadtest python -m unittest tests.loadtests.test_scenarios
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec -T django-web python manage.py check
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec -T django-web python manage.py makemigrations --check --dry-run
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm -T django-init python manage.py test --noinput

# Запускать сначала loadtest-up, потом через loadtest 20 4 5m warm 10000
loadtest-up:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} -f {{ loadtest_compose_file }} up -d --force-recreate django-web

loadtest users="20" spawn_rate="4" duration="10m" cache_mode="warm" max_p95="1000" host="https://dvig.test" *args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} exec -T django-web python manage.py shell -c "import sys; from django.conf import settings; sys.exit(0 if settings.LOAD_TEST_MODE else 'LOAD_TEST_MODE is disabled in django-web')"
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'; $result = "loadtests/results/{{ cache_mode }}-{{ users }}u-$stamp"; New-Item -ItemType Directory -Force -Path 'loadtests/results' | Out-Null; $env:LOADTEST_CACHE_MODE = '{{ cache_mode }}'; $env:LOADTEST_MAX_P95_MS = '{{ max_p95 }}'; uv run --group loadtest python loadtests/run_locust.py -f loadtests/locustfile.py --host '{{ host }}' --headless -u {{ users }} -r {{ spawn_rate }} -t '{{ duration }}' --stop-timeout 5s --csv $result --html "$result.html" {{ args }}

migrate *args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py migrate {{ args }}

makemigrations *args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py makemigrations {{ args }}

makemessages locale="ru" *args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init sh /app/scripts/makemessages.sh "{{ locale }}" {{ args }}

compilemessages locale="ru" *args:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py compilemessages --locale {{ locale }} {{ args }}

create_fixtures output="/app/project/fixtures/all-data.json.gz":
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py dumpdata \
      --exclude site \
      --exclude orbit \
      --exclude etl \
      --exclude dj_urls_panel \
      --exclude dj_redis_panel \
      --exclude dj_cache_panel \
      --exclude dj_celery_panel \
      --exclude dj_signals_panel \
      --exclude dj_control_room \
      --natural-foreign --natural-primary --indent 2 --output "{{ output }}"

load_fixtures:
    docker compose -f {{ compose_file }} -f {{ compose_target_file }} run --rm django-init python manage.py loaddata \
      /app/project/fixtures/all-data.json.gz
