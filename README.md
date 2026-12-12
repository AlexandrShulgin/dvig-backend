# ДВИГ — Django-бэкенд

Серверное приложение витрины автозапчастей. Оно связывает каталог с предложениями поставщиков, складскими остатками, автомобилями, корзиной и заказами. Покупатели используют API витрины, операторы работают через Django Admin, а импорт и обработка данных выполняются фоновыми задачами.

[Репозиторий витрины](https://github.com/AlexandrShulgin/dvig-storefront) · [Демо витрины](https://dvig.chenneldps.workers.dev/)

## Как устроен проект

| Область | Стек |
| --- | --- |
| API и администрирование | Python 3.14, Django 6, Django Ninja, Django Unfold |
| Данные и география | PostgreSQL, PostGIS, Redis, OpenSearch |
| Задачи и импорт | Celery, Celery Beat, ETL с журналом запусков |
| Реальное время | Django Channels, Redis, ASGI / WebSocket |
| Файлы и развёртывание | S3-совместимое хранилище, Docker, uv |
| Проверки | Django TestCase, pytest, Ruff, Locust |

- `app/catalog`, `app/vehicle`, `app/geo` — запчасти, совместимость и города.
- `app/suppliers`, `app/etl` — загрузка предложений и запуск обработок из админки.
- `app/order`, `app/fulfillment`, `app/pickup` — заказы, доставка и пункты выдачи.
- `app/chat` — история диалогов и события WebSocket.
- `app/project` — настройки, URL, ASGI, Celery и хранилища.

Демо по ссылке использует отдельный Cloudflare Worker API с D1. Этот репозиторий показывает Django-реализацию с PostgreSQL и интеграциями.

## Локальный запуск

Для штатного запуска нужен Docker-стек из соседнего `dvig-ops`. Он передаёт настройки Django, поднимает PostgreSQL с PostGIS, Redis и S3-совместимое хранилище. OpenSearch используется для поисковых сценариев.

```bash
cd ../dvig-ops
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
```

После старта можно использовать `https://dvig.test/admin/` и проверку доступности `https://dvig.test/api/health/live`. Из корня бэкенда запустите `just run check` для проверки настроек и `just test tests.etl tests.suppliers.autotrade` для выборочных тестов. При работе без Docker зависимости устанавливаются через `uv sync --frozen`, а значения окружения задаются для собственных сервисов.

Подробнее о потоке данных и проверках в [архитектуре](ARCHITECTURE.md), [ETL](app/etl/README.md), [чатах](app/chat/README.md) и [нагрузочных сценариях](loadtests/README.md).
