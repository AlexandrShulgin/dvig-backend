from typing import Any

from django.core.exceptions import ValidationError

from core.mail_imports import MailImportETLConfig, MailImportProcessor, register_mail_import_processor

from .models import RSWarehouse


@register_mail_import_processor(slug='rossko_excel')
class RosskoExcelMailImportProcessor(MailImportProcessor):
    """Подготавливает почтовый Excel-файл Rossko к запуску ETL"""

    warehouse_model = RSWarehouse
    warehouse_refresh_etl = 'RosskoWarehouseETL'

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> None:
        """Проверяет типы и активность склада заранее, чтобы письмо не запустило ETL с неверной привязкой"""

        super().validate_config(config)
        warehouse_id = config.get('warehouse_id')
        if not isinstance(warehouse_id, int) or isinstance(warehouse_id, bool):
            raise ValidationError({'config': 'warehouse_id должен быть целым числом'})
        if not RSWarehouse.objects.filter(pk=warehouse_id, is_active=True).exists():
            raise ValidationError({'config': 'Указанный активный склад Rossko не найден'})
        if 'load_api_details' in config and not isinstance(config['load_api_details'], bool):
            raise ValidationError({'config': 'load_api_details должен быть boolean'})

    @classmethod
    def build_etl_config(cls, *, config: dict[str, Any], file_storage_name: str) -> MailImportETLConfig:
        """Добавляет Rossko-параметры к приватному файлу, сохраняя общий intake независимым от доменной модели"""

        return MailImportETLConfig(
            slug='RosskoExcelETL',
            parameters={
                'file_storage_name': file_storage_name,
                'load_api_details': config.get('load_api_details', False),
                'warehouse_id': config['warehouse_id'],
            },
            wrapper_kwargs={
                'log_level': 'INFO',
                'logging_extra': False,
            },
        )
