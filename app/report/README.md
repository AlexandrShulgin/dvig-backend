# Отчеты

Приложение `report` отвечает за формирование Excel-отчетов в фоне через Celery. Пользователь запускает отчет из админки, выбирает фильтры, а результат сохраняется как `.xlsx` в приватном storage.

## Основные сущности

`Report` - запись одного запуска отчета. Хранит название wrapper-класса, статус, пользователя `requested_by`, параметры запуска, Celery task id и ссылку на итоговый файл.

`ReportWrapper` - базовый класс отчета. Дочерний класс описывает права, фильтры и метод `build_workbook`.

`ReportParameter` - описание поля формы запуска. По умолчанию каждый отчет уже получает `start_date` и `end_date`.

## Регистрация отчета

Отчеты регистрируются через `@register_report`. Registry автодискаверит модуль `reports.py` в приложениях и пакет `report.reports`.

```python
from openpyxl import Workbook

from report.wrapper import ReportWrapper
from report.registry import register_report


@register_report
class OrdersReport(ReportWrapper):
    """Отчет по заказам"""

    permission_required = 'report.add_report'

    def build_workbook(self, *, requested_by, start_date, end_date):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(['Пользователь', requested_by.get_username()])
        sheet.append(['Период', f'{start_date} - {end_date}'])
        return workbook
```

## Параметры

Фильтры задаются через `input_parameters`:

```python
from django import forms

from report.wrapper import ReportParameter

input_parameters = (
    ReportParameter(
        name='seller',
        field_class=forms.ChoiceField,
        label='Продавец',
        choices=(('all', 'Все'), ('dvig-msk', 'DVIG Москва')),
        initial='all',
    ),
)
```

Параметры Celery должны быть JSON-safe. Даты сериализуются базовым wrapper в ISO-строки и восстанавливаются внутри worker.

## Пользователь запуска

`requested_by` не является полем формы. Он автоматически берется из request и передается в `build_workbook`.

Используй `requested_by` для ограничения данных отчета:

- superuser может видеть платформенные данные
- продавец или сотрудник должен видеть только свои магазины, заказы и остатки
- скрытие кнопок в UI не заменяет серверную фильтрацию queryset

## Результат

`build_workbook` должен вернуть `openpyxl.Workbook`, `bytes` или `bytearray` Excel-файла. Базовый wrapper сам сохранит файл в `storages['private']` и обновит `Report.result_file`.

## Пример

`report.reports.DemoOrdersExcelReport` - демонстрационный отчет с фейковыми заказами, сводкой и графиками. Он нужен как шаблон для будущих отчетов и не должен использоваться как бизнес-источник данных.

## Права

`permission_required` может быть строкой или tuple строк. Если право не задано, запуск доступен только superuser.

История отчетов для non-superuser ограничена его собственными `requested_by` запусками.
