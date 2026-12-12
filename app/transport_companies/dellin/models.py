from transport_companies.base import BaseTransportCompany


class DellinCompany(BaseTransportCompany):
    def get_tracking_url(self, tracking_number: str) -> str | None:
        return f'https://www.dellin.ru/tracker/?number={tracking_number}'

    def get_order_info(self, tracking_number: str) -> dict:
        from transport_companies.dellin.services import get_dellin_order_statuses

        return get_dellin_order_statuses(tracking_number)
