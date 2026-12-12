from typing import Any

from django.core.exceptions import ValidationError

from core.mail_imports import MailImportETLConfig, MailImportProcessor, register_mail_import_processor

from .models import SMWarehouse


@register_mail_import_processor(slug='shatem_csv_zip')
class ShateMPriceMailImportProcessor(MailImportProcessor):
    """Загружает полный прайс-лист Шате-М из почтового CSV или ZIP"""

    warehouse_model = SMWarehouse
    warehouse_refresh_etl = 'ShateMWarehouseETL'

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> None:
        super().validate_config(config)
        warehouse_id = config.get('warehouse_id')
        if not isinstance(warehouse_id, int) or isinstance(warehouse_id, bool):
            raise ValidationError({'config': 'warehouse_id должен быть целым числом'})
        if not SMWarehouse.objects.filter(pk=warehouse_id, is_active=True).exists():
            raise ValidationError({'config': 'Указанный активный склад Шате-М не найден'})

    @classmethod
    def build_etl_config(cls, *, config: dict[str, Any], file_storage_name: str) -> MailImportETLConfig:
        return MailImportETLConfig(
            slug='ShateMPriceETL',
            parameters={'file_storage_name': file_storage_name, 'warehouse_id': config['warehouse_id']},
            wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
        )
