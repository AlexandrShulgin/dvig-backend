from django.contrib.gis.geos import Point

from geo.models import City, Region, Country, District


def warehouse_test_city():
    country, _ = Country.objects.get_or_create(iso_code='XT', defaults={'name': 'Тестовая страна'})
    district, _ = District.objects.get_or_create(name='Тестовый округ складов')
    region, _ = Region.objects.get_or_create(
        iso_code='XT-WHS', defaults={'name': 'Тестовый регион складов', 'country': country, 'district': district}
    )
    city, _ = City.objects.get_or_create(
        region=region, name='Тестовый город складов', defaults={'location': Point(60, 56, srid=4326)}
    )
    return city
