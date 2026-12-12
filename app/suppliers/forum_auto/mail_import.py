from typing import Any

from django.core.exceptions import ValidationError

from core.mail_imports import MailImportETLConfig, MailImportProcessor, register_mail_import_processor

from .models import FAWarehouse


@register_mail_import_processor(slug='forum_auto_excel')
class ForumAutoExcelMailImportProcessor(MailImportProcessor):
    """Загружает полный прайс-лист ForumAuto из почтового Excel-файла"""

    warehouse_model = FAWarehouse

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> None:
        super().validate_config(config)
        warehouse_id = config.get('warehouse_id')
        if not isinstance(warehouse_id, int) or isinstance(warehouse_id, bool):
            raise ValidationError({'config': 'warehouse_id должен быть целым числом'})
        if not FAWarehouse.objects.filter(pk=warehouse_id, is_active=True).exists():
            raise ValidationError({'config': 'Указанный активный склад ForumAuto не найден'})

    @classmethod
    def build_etl_config(cls, *, config: dict[str, Any], file_storage_name: str) -> MailImportETLConfig:
        return MailImportETLConfig(
            slug='ForumAutoExcelETL',
            parameters={'file_storage_name': file_storage_name, 'warehouse_id': config['warehouse_id']},
            wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
        )
