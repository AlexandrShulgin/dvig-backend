from django.db.models import Q, Max, Min, Count
from django.shortcuts import get_object_or_404

from .models import Body, Mark, Model, Generation, Modification, Complectation
from .schemas import (
    VehicleBodySchema,
    VehicleMarkSchema,
    VehicleModelSchema,
    VehicleEngineSchema,
    VehicleGenerationSchema,
    VehicleEngineGroupSchema,
    VehicleComplectationSchema,
)

from ninja_extra import http_get, api_controller


@api_controller('vehicle', tags=['vehicle'])
class VehicleController:
    """Каталог автомобилей для выбора совместимости запчастей."""

    @staticmethod
    def _years_label(from_year: int | None, to_year: int | None, has_open_end: bool = False) -> str:
        if not from_year:
            return ''
        if has_open_end or to_year is None:
            return f'{from_year} - н.в.'
        return f'{from_year} - {to_year}'

    @staticmethod
    def _body_label(body: Body) -> str:
        if body.public_code:
            return body.public_code
        return body.body_type.full_name

    @staticmethod
    def _engine_group_label(engine) -> str:
        fuel_label = engine.get_fuel_display().lower()
        if engine.volume_l:
            return f'{engine.api_volume} {fuel_label}'
        return fuel_label or 'Двигатель'

    @staticmethod
    def _engine_label(engine) -> str:
        parts = []
        if engine.api_volume:
            parts.append(engine.api_volume)
        parts.append(engine.code)
        return ' '.join(parts)

    @http_get(path='marks', response=list[VehicleMarkSchema], summary='Получить марки автомобилей')
    def get_marks(self, is_domestic: bool | None = None):
        marks = (
            Mark.objects.filter(is_active=True, models__is_active=True)
            .annotate(count=Count('models', filter=Q(models__is_active=True), distinct=True))
            .order_by('sort_order', 'id')
            .distinct()
        )
        if is_domestic is not None:
            marks = marks.filter(is_domestic=is_domestic)

        return [
            {
                'id': mark.id,
                'drom_id': mark.drom_id,
                'name': mark.name,
                'label': mark.name,
                'slug': mark.slug,
                'is_domestic': mark.is_domestic,
                'count': mark.count,
            }
            for mark in marks
        ]

    @http_get(path='models', response=list[VehicleModelSchema], summary='Получить модели марки')
    def get_models(self, mark_id: int):
        get_object_or_404(Mark, id=mark_id, is_active=True)
        models = (
            Model.objects.filter(mark_id=mark_id, is_active=True, generations__is_active=True)
            .annotate(count=Count('generations', filter=Q(generations__is_active=True), distinct=True))
            .order_by('name')
            .distinct()
        )
        return [
            {
                'id': model.id,
                'mark_id': model.mark_id,
                'name': model.name,
                'label': model.name,
                'slug': model.slug,
                'count': model.count,
            }
            for model in models
        ]

    @http_get(path='generations', response=list[VehicleGenerationSchema], summary='Получить поколения модели')
    def get_generations(self, model_id: int):
        get_object_or_404(Model, id=model_id, is_active=True)
        generations = (
            Generation.objects.filter(model_id=model_id, is_active=True, stages__is_active=True)
            .annotate(
                from_year=Min('stages__from_year', filter=Q(stages__is_active=True)),
                to_year=Max('stages__to_year', filter=Q(stages__is_active=True, stages__to_year__isnull=False)),
                open_end_count=Count('stages', filter=Q(stages__is_active=True, stages__to_year__isnull=True)),
                count=Count('bodies', filter=Q(bodies__is_active=True), distinct=True),
            )
            .order_by('number', 'name')
            .distinct()
        )
        result = []
        for generation in generations:
            years = self._years_label(
                from_year=generation.from_year,
                to_year=generation.to_year,
                has_open_end=generation.open_end_count > 0,
            )
            label = f'{generation.name} поколение'
            if years:
                label = f'{label} ({years})'
            result.append(
                {
                    'id': generation.id,
                    'model_id': generation.model_id,
                    'name': generation.name,
                    'number': generation.number,
                    'label': label,
                    'slug': generation.slug,
                    'from_year': generation.from_year,
                    'to_year': None if generation.open_end_count else generation.to_year,
                    'years': years,
                    'count': generation.count,
                }
            )
        return result

    @http_get(path='bodies', response=list[VehicleBodySchema], summary='Получить кузова поколения')
    def get_bodies(self, generation_id: int):
        get_object_or_404(Generation, id=generation_id, is_active=True)
        bodies = (
            Body.objects.filter(
                generation_id=generation_id,
                is_active=True,
                modifications__is_active=True,
                modifications__stage__is_active=True,
            )
            .select_related('body_type')
            .annotate(count=Count('modifications', filter=Q(modifications__is_active=True), distinct=True))
            .order_by('code', 'body_type__name')
            .distinct()
        )

        result = [
            {
                'id': None,
                'label': 'Любой кузов',
                'slug': None,
                'code': None,
                'body_type': None,
                'count': bodies.count(),
                'is_any': True,
            }
        ]
        result.extend(
            {
                'id': body.id,
                'label': self._body_label(body),
                'slug': body.slug,
                'code': body.public_code or None,
                'body_type': body.body_type.full_name,
                'count': body.count,
                'is_any': False,
            }
            for body in bodies
        )
        return result

    @http_get(path='engines', response=list[VehicleEngineGroupSchema], summary='Получить двигатели поколения')
    def get_engines(self, generation_id: int, body_id: int | None = None):
        get_object_or_404(Generation, id=generation_id, is_active=True)
        if body_id:
            get_object_or_404(Body, id=body_id, generation_id=generation_id, is_active=True)

        modifications = (
            Modification.objects.filter(
                stage__generation_id=generation_id,
                is_active=True,
                stage__is_active=True,
                body__is_active=True,
                engine__is_active=True,
            )
            .select_related('engine')
            .annotate(complectation_count=Count('complectations', filter=Q(complectations__is_active=True)))
            .order_by('engine__volume_l', 'engine__fuel', 'engine__code')
        )
        if body_id:
            modifications = modifications.filter(body_id=body_id)

        groups: dict[str, dict] = {}
        engines: dict[int, dict] = {}
        for modification in modifications:
            engine = modification.engine
            group_label = self._engine_group_label(engine)
            group_key = f'{engine.volume_l or "unknown"}:{engine.fuel}'
            group = groups.setdefault(
                group_key,
                {
                    'key': group_key,
                    'label': group_label,
                    'engines': {},
                    'sort': (engine.volume_l is None, engine.volume_l or 0, engine.fuel),
                },
            )

            engine_data = engines.setdefault(
                engine.id,
                {
                    'id': engine.id,
                    'label': self._engine_label(engine),
                    'slug': engine.slug,
                    'code': engine.code,
                    'volume_l': engine.api_volume,
                    'fuel': engine.fuel,
                    'fuel_label': engine.get_fuel_display(),
                    'count': 0,
                    'modification_ids': set(),
                },
            )
            engine_data['count'] += modification.complectation_count
            engine_data['modification_ids'].add(modification.id)
            group['engines'][engine.id] = engine_data

        result = []
        for group in sorted(groups.values(), key=lambda item: item['sort']):
            group_engines = [
                VehicleEngineSchema(
                    **{
                        **engine,
                        'modification_ids': sorted(engine['modification_ids']),
                    }
                )
                for engine in sorted(group['engines'].values(), key=lambda item: item['label'])
            ]

            result.append(
                {
                    'key': group['key'],
                    'label': group['label'],
                    'count': len(group_engines),
                    'engines': group_engines,
                }
            )

        return result

    @http_get(path='complectations', response=list[VehicleComplectationSchema], summary='Получить комплектации')
    def get_complectations(
        self,
        generation_id: int,
        engine_id: int,
        body_id: int | None = None,
        include_specifications: bool = False,
    ):
        get_object_or_404(Generation, id=generation_id, is_active=True)
        complectations = Complectation.objects.filter(
            modification__stage__generation_id=generation_id,
            modification__engine_id=engine_id,
            is_active=True,
            modification__is_active=True,
            modification__stage__is_active=True,
            modification__body__is_active=True,
            modification__engine__is_active=True,
        ).select_related('modification', 'modification__body', 'modification__engine')

        if not include_specifications:
            complectations = complectations.defer('specifications')

        if body_id:
            get_object_or_404(Body, id=body_id, generation_id=generation_id, is_active=True)
            complectations = complectations.filter(modification__body_id=body_id)

        return [
            {
                'id': complectation.id,
                'drom_id': complectation.drom_id,
                'label': complectation.name or str(complectation.id),
                'slug': None,
                'count': 0,
                'modification_id': complectation.modification_id,
                'body_id': complectation.modification.body_id,
                'engine_id': complectation.modification.engine_id,
                'transmission': complectation.modification.transmission,
                'transmission_label': complectation.modification.get_transmission_display(),
                'drive': complectation.modification.drive,
                'drive_label': complectation.modification.get_drive_display(),
                'power_hp': complectation.modification.power_hp,
                'specifications': complectation.specifications if include_specifications else None,
            }
            for complectation in complectations.order_by('name', 'id')
        ]
