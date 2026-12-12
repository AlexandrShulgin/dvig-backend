from .models import CarrierPickupPoint


def publish_cdek_points(queryset):
    """Публикует внешний справочник CDEK в единую модель только в одном направлении"""
    batch = []
    count = 0
    for point in queryset.select_related('cdek_city').iterator(chunk_size=500):
        batch.append(
            CarrierPickupPoint(
                carrier_code='cdek',
                external_code=point.code,
                city_id=point.cdek_city.city_id,
                name=point.name,
                address=point.address_full or point.address,
                location=point.location,
                point_type=point.pvz_type,
                work_time=point.work_time,
                work_time_list=point.work_time_list,
                work_time_exceptions=point.work_time_exception_list,
                phones=point.phones,
                is_active=point.is_active,
                is_handout=point.is_handout,
                is_reception=point.is_reception,
                weight_min=point.weight_min,
                weight_max=point.weight_max,
                last_seen_at=point.last_seen_at,
            )
        )
        if len(batch) == 500:
            _upsert_points(batch)
            count += len(batch)
            batch = []
    _upsert_points(batch)
    return count + len(batch)


def _upsert_points(points):
    if points:
        CarrierPickupPoint.objects.bulk_create(
            points,
            update_conflicts=True,
            unique_fields=('carrier_code', 'external_code'),
            update_fields=(
                'city',
                'name',
                'address',
                'location',
                'point_type',
                'work_time',
                'work_time_list',
                'work_time_exceptions',
                'phones',
                'is_active',
                'is_handout',
                'is_reception',
                'weight_min',
                'weight_max',
                'last_seen_at',
                'updated_at',
            ),
        )
