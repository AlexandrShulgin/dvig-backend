from typing import Any

import logging

from re import match, split, search, findall, IGNORECASE
from decimal import Decimal, InvalidOperation
from hashlib import sha1
from pathlib import Path
from collections import Counter
from dataclasses import field, dataclass

from django.db import models, transaction
from django.core.management.base import BaseCommand, CommandError

import ijson

from tqdm import tqdm
from slugify import slugify

from vehicle.models import (
    Body,
    Mark,
    Model,
    Engine,
    Region,
    BodyType,
    Generation,
    Modification,
    BodyCodeAlias,
    Complectation,
    FuelTypeChoices,
    GenerationStage,
    DriveTypeChoices,
    GenerationFamilyCode,
    TransmissionTypeChoices,
)
from vehicle.services.body_codes import normalize_body_code


logger = logging.getLogger(__name__)


ROMAN_GENERATION_NUMBERS = {
    1: 'I',
    2: 'II',
    3: 'III',
    4: 'IV',
    5: 'V',
    6: 'VI',
    7: 'VII',
    8: 'VIII',
    9: 'IX',
    10: 'X',
    11: 'XI',
    12: 'XII',
    13: 'XIII',
    14: 'XIV',
    15: 'XV',
}

DOMESTIC_MARK_NAMES = {
    'Ambertruck',
    'Aurus',
    'Evolute',
    'GAZ',
    'Lada',
    'Moskvich',
    'Sollers',
    'UAZ',
    'ГАЗ',
    'ЗИЛ',
    'ИЖ',
    'Лада',
    'Москвич',
    'УАЗ',
}


@dataclass
class SeenIds:
    models: set[int] = field(default_factory=set)
    generations: set[int] = field(default_factory=set)
    stages: set[int] = field(default_factory=set)
    family_codes: set[int] = field(default_factory=set)
    bodies: set[int] = field(default_factory=set)
    body_code_aliases: set[int] = field(default_factory=set)
    modifications: set[int] = field(default_factory=set)
    complectations: set[int] = field(default_factory=set)


