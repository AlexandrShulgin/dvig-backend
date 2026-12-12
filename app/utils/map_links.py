from urllib.parse import quote, urlencode

from django.contrib.gis.geos import Point


def pickup_map_links(location: Point | None, *, address: str, city: str) -> dict[str, str]:
    """Строит ссылки на маршрут или поиск по адресу, когда координат нет"""

    if location is not None and not location.empty:
        longitude, latitude = location.x, location.y
        if -180 <= longitude <= 180 and -90 <= latitude <= 90:
            yandex_query = urlencode({'rtext': f'~{latitude},{longitude}'})
            google_query = urlencode({'api': 1, 'destination': f'{latitude},{longitude}'})
            return {
                'title': 'Построить маршрут',
                'yandex': f'https://yandex.ru/maps/?{yandex_query}',
                'two_gis': f'https://2gis.ru/directions/points/|{longitude},{latitude}',
                'google': f'https://www.google.com/maps/dir/?{google_query}',
            }

    address = address.strip()
    if not address:
        return {}
    query = f'{city}, {address}' if city and city.casefold() not in address.casefold() else address
    return {
        'title': 'Найти на карте',
        'yandex': f'https://yandex.ru/maps/?{urlencode({"text": query})}',
        'two_gis': f'https://2gis.ru/search/{quote(query, safe="")}',
        'google': f'https://www.google.com/maps/search/?{urlencode({"api": 1, "query": query})}',
    }
