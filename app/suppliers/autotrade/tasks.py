from celery import shared_task
from constance import config
from celery.utils.log import get_task_logger

from etl.locks import etl_lock
from common.locks import LockNotAcquiredError
from etl.recovery import mark_interrupted_runs
from common.models import create_or_update_by_id

from .client import AutoTradeClient
from .models import ATWarehouse


logger = get_task_logger(__name__)


def parse_autotrade_bool(value) -> bool:
    """Преобразует boolean-флаги AutoTrade без Python-ловушки bool('0') == True"""

    if isinstance(value, bool):
        return value

    if value is None:
        return False

    if isinstance(value, int | float):
        return bool(value)

    if isinstance(value, str):
        normalized_value = value.strip().lower()
        if normalized_value in {'1', 'true', 't', 'yes', 'y', 'on'}:
            return True
        if normalized_value in {'0', 'false', 'f', 'no', 'n', 'off', ''}:
            return False

    raise ValueError(f'Unsupported AutoTrade boolean value: {value!r}')


@shared_task(ignore_result=True)
def updating_warehouse():
    """Обновление доступных складов"""

    with AutoTradeClient(auth_key=config.AUTOTRADE_API_TOKEN) as client:
        logger.info('Загружаем доступные склады...')
        warehouses: dict = client.getStoragesList()
        warehouses_map = ATWarehouse.objects.get_map()

        warehouse_ids: set[int] = set()

        for warehouse_data in warehouses.values():
            warehouse_id: int = int(warehouse_data['id'])
            warehouse_name: str = warehouse_data['name']
            warehouse_legend: str = warehouse_data['legend']
            warehouse_for_stocks: bool = parse_autotrade_bool(warehouse_data['for_stocks'])
            warehouse_for_realization: bool = parse_autotrade_bool(warehouse_data['for_realization'])
            warehouse_for_delivery: bool = parse_autotrade_bool(warehouse_data['for_delivery'])

            warehouse_ids.add(warehouse_id)

            create_or_update_by_id(
                objects_map=warehouses_map,
                model_cls=ATWarehouse,
                object_id=warehouse_id,
                data={
                    'name': warehouse_name,
                    'legend': warehouse_legend,
                    'for_stocks': warehouse_for_stocks,
                    'for_realization': warehouse_for_realization,
                    'for_delivery': warehouse_for_delivery,
                    'is_active': True,
                },
            )

        deactivated_count: int = (
            ATWarehouse.objects.filter(is_active=True).exclude(id__in=warehouse_ids).update(is_active=False)
        )
        if deactivated_count:
            logger.info('Деактивировано отсутствующих складов AutoTrade: %s', deactivated_count)


@shared_task(ignore_result=True)
def update_availability_from_api():
    """Обновляет цены и остатки AutoTrade из API"""

    from .etl import AutoTradeAvailabilityUpdateETL

    try:
        with etl_lock(AutoTradeAvailabilityUpdateETL.concurrency_key):
            mark_interrupted_runs(AutoTradeAvailabilityUpdateETL.concurrency_key)
            AutoTradeAvailabilityUpdateETL().start()
    except LockNotAcquiredError:
        logger.warning('Другой AutoTrade ETL уже выполняется, обновление цен и остатков пропущено')
