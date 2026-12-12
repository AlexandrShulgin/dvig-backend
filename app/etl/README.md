# ETL

Приложение `etl` отвечает за запуск ETL-процессов из кода и админки. Процесс ставится в Celery, шаги логируются в `ETLStep`, а история запусков хранится в `ETL`.

## Основные сущности

`ETL` - запись одного запуска. Хранит название wrapper-класса, описание, статус, количество шагов, пользователя `queued_by`, параметры запуска и Celery task id.

`ETLStep` - запись шага ETL. Хранит название этапа, функцию, статус, прогресс, лог, размер данных и количество обработанных строк.

`ETLWrapper` - базовый класс ETL. Дочерние классы описывают шаги через `@flow` и запускают процесс через `start`.

`ETLParameter` - описание поля формы запуска из админки.

## Регистрация ETL

ETL для запуска из админки регистрируются через `@register_etl`. Registry автодискаверит `etl.py` в установленных Django-приложениях.

```python
from etl.wrapper import flow, ETLWrapper
from etl.registry import register_etl


@register_etl
class ProductsETL(ETLWrapper):
    """Обновление товаров"""

    @flow(1)
    def load(self, items):
        """Загрузка данных"""

        return []

    def start(self):
        return self.run()
```

## Параметры запуска

Поля формы задаются через `input_parameters`.

```python
from django import forms

from etl.wrapper import ETLParameter

input_parameters = (
    ETLParameter(name='warehouse_id', field_class=forms.IntegerField, label='Склад'),
)
```

Для Celery параметры должны быть JSON-safe. Если в форму передается файл, сохрани его в private storage в `serialize_run_parameters` и передай worker только имя файла.

## Права

`permission_required` задает права на запуск конкретного ETL:

```python
class ProductsETL(ETLWrapper):
    """Обновление товаров"""

    permission_required = 'etl.add_etl'
```

Если `permission_required` не задан, запуск доступен только superuser. UI-проверки в админке дублируются серверными проверками на форме запуска, repeat и cancel.

## Админка

Админка ETL поддерживает:

- список зарегистрированных ETL
- форму запуска
- историю запусков
- repeat завершенного запуска с сохраненными параметрами
- cancel через Celery revoke
- просмотр шагов, прогресса и логов

Автообновление страницы выключено. Пользователь обновляет страницу вручную.

## Инварианты

- ETL-класс должен иметь docstring
- каждый `@flow`-метод должен иметь docstring
- номера шагов должны идти подряд с `1`
- ETL из админки не выполняется синхронно
- параметры repeat должны быть достаточны для нового запуска
- отмена через Celery revoke не гарантирует откат частично примененных изменений
