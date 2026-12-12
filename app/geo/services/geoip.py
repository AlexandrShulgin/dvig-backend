from django.conf import settings
from django.contrib.gis import geoip2


class GeoIP2UnavailableError(RuntimeError):
    """GeoIP2 cannot be used because dependency or database is unavailable"""


def get_geoip2():
    """Return configured Django GeoIP2 reader"""

    if not geoip2.HAS_GEOIP2:
        raise GeoIP2UnavailableError('Python package geoip2 is not installed')

    geoip2_cls = getattr(geoip2, 'GeoIP2', None)
    if geoip2_cls is None:
        raise GeoIP2UnavailableError('Django GeoIP2 wrapper is unavailable')

    return geoip2_cls(
        path=settings.GEOIP_PATH,
        cache=settings.GEOIP_CACHE,
        country=settings.GEOIP_COUNTRY,
        city=settings.GEOIP_CITY,
    )


def geoip2_city(ip: str) -> dict:
    """Return MaxMind city data for an IP address"""

    return get_geoip2().city(ip)


def geoip2_country(ip: str) -> dict:
    """Return MaxMind country data for an IP address"""

    return get_geoip2().country(ip)
