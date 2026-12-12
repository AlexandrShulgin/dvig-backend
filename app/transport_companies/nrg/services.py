from httpx import get


NRG_WAYBILL_STATES_URL = 'https://nrg-tk.pro/rest/waybills/states'


def get_nrg_waybill_states(tracking_number: str) -> dict:
    """Получает состояние накладной ТК «Энергия»"""

    response = get(NRG_WAYBILL_STATES_URL, params={'documentNumber': tracking_number}, timeout=30)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError('ТК «Энергия» вернула некорректный ответ')
    return data
