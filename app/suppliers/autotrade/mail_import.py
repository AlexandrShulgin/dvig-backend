from typing import Any

from django.core.exceptions import ValidationError

from core.mail_imports import MailImportETLConfig, MailImportProcessor, register_mail_import_processor

from .models import ATWarehouse


@register_mail_import_processor(slug='autotrade_excel_price_stock')
class AutoTradeExcelPriceStockMailImportProcessor(MailImportProcessor):
    """Обновляет цены и остатки AutoTrade из почтового Excel-файла"""

    warehouse_model = ATWarehouse
    warehouse_refresh_etl = 'AutoTradeWarehouseETL'

    @classmethod
    def validate_config(cls, config: dict[str, Any]) -> None:
        super().validate_config(config)
        warehouse_id = config.get('warehouse_id')
        if not isinstance(warehouse_id, int) or isinstance(warehouse_id, bool):
            raise ValidationError({'config': 'warehouse_id должен быть целым числом'})
        if not ATWarehouse.objects.filter(pk=warehouse_id, is_active=True).exists():
            raise ValidationError({'config': 'Указанный активный склад AutoTrade не найден'})

    @classmethod
    def build_etl_config(cls, *, config: dict[str, Any], file_storage_name: str) -> MailImportETLConfig:
        return MailImportETLConfig(
            slug='AutoTradeExcelPriceStockUpdateETL',
            parameters={'file_storage_name': file_storage_name, 'warehouse_id': config['warehouse_id']},
            wrapper_kwargs={'log_level': 'INFO', 'logging_extra': False},
        )
