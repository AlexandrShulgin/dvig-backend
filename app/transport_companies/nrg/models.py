from transport_companies.base import BaseTransportCompany


class NrgCompany(BaseTransportCompany):
    def get_tracking_url(self, tracking_number: str) -> str | None:
        return f'https://nrg-tk.ru/tracking/?number={tracking_number}'

    def get_order_info(self, tracking_number: str) -> dict:
        from transport_companies.nrg.services import get_nrg_waybill_states

        return get_nrg_waybill_states(tracking_number)
