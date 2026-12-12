# Тесты

Структура повторяет `app/`: например, `tests/seller/`, `tests/suppliers/rossko/`.
Прежние файлы `tests.py` называются `test_app.py`; отдельные `test_*.py` сохранили имена.
В `tests/loadtests/` находятся проверки сценариев из `loadtests/`.

Из корня репозитория:

```powershell
just test
just test tests.seller
just test tests.order tests.catalog
just test tests.order.test_app.OrderTests
```

Внутри dev-контейнера:

```bash
python manage.py test
python manage.py test tests.seller
pytest /tests
```

По умолчанию Django runner обнаруживает весь пакет `tests`.
Метки приложений для запуска тестов имеют префикс `tests.`.
При запуске вне Docker установите группу зависимостей `test` и настройте окружение Django:

```bash
uv run --group test python app/manage.py test
uv run --group test pytest
uv run --group loadtest python -m unittest tests.loadtests.test_scenarios
```

Импорты рабочего кода абсолютные (`from seller.models import Seller`).
Общие тестовые классы импортируются из нового пакета
(`from tests.order.test_app import OrderTestBase`).
Не добавляйте копии тестов в `app/`: это создаёт двойной запуск.

Docker dev-образ содержит тесты; локальный compose из `dvig-ops` монтирует
`tests/`, `loadtests/` и `pyproject.toml` отдельно от `app/`.
После обновления compose пересоздайте существующий `django-web`, если запускаете
проверки через `exec`; `just test` создаёт новый контейнер с актуальными mounts.