class Command(BaseCommand):
    help = 'Импорт автомобилей из JSON-выгрузки Drom'

    def add_arguments(self, parser):
        parser.add_argument('directory', type=str, help='Папка с JSON-файлами марок Drom')
        parser.add_argument(
            '--no-deactivate',
            action='store_true',
            help='Не деактивировать записи импортированных марок, отсутствующие в текущих JSON',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Разобрать файлы и выполнить импорт внутри rollback-транзакции без сохранения изменений',
        )

    @staticmethod
    def normalize_mark_name(name: str) -> str:
        replacements = {
            'Соллерс': 'Sollers',
            'Амбертрак': 'Ambertruck',
        }
        return replacements.get(str(name).strip(), str(name).strip())

    @staticmethod
    def normalize_spaces(value: Any) -> str:
        return ' '.join(str(value or '').split())

    @staticmethod
    def truncate(value: Any, max_length: int) -> str:
        return str(value or '').strip()[:max_length]

    @staticmethod
    def build_slug(value: Any, fallback: str = 'item', max_length: int = 64) -> str:
        slug = slugify(str(value or '')) or fallback
        return slug[:max_length]

    def build_unique_slug(
        self,
        model_class: type[models.Model],
        value: Any,
        *,
        lookup: dict[str, Any] | None = None,
        scope: dict[str, Any] | None = None,
        fallback: str = 'item',
        max_length: int = 64,
    ) -> str:
        base_slug = self.build_slug(value=value, fallback=fallback, max_length=max_length)
        existing_obj = model_class.objects.filter(**lookup).first() if lookup else None

        def slug_exists(slug: str) -> bool:
            queryset = model_class.objects.filter(slug=slug)
            if scope:
                queryset = queryset.filter(**scope)
            if existing_obj:
                queryset = queryset.exclude(pk=existing_obj.pk)
            return queryset.exists()

        if not slug_exists(base_slug):
            return base_slug

        digest = sha1(str(value or '').encode()).hexdigest()[:8]
        prefix_length = max_length - len(digest) - 1
        prefix = base_slug[:prefix_length].rstrip('-') or fallback[:prefix_length] or 'item'
        candidate = f'{prefix}-{digest}'[:max_length]
        if not slug_exists(candidate):
            return candidate

        for index in range(2, 100):
            suffix = f'{digest}-{index}'
            prefix_length = max_length - len(suffix) - 1
            prefix = base_slug[:prefix_length].rstrip('-') or fallback[:prefix_length] or 'item'
            candidate = f'{prefix}-{suffix}'[:max_length]
            if not slug_exists(candidate):
                return candidate

        raise ValueError(f'Не удалось построить уникальный slug для {model_class.__name__}: {value}')

    @staticmethod
    def generation_name(number: int) -> str:
        return ROMAN_GENERATION_NUMBERS.get(number, str(number))

    @staticmethod
    def parse_info(info_str: str) -> tuple[int, bool, int, str]:
        """Возвращает номер поколения, признак рестайлинга, номер рестайлинга и название периода."""

        info = str(info_str or '1 поколение')
        number_match = match(pattern=r'\s*(\d+)', string=info)
        number = int(number_match.group(1)) if number_match else 1

        lower_info = info.lower()
        is_restyling = 'рестайлинг' in lower_info
        if not is_restyling:
            return number, False, 0, 'Дорестайлинг'

        restyling_match = search(pattern=r'(\d+)\s*-\s*й\s+рестайлинг', string=lower_info)
        restyling_number = int(restyling_match.group(1)) if restyling_match else 1
        name = 'Рестайлинг' if restyling_number == 1 else f'{restyling_number}-й рестайлинг'
        return number, True, restyling_number, name

    @staticmethod
    def parse_title(title: str) -> tuple[str, str, list[str]]:
        """Возвращает заголовок модели, период выпуска и family codes из скобок."""

        lines = [line.strip() for line in str(title or '').replace('\r', '').split('\n') if line.strip()]
        headline = lines[0] if lines else ''
        period = lines[1] if len(lines) > 1 else ''

        codes: list[str] = []
        for raw_code in findall(pattern=r'\(([^()]{1,128})\)', string=headline):
            for code in split(pattern=r'[,;/]', string=raw_code):
                normalize_code: str = Command.normalize_spaces(code)
                if normalize_code and normalize_code not in codes:
                    codes.append(normalize_code)

        return headline, period, codes

    @staticmethod
    def parse_years(period_str: str) -> tuple[int, int | None]:
        """Парсит период Drom вроде 04.2010 - 10.2015 в годы выпуска."""

        parts = [part.strip() for part in str(period_str or '').split(' - ')]
        from_years = findall(pattern=r'\d{4}', string=parts[0] if parts else '')
        if not from_years:
            raise ValueError(f'Не найден год начала выпуска: {period_str}')

        to_part = parts[1] if len(parts) > 1 else ''
        to_years = findall(pattern=r'\d{4}', string=to_part)
        to_year = int(to_years[-1]) if to_years and 'н.в' not in to_part.lower() else None
        return int(from_years[-1]), to_year

    @staticmethod
    def parse_body_type(body_type_name: str) -> tuple[str, int | None]:
        """Парсит тип кузова и количество дверей из строки Drom."""

        body_type_name = Command.normalize_spaces(body_type_name).replace(', Гибрид', '')
        matched = search(pattern=r'\s+(\d+)\s+дв\.$', string=body_type_name)
        if matched:
            return body_type_name[: matched.start()].strip(), int(matched.group(1))
        return body_type_name.strip(), None

    @staticmethod
    def split_codes(value: Any) -> list[str]:
        codes = [Command.normalize_spaces(part) for part in split(pattern=r'[,;/]', string=str(value or ''))]
        return [code for code in codes if code]

    @staticmethod
    def parse_drom_id_from_url(url: str) -> int | None:
        matched = search(pattern=r'/(\d+)/?$', string=str(url or '').strip())
        return int(matched.group(1)) if matched else None

    @staticmethod
    def parse_volume_l(value: Any) -> Decimal | None:
        matched = search(pattern=r'\d+', string=str(value or ''))
        if not matched:
            return None

        try:
            return (Decimal(matched.group(0)) / Decimal(1000)).quantize(Decimal('0.01'))
        except InvalidOperation:
            return None

    @staticmethod
    def parse_power_hp(value: Any) -> int | None:
        matched = search(pattern=r'\d+', string=str(value or ''))
        return int(matched.group(0)) if matched else None

    @staticmethod
    def normalize_fuel(value: Any) -> FuelTypeChoices:
        value = str(value or '').lower()
        if 'электр' in value:
            return FuelTypeChoices.ELECTRIC
        if 'гибрид' in value:
            return FuelTypeChoices.HYBRID
        if 'дизел' in value:
            return FuelTypeChoices.DIESEL
        if 'газ' in value:
            return FuelTypeChoices.LPG
        if 'бенз' in value:
            return FuelTypeChoices.GASOLINE
        return FuelTypeChoices.UNKNOWN

    @staticmethod
    def parse_transmission(value: Any) -> tuple[TransmissionTypeChoices, int | None]:
        value = Command.normalize_spaces(value)
        lower_value = value.lower()
        if 'мкпп' in lower_value:
            transmission = TransmissionTypeChoices.MANUAL
        elif 'акпп' in lower_value:
            transmission = TransmissionTypeChoices.AUTOMATIC
        elif 'ркпп' in lower_value:
            transmission = TransmissionTypeChoices.ROBOT
        elif 'вариатор' in lower_value:
            transmission = TransmissionTypeChoices.VARIATOR
        elif 'редуктор' in lower_value:
            transmission = TransmissionTypeChoices.REDUCTION
        else:
            transmission = TransmissionTypeChoices.UNKNOWN

        steps_match = search(pattern=r'\d+', string=value)
        return transmission, int(steps_match.group(0)) if steps_match else None

    @staticmethod
    def normalize_drive(value: Any) -> DriveTypeChoices:
        lower_value = str(value or '').lower()
        if 'полн' in lower_value or '4wd' in lower_value or 'awd' in lower_value:
            return DriveTypeChoices.AWD
        if 'перед' in lower_value:
            return DriveTypeChoices.FRONT
        if 'зад' in lower_value:
            return DriveTypeChoices.REAR
        return DriveTypeChoices.UNKNOWN

    @staticmethod
    def get_spec_value(specifications: dict, names: str | tuple[str, ...]) -> str:
        names = (names,) if isinstance(names, str) else names
        for group_items in (specifications or {}).values():
            if not isinstance(group_items, list):
                continue
            for item in group_items:
                if not isinstance(item, dict):
                    continue
                if item.get('name') in names:
                    return Command.normalize_spaces(item.get('value'))
        return ''

    @staticmethod
    def synthetic_engine_code(*, fuel: FuelTypeChoices, complectation_name: str, generation_id: int | None) -> str:
        battery_match = search(pattern=r'(\d+(?:[,.]\d+)?)\s*kwh', string=complectation_name or '', flags=IGNORECASE)
        if battery_match and fuel == FuelTypeChoices.ELECTRIC:
            battery = battery_match.group(1).replace(',', '.')
            return f'EV-{battery}KWH'[:64]

        prefix = 'EV' if fuel == FuelTypeChoices.ELECTRIC else 'POWERUNIT'
        digest = sha1(f'{generation_id}:{fuel}:{complectation_name}'.encode()).hexdigest()[:10]
        return f'{prefix}-{digest}'[:64]

    @staticmethod
    def synthetic_body_code(
        *,
        generation_id: int | None,
        body_type: BodyType,
        family_code_id: int | None,
    ) -> str:
        digest = sha1(f'{generation_id}:{body_type.id}:{family_code_id}:{body_type.full_name}'.encode()).hexdigest()[:8]
        body_type_slug = Command.build_slug(body_type.full_name, fallback='body', max_length=42)
        return f'unknown-{body_type_slug}-{digest}'[:64]

    @staticmethod
    def _snapshot_import_state(counters: Counter, seen: SeenIds) -> tuple[Counter, SeenIds]:
        return counters.copy(), SeenIds(
            models=set(seen.models),
            generations=set(seen.generations),
            stages=set(seen.stages),
            family_codes=set(seen.family_codes),
            bodies=set(seen.bodies),
            body_code_aliases=set(seen.body_code_aliases),
            modifications=set(seen.modifications),
            complectations=set(seen.complectations),
        )

    @staticmethod
    def _restore_import_state(counters: Counter, seen: SeenIds, snapshot: tuple[Counter, SeenIds]):
        counters_snapshot, seen_snapshot = snapshot
        counters.clear()
        counters.update(counters_snapshot)

        seen.models = seen_snapshot.models
        seen.generations = seen_snapshot.generations
        seen.stages = seen_snapshot.stages
        seen.family_codes = seen_snapshot.family_codes
        seen.bodies = seen_snapshot.bodies
        seen.body_code_aliases = seen_snapshot.body_code_aliases
        seen.modifications = seen_snapshot.modifications
        seen.complectations = seen_snapshot.complectations

    @staticmethod
    def _read_mark_header(file_path: Path) -> dict[str, Any]:
        header: dict[str, Any] = {}
        current_key: str | None = None

        with file_path.open('rb') as file:
            for prefix, event, value in ijson.parse(file, use_float=True):
                if prefix == '' and event == 'map_key':
                    if value == 'models':
                        break
                    current_key = value
                    continue

                if current_key and prefix == current_key:
                    if event in {'string', 'number', 'boolean', 'null'}:
                        header[current_key] = value
                    current_key = None

        return header

    @staticmethod
    def _iter_models(file_path: Path):
        with file_path.open('rb') as file:
            yield from ijson.items(file, 'models.item', use_float=True)

    def _save_changes(self, obj: models.Model, defaults: dict[str, Any], counters: Counter, entity: str):
        changed_fields = []
        was_inactive = not getattr(obj, 'is_active', True)

        for field_name, value in defaults.items():
            if getattr(obj, field_name) != value:
                setattr(obj, field_name, value)
                changed_fields.append(field_name)

        if changed_fields:
            if hasattr(obj, 'updated_at') and 'updated_at' not in changed_fields:
                changed_fields.append('updated_at')
            obj.save(update_fields=changed_fields)
            counters['updated'] += 1
            counters[f'{entity}_updated'] += 1

        if was_inactive and getattr(obj, 'is_active', True):
            counters['reactivated'] += 1
            counters[f'{entity}_reactivated'] += 1

    def _upsert(
        self,
        model_class: type[models.Model],
        *,
        lookup: dict[str, Any],
        defaults: dict[str, Any],
        counters: Counter,
        entity: str,
    ):
        obj = model_class.objects.filter(**lookup).first()
        if obj:
            self._save_changes(obj=obj, defaults=defaults, counters=counters, entity=entity)
            return obj, False

        obj = model_class.objects.create(**{**lookup, **defaults})
        counters['created'] += 1
        counters[f'{entity}_created'] += 1
        return obj, True

    def _upsert_mark(self, mark_data: dict[str, Any], counters: Counter) -> Mark:
        drom_id = mark_data.get('id')
        name = self.normalize_mark_name(mark_data.get('name'))
        source_url = self.truncate(mark_data.get('url'), 255)

        mark = Mark.objects.filter(drom_id=drom_id).first() if drom_id else None
        if not mark:
            mark = Mark.objects.filter(name=name).first()

        defaults = {
            'drom_id': drom_id,
            'source_url': source_url,
            'name': name,
            'slug': self.build_unique_slug(Mark, name, lookup={'pk': mark.pk} if mark else {'name': name}),
            'is_domestic': mark.is_domestic if mark else name in DOMESTIC_MARK_NAMES,
            'is_active': True,
        }
        if mark:
            self._save_changes(obj=mark, defaults=defaults, counters=counters, entity='marks')
            return mark

        mark, _ = self._upsert(Mark, lookup={'name': name}, defaults=defaults, counters=counters, entity='marks')
        return mark

    def _upsert_region(self, generation_data: dict[str, Any], counters: Counter) -> Region:
        code = self.truncate(generation_data.get('groupSlug') or 'unknown', 32)
        name = self.truncate(generation_data.get('groupShort') or generation_data.get('group') or code, 32)
        region, _ = self._upsert(
            Region,
            lookup={'code': code},
            defaults={'name': name, 'is_active': True},
            counters=counters,
            entity='regions',
        )
        return region

    def _upsert_body_type(self, frame_type: str, directory: Path, counters: Counter) -> BodyType:
        body_type_name, doors = self.parse_body_type(frame_type)
        body_type_name = self.truncate(body_type_name or 'Неизвестно', 32)
        is_commercial = '_big' in str(directory).lower()

        body_type, _ = self._upsert(
            BodyType,
            lookup={'name': body_type_name, 'doors': doors},
            defaults={'is_commercial': is_commercial, 'is_active': True},
            counters=counters,
            entity='body_types',
        )
        return body_type

    def _upsert_model(self, *, mark: Mark, model_data: dict[str, Any], counters: Counter, seen: SeenIds) -> Model:
        name = self.truncate(model_data.get('name'), 128)
        model, _ = self._upsert(
            Model,
            lookup={'mark': mark, 'name': name},
            defaults={
                'source_url': self.truncate(model_data.get('url'), 255),
                'slug': self.build_unique_slug(
                    Model,
                    name,
                    lookup={'mark': mark, 'name': name},
                    scope={'mark': mark},
                    max_length=128,
                ),
                'is_active': True,
            },
            counters=counters,
            entity='models',
        )
        seen.models.add(model.id)
        return model

    def _upsert_generation(
        self,
        *,
        model: Model,
        generation_number: int,
        counters: Counter,
        seen: SeenIds,
    ) -> Generation:
        name = self.generation_name(generation_number)
        generation, _ = self._upsert(
            Generation,
            lookup={'model': model, 'name': name},
            defaults={
                'slug': self.build_unique_slug(
                    Generation,
                    name,
                    lookup={'model': model, 'name': name},
                    scope={'model': model},
                ),
                'number': generation_number,
                'is_active': True,
            },
            counters=counters,
            entity='generations',
        )
        seen.generations.add(generation.id)
        return generation

    def _upsert_stage(
        self,
        *,
        generation: Generation,
        region: Region,
        generation_data: dict[str, Any],
        period: str,
        is_restyling: bool,
        restyling_number: int,
        stage_name: str,
        counters: Counter,
        seen: SeenIds,
    ) -> GenerationStage:
        from_year, to_year = self.parse_years(period)
        drom_id = generation_data.get('id') or self.parse_drom_id_from_url(generation_data.get('url'))
        source_url = self.truncate(generation_data.get('url'), 255)

        lookup = (
            {'drom_id': drom_id}
            if drom_id
            else {
                'generation': generation,
                'region': region,
                'source_url': source_url,
                'from_year': from_year,
                'to_year': to_year,
            }
        )
        stage, _ = self._upsert(
            GenerationStage,
            lookup=lookup,
            defaults={
                'generation': generation,
                'region': region,
                'source_url': source_url,
                'source_title': self.truncate(generation_data.get('title'), 255),
                'name': stage_name,
                'is_restyling': is_restyling,
                'restyling_number': restyling_number,
                'from_year': from_year,
                'to_year': to_year,
                'is_active': True,
            },
            counters=counters,
            entity='stages',
        )
        seen.stages.add(stage.id)
        return stage

    def _upsert_family_codes(
        self,
        *,
        generation: Generation,
        codes: list[str],
        counters: Counter,
        seen: SeenIds,
    ) -> GenerationFamilyCode | None:
        first_family_code = None
        for code in codes:
            truncate_code = self.truncate(code, 64)
            family_code, _ = self._upsert(
                GenerationFamilyCode,
                lookup={'generation': generation, 'code': truncate_code},
                defaults={
                    'slug': self.build_unique_slug(
                        GenerationFamilyCode,
                        truncate_code,
                        lookup={'generation': generation, 'code': truncate_code},
                        scope={'generation': generation},
                    ),
                    'is_active': True,
                },
                counters=counters,
                entity='family_codes',
            )
            seen.family_codes.add(family_code.id)
            first_family_code = first_family_code or family_code
        return first_family_code

    def _upsert_body(
        self,
        *,
        generation: Generation,
        body_type: BodyType,
        family_code: GenerationFamilyCode | None,
        body_code: str,
        frame_type: str,
        counters: Counter,
        seen: SeenIds,
    ) -> Body:
        raw_code = self.truncate(body_code, 64)
        code = self.truncate(normalize_body_code(raw_code), 64)
        is_code_synthetic = not bool(code)
        if is_code_synthetic:
            code = self.synthetic_body_code(
                generation_id=generation.id,
                body_type=body_type,
                family_code_id=family_code.id if family_code else None,
            )

        body = None
        if is_code_synthetic:
            body = Body.objects.filter(
                generation=generation,
                body_type=body_type,
                family_code=family_code,
                is_code_synthetic=True,
            ).first()

            legacy_codes = {body_type.name, body_type.full_name}
            if family_code:
                legacy_codes.add(family_code.code)
            if not body:
                body = Body.objects.filter(
                    generation=generation,
                    body_type=body_type,
                    family_code=family_code,
                    code__in=legacy_codes,
                ).first()

        if body:
            self._save_changes(
                obj=body,
                defaults={
                    'code': code,
                    'family_code': family_code,
                    'body_type': body_type,
                    'slug': self.build_unique_slug(
                        Body,
                        code,
                        lookup={'pk': body.pk},
                        scope={'generation': generation},
                    ),
                    'is_code_synthetic': is_code_synthetic,
                    'description': self.truncate(frame_type, 255),
                    'is_active': True,
                },
                counters=counters,
                entity='bodies',
            )
            seen.bodies.add(body.id)
            self._upsert_body_code_alias(
                body=body,
                raw_code=raw_code,
                normalized_code=code,
                counters=counters,
                seen=seen,
            )
            return body

        body, _ = self._upsert(
            Body,
            lookup={'generation': generation, 'code': code},
            defaults={
                'family_code': family_code,
                'body_type': body_type,
                'slug': self.build_unique_slug(
                    Body,
                    code,
                    lookup={'generation': generation, 'code': code},
                    scope={'generation': generation},
                ),
                'is_code_synthetic': is_code_synthetic,
                'description': self.truncate(frame_type, 255),
                'is_active': True,
            },
            counters=counters,
            entity='bodies',
        )
        seen.bodies.add(body.id)
        self._upsert_body_code_alias(
            body=body,
            raw_code=raw_code,
            normalized_code=code,
            counters=counters,
            seen=seen,
        )
        return body

    def _upsert_body_code_alias(
        self,
        *,
        body: Body,
        raw_code: str,
        normalized_code: str,
        counters: Counter,
        seen: SeenIds,
    ):
        if not raw_code:
            return

        alias, _ = self._upsert(
            BodyCodeAlias,
            lookup={'body': body, 'raw_code': raw_code},
            defaults={
                'normalized_code': normalized_code,
                'is_primary': raw_code == normalized_code,
                'is_active': True,
            },
            counters=counters,
            entity='body_code_aliases',
        )
        seen.body_code_aliases.add(alias.id)

    def _upsert_engine(
        self,
        *,
        generation_id: int | None,
        complectation_name: str,
        engine_code: str,
        fuel_raw: str,
        volume_l: Decimal | None,
        counters: Counter,
    ) -> Engine:
        fuel = self.normalize_fuel(fuel_raw)
        code = self.truncate(engine_code, 64)
        if not code:
            code = self.synthetic_engine_code(
                fuel=fuel,
                complectation_name=complectation_name,
                generation_id=generation_id,
            )

        engine, _ = self._upsert(
            Engine,
            lookup={'code': code},
            defaults={
                'slug': self.build_unique_slug(Engine, code, lookup={'code': code}),
                'volume_l': volume_l,
                'fuel_raw': self.truncate(fuel_raw, 64),
                'fuel': fuel,
                'is_active': True,
            },
            counters=counters,
            entity='engines',
        )
        return engine

    def _upsert_modification(
        self,
        *,
        stage: GenerationStage,
        body: Body,
        engine: Engine,
        specifications: dict,
        counters: Counter,
        seen: SeenIds,
    ) -> Modification:
        transmission_raw = self.get_spec_value(specifications, 'Тип трансмиссии')
        transmission, transmission_steps = self.parse_transmission(transmission_raw)
        drive_raw = self.get_spec_value(specifications, 'Тип привода')
        drive = self.normalize_drive(drive_raw)
        power_hp = self.parse_power_hp(
            self.get_spec_value(specifications, 'Максимальная мощность, л.с. (кВт) при об./мин.')
        )

        modification, _ = self._upsert(
            Modification,
            lookup={
                'stage': stage,
                'body': body,
                'engine': engine,
                'transmission': transmission,
                'drive': drive,
            },
            defaults={
                'transmission_raw': self.truncate(transmission_raw, 64),
                'transmission_steps': transmission_steps,
                'drive_raw': self.truncate(drive_raw, 64),
                'name': '',
                'power_hp': power_hp,
                'is_active': True,
            },
            counters=counters,
            entity='modifications',
        )
        seen.modifications.add(modification.id)
        return modification

    def _upsert_complectation(
        self,
        *,
        modification: Modification,
        complectation_data: dict[str, Any],
        specifications: dict,
        counters: Counter,
        seen: SeenIds,
    ) -> Complectation:
        raw_source_url = complectation_data.get('url')
        source_url = self.truncate(raw_source_url, 255)
        drom_id = self.parse_drom_id_from_url(raw_source_url)
        name = self.truncate(
            complectation_data.get('name') or self.get_spec_value(specifications, 'Название комплектации'),
            255,
        )
        defaults = {
            'modification': modification,
            'drom_id': drom_id,
            'source_url': source_url,
            'name': name,
            'specifications': specifications or {},
            'is_active': True,
        }

        if drom_id:
            complectation, _ = self._upsert(
                Complectation,
                lookup={'drom_id': drom_id},
                defaults=defaults,
                counters=counters,
                entity='complectations',
            )
            seen.complectations.add(complectation.id)
            return complectation

        complectation = None
        if source_url:
            complectation = Complectation.objects.filter(modification=modification, source_url=source_url).first()
        if not complectation:
            complectation = Complectation.objects.filter(modification=modification, name=name).first()

        if complectation:
            self._save_changes(obj=complectation, defaults=defaults, counters=counters, entity='complectations')
        else:
            complectation, _ = self._upsert(
                Complectation,
                lookup={'modification': modification, 'name': name},
                defaults=defaults,
                counters=counters,
                entity='complectations',
            )

        seen.complectations.add(complectation.id)
        return complectation

    def process_complectation(
        self,
        *,
        generation: Generation,
        stage: GenerationStage,
        body_type: BodyType,
        family_code: GenerationFamilyCode | None,
        frame_type: str,
        complectation_data: dict[str, Any],
        counters: Counter,
        seen: SeenIds,
    ):
        specifications = complectation_data.get('specifications') or {}
        complectation_name = self.normalize_spaces(complectation_data.get('name'))
        body_codes = self.split_codes(self.get_spec_value(specifications, 'Марка кузова'))
        body = self._upsert_body(
            generation=generation,
            body_type=body_type,
            family_code=family_code,
            body_code=body_codes[0] if body_codes else '',
            frame_type=frame_type,
            counters=counters,
            seen=seen,
        )

        fuel_raw = self.get_spec_value(specifications, 'Используемое топливо')
        engine = self._upsert_engine(
            generation_id=generation.id,
            complectation_name=complectation_name,
            engine_code=self.get_spec_value(specifications, 'Марка двигателя'),
            fuel_raw=fuel_raw,
            volume_l=self.parse_volume_l(self.get_spec_value(specifications, 'Объем двигателя, куб.см')),
            counters=counters,
        )
        modification = self._upsert_modification(
            stage=stage,
            body=body,
            engine=engine,
            specifications=specifications,
            counters=counters,
            seen=seen,
        )
        self._upsert_complectation(
            modification=modification,
            complectation_data=complectation_data,
            specifications=specifications,
            counters=counters,
            seen=seen,
        )

    def process_generation(
        self,
        *,
        directory: Path,
        model: Model,
        generation_data: dict[str, Any],
        counters: Counter,
        seen: SeenIds,
    ):
        _, period, family_codes = self.parse_title(generation_data.get('title'))
        generation_number, is_restyling, restyling_number, stage_name = self.parse_info(
            generation_data.get('generationInfo')
        )
        generation = self._upsert_generation(
            model=model,
            generation_number=generation_number,
            counters=counters,
            seen=seen,
        )
        region = self._upsert_region(generation_data=generation_data, counters=counters)
        stage = self._upsert_stage(
            generation=generation,
            region=region,
            generation_data=generation_data,
            period=period,
            is_restyling=is_restyling,
            restyling_number=restyling_number,
            stage_name=stage_name,
            counters=counters,
            seen=seen,
        )
        family_code = self._upsert_family_codes(
            generation=generation,
            codes=family_codes,
            counters=counters,
            seen=seen,
        )
        frame_type = self.normalize_spaces(generation_data.get('frameTypes'))
        body_type = self._upsert_body_type(frame_type=frame_type, directory=directory, counters=counters)

        for complectation_data in generation_data.get('complectations') or []:
            snapshot = self._snapshot_import_state(counters=counters, seen=seen)
            try:
                with transaction.atomic():
                    self.process_complectation(
                        generation=generation,
                        stage=stage,
                        body_type=body_type,
                        family_code=family_code,
                        frame_type=frame_type,
                        complectation_data=complectation_data,
                        counters=counters,
                        seen=seen,
                    )
            except Exception as error:
                self._restore_import_state(counters=counters, seen=seen, snapshot=snapshot)
                counters['errors'] += 1
                logger.exception('Не удалось импортировать комплектацию: %s', error)

    def process_model(
        self,
        *,
        directory: Path,
        mark: Mark,
        model_data: dict[str, Any],
        counters: Counter,
        seen: SeenIds,
    ):
        model = self._upsert_model(mark=mark, model_data=model_data, counters=counters, seen=seen)
        for generation_data in model_data.get('generations') or []:
            snapshot = self._snapshot_import_state(counters=counters, seen=seen)
            try:
                with transaction.atomic():
                    self.process_generation(
                        directory=directory,
                        model=model,
                        generation_data=generation_data,
                        counters=counters,
                        seen=seen,
                    )
            except Exception as error:
                self._restore_import_state(counters=counters, seen=seen, snapshot=snapshot)
                counters['errors'] += 1
                counters['skipped'] += 1
                logger.exception('Не удалось импортировать поколение %s %s: %s', mark, model, error)

    def deactivate_missing_for_mark(self, mark: Mark, seen: SeenIds, counters: Counter):
        filters = {'is_active': True}
        mark_filter = {'generation__model__mark': mark}
        stage_mark_filter = {'stage__generation__model__mark': mark}
        modification_mark_filter = {'modification__stage__generation__model__mark': mark}

        deactivate_queries = [
            (
                'complectations',
                Complectation.objects.filter(**filters, **modification_mark_filter),
                seen.complectations,
            ),
            ('modifications', Modification.objects.filter(**filters, **stage_mark_filter), seen.modifications),
            (
                'body_code_aliases',
                BodyCodeAlias.objects.filter(**filters, body__generation__model__mark=mark),
                seen.body_code_aliases,
            ),
            ('bodies', Body.objects.filter(**filters, **mark_filter), seen.bodies),
            ('family_codes', GenerationFamilyCode.objects.filter(**filters, **mark_filter), seen.family_codes),
            ('stages', GenerationStage.objects.filter(**filters, generation__model__mark=mark), seen.stages),
            ('generations', Generation.objects.filter(**filters, model__mark=mark), seen.generations),
            ('models', Model.objects.filter(**filters, mark=mark), seen.models),
        ]

        for entity, queryset, seen_ids in deactivate_queries:
            count = queryset.exclude(id__in=seen_ids).update(is_active=False)
            if count:
                counters['deactivated'] += count
                counters[f'{entity}_deactivated'] += count

    def parse_file(self, *, directory: Path, file_path: Path, deactivate_missing: bool) -> Counter:
        counters: Counter = Counter()
        seen = SeenIds()
        mark_data = self._read_mark_header(file_path=file_path)
        if not mark_data.get('name'):
            raise ValueError(f'Не найдено название марки в {file_path}')

        mark = self._upsert_mark(mark_data=mark_data, counters=counters)

        for model_data in self._iter_models(file_path=file_path):
            self.process_model(directory=directory, mark=mark, model_data=model_data, counters=counters, seen=seen)

        if deactivate_missing:
            self.deactivate_missing_for_mark(mark=mark, seen=seen, counters=counters)

        return counters

    def import_directory(self, *, directory: Path, deactivate_missing: bool) -> Counter:
        total: Counter = Counter()
        files = sorted(directory.glob('*.json'))
        if not files:
            raise CommandError(f'В папке {directory} нет JSON-файлов')

        for file_path in tqdm(files):
            try:
                with transaction.atomic():
                    counters = self.parse_file(
                        directory=directory,
                        file_path=file_path,
                        deactivate_missing=deactivate_missing,
                    )
            except Exception as error:
                total['errors'] += 1
                logger.exception('Не удалось импортировать файл %s: %s', file_path, error)
                self.stderr.write(self.style.ERROR(f'{file_path.name}: ошибка импорта: {error}'))
                continue

            total.update(counters)
            self.stdout.write(
                f'{file_path.name}: '
                f'created={counters["created"]}, '
                f'updated={counters["updated"]}, '
                f'reactivated={counters["reactivated"]}, '
                f'deactivated={counters["deactivated"]}, '
                f'skipped={counters["skipped"]}, '
                f'errors={counters["errors"]}'
            )

        return total

    def handle(self, *args, **options):
        directory = Path(options['directory']).expanduser()
        if not directory.exists() or not directory.is_dir():
            raise CommandError(f'Папка не найдена: {directory}')

        deactivate_missing = not options['no_deactivate']
        dry_run = options['dry_run']

        if dry_run:
            self.stdout.write(self.style.WARNING('DRY RUN: изменения будут отменены rollback-транзакцией'))
            with transaction.atomic():
                total = self.import_directory(directory=directory, deactivate_missing=deactivate_missing)
                transaction.set_rollback(True)
        else:
            total = self.import_directory(directory=directory, deactivate_missing=deactivate_missing)

        self.stdout.write(
            self.style.SUCCESS(
                'Импорт завершён: '
                f'created={total["created"]}, '
                f'updated={total["updated"]}, '
                f'reactivated={total["reactivated"]}, '
                f'deactivated={total["deactivated"]}, '
                f'skipped={total["skipped"]}, '
                f'errors={total["errors"]}'
            )
        )
