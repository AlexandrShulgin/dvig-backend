from transport_companies.base import BaseTransportCompany


class PEKCompany(BaseTransportCompany):
    def get_tracking_url(self, tracking_number: str) -> str | None:
        return f'https://pecom.ru/services-are/shipment-status/?number={tracking_number}'
